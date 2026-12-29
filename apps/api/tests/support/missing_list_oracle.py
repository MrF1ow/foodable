"""Random households for the missing read and a small oracle of its own: one food
family (plain Eggs, products of it) with needs in g, kg and each, stock, and open,
checked and amountless grocery lines. The oracle spells the rules out in whole
fractions of a gram and calls nothing of the code's own."""

import random
from collections.abc import Sequence
from fractions import Fraction

from foodable_api.domains.kitchen import service as kitchen
from foodable_api.domains.recipes import service
from foodable_api.domains.recipes.service import Quantity

F = Fraction
Meals = Sequence[tuple[int, float, str]]
Stock = Sequence[tuple[str, float, str]]
Grocery = Sequence[tuple[str, float, str, bool]]
Household = tuple[
    float | None, dict[str, float | None], list[tuple[int, float, str]], Stock, Grocery
]
HH = "00000000-0000-4000-8000-000000000001"
STORE = "00000000-0000-4000-8000-0000000000a1"
PLAIN = "00000000-0000-4000-8000-0000000000e1"
CARTON = "00000000-0000-4000-8000-0000000000e2"
TRAY = "00000000-0000-4000-8000-0000000000e3"
DAYS = ["2026-11-12", "2026-11-13", "2026-11-14"]


def _food(food_id: str, weight: float | None, parent: str | None) -> service.Food:
    return service.foods.Food(
        id=food_id,
        household_id=HH,
        kind="food",
        name=food_id[-2:],
        normalized_name=food_id[-2:],
        generic_food_id=parent,
        grams_per_each=weight,
    )


def _line(i: int, food: str, amount: float, unit: str, checked: bool) -> kitchen.Line:
    return kitchen.Line(
        f"g{i}",
        HH,
        STORE,
        "",
        "food",
        "Eggs",
        amount,
        unit,
        food,
        checked,
        "manual",
        None,
        None,
    )


# ---- the oracle: grams and pieces as fractions, no helper of the code's own


def _grams(amount: float, unit: str) -> F:
    return F(amount) * {"g": 1, "kg": 1000}[unit]


def _convert(
    amount: F,
    unit: str,
    to: str,
    row_w: float | None,
    plain_w: float | None,
    *,
    stock: bool,
    size: int,
) -> F | None:
    """``amount`` of ``unit`` (g or each) as ``to``. Grams are got from pieces by the
    row's own weight a piece, else the plain food's. Pieces are got from grams by the
    plain food's weight alone on the list, and by the row's first, then the plain
    food's, in the stock. None: it does not convert. A converted amount is kept to a
    tenth of the unit it is in (``size`` grams a unit; a kilogram bucket is in kg)."""
    if unit == to == "each" or (unit == to == "g" and size == 1):
        return amount
    if to == "g":
        w = row_w if row_w is not None else plain_w
        grams = amount if unit == "g" else None if w is None else amount * F(w)
        return None if grams is None else _tenth(grams, size)
    w = plain_w
    if stock and row_w is not None:
        w = row_w
    return None if w is None else _tenth(amount / F(w), 1)


def _tenth(x: F, unit_size: int) -> F:
    """The code keeps every amount to one decimal of the unit it is shown in
    (``unit_size`` grams a unit): a half rounds up."""
    return F(((x / unit_size) * 10 + F(1, 2)).__floor__(), 10) * unit_size


def oracle(
    plain_w: float | None,
    weights: dict[str, float | None],
    meals: Meals,
    stock: Stock,
    grocery: Grocery,
) -> list[tuple[float, str, bool]]:
    """What is missing, as (amount, unit, stock unknown) in the order of the soonest
    meal; the list's amounts spent once, the soonest need first."""
    need_g: dict[int, F] = {}
    need_e: dict[int, F] = {}
    for day, amount, unit in meals:
        if unit == "each":
            need_e[day] = need_e.get(day, F(0)) + F(amount)
        else:
            need_g[day] = need_g.get(day, F(0)) + _grams(amount, unit)
    first_mass = next((u for _, _, u in meals if u != "each"), "g")
    size = 1000 if first_mass == "kg" else 1
    bases: list[tuple[str, F, int, int]] = []  # unit, need, soonest day, grams a unit
    if need_g:
        total = sum(need_g.values(), F(0))
        days = list(need_g)
        if plain_w is not None:  # the pieces join the grams
            total += sum((v * F(plain_w) for v in need_e.values()), F(0))
            days += list(need_e)
        bases.append(("g", _tenth(total, size), min(days), size))
    if need_e and not (need_g and plain_w is not None):
        bases.append(("each", _tenth(sum(need_e.values(), F(0)), 1), min(need_e), 1))
    used: set[int] = set()
    shortfalls: list[tuple[str, F, int, bool, int]] = []
    for unit, need, day, size in bases:
        have, counted, uncounted = F(0), 0, 0
        for i, (food, amount, row_unit) in enumerate(stock):
            got = _convert(
                F(amount), row_unit, unit, weights[food], plain_w, stock=True, size=size
            )
            if got is None:
                uncounted += 1
            elif i not in used:
                used.add(i)
                have += got
                counted += 1
        short = _tenth(need - _tenth(have, size), size)
        if counted and short <= 0:
            continue
        shortfalls.append(
            (unit, need if uncounted else short, day, bool(uncounted), size)
        )
    shortfalls.sort(key=lambda x: x[2])  # the soonest first; a tie keeps g before each
    left = {i: F(a) for i, (_, a, _, c) in enumerate(grocery) if not c and a > 0}
    out: list[tuple[float, str, bool]] = []
    for unit, short, _, unknown, size in shortfalls:
        for i, remaining in left.items():
            if short <= 0:
                break
            food, _, row_unit, _ = grocery[i]
            full = _convert(
                remaining,
                row_unit,
                unit,
                weights[food],
                plain_w,
                stock=False,
                size=size,
            )
            if full is None or full <= 0:
                continue
            if _tenth(full - short, size) <= 0:
                short = _tenth(short - full, size)
                left[i] = F(0)
            else:
                left[i] = remaining * (1 - short / full)
                short = F(0)
        if short > 0:
            out.append((float(short), unit, unknown))
    return out


def code_answer(
    plain_w: float | None,
    weights: dict[str, float | None],
    meals: Meals,
    stock: Stock,
    grocery: Grocery,
) -> list[tuple[float, str, bool]]:
    foods = [
        _food(PLAIN, plain_w, None),
        _food(CARTON, weights[CARTON], PLAIN),
        _food(TRAY, weights[TRAY], PLAIN),
    ]
    catalog = service.own_weights_of(foods)
    entries: list[service.NeedEntry] = []
    for i, (day, amount, unit) in enumerate(meals):
        info = service.MealNeed(f"m{i}", "r", "R", DAYS[day], "dinner", 1, None)
        entries.append(
            service.NeedEntry(
                info, [service.NeedLine("Eggs", PLAIN, Quantity(amount, unit))], 1
            )
        )
    rows = [service.StockRow(Quantity(a, u), f) for f, a, u in stock]
    needs = service.missing_from_needs(entries, rows, catalog)
    lines = [_line(i, f, a, u, c) for i, (f, a, u, c) in enumerate(grocery)]
    netted = [
        (ln.missing, ln.unknown)
        for ln, covering in service.net_of_list(needs, lines, catalog)
        if covering is None and ln.missing is not None
    ]
    # A bucket reads in the unit of its first need: say it in grams.
    return [
        (q.amount * 1000, "g", k) if q.unit == "kg" else (q.amount, q.unit, k)
        for q, k in netted
    ]


def random_household(rng: random.Random) -> Household:
    plain_w = rng.choice([None, 50.0, 60.0])
    weights = {
        PLAIN: plain_w,
        CARTON: rng.choice([None, 100.0, 40.0]),
        TRAY: rng.choice([None, 30.0]),
    }
    amounts = {"g": [100, 200, 250, 30], "kg": [0.5, 1, 2, 0.3], "each": [1, 2, 3, 0.5]}
    meals: list[tuple[int, float, str]] = []
    for _ in range(rng.randint(1, 4)):
        unit = rng.choice(
            ["g", "g", "kg", "each", "each"] if plain_w is None else ["g", "each"]
        )
        meals.append((rng.randrange(3), rng.choice(amounts[unit]), unit))
    meals.sort()
    foods = [PLAIN, CARTON, TRAY]
    stock = [
        (rng.choice(foods), rng.choice([1, 2, 50, 100, 150]), rng.choice(["g", "each"]))
        for _ in range(rng.choice([0, 0, 1, 2]))
    ]
    grocery = [
        (
            rng.choice(foods),
            rng.choice([0, 1, 2, 3, 100, 300]),
            rng.choice(["g", "each"]),
            rng.random() < 0.2,
        )
        for _ in range(rng.choice([0, 1, 2, 3]))
    ]
    return plain_w, weights, meals, stock, grocery
