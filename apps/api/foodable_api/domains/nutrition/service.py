"""A person's meals and what they add up to (``db/nutrition.ts``' meals half,
``meal-write.ts``, ``domain/meals.ts``, ``domain/import.ts``, ``search.ts``, the
nutrition tools and ``mcp/shared.ts``' meal helpers).

**The one meal write path.** ``insert_meal`` is how every meal is written: by
``log_meal``, by ``bulk_import_meals`` and the import widget's commit (through
``run_import``), and by the kitchen (eat, cook) and recipe (log a portion) ports,
which call it with a ``MealWrite`` built by ``meal_write_from_items``. A meal built
from items keeps its items as write-time snapshots (``meal_items``) and its totals
are their null-aware sum: null is unknown, never zero.

Timestamps resolve through ``profile.parse_logged_at`` (``resolve_write_timestamp``
for one meal, ``resolve_logged_at`` for an import row).
"""

import hashlib
import hmac
import logging
import math
import re
import struct
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cmp_to_key
from typing import Any, Literal
from uuid import UUID

from fastmcp.tools.base import ToolResult
from psycopg import errors as pg_errors

from foodable_api.core import clock, js_date, recipe_follow
from foodable_api.core import insights as ins
from foodable_api.core.actor import Actor, HouseholdActor, SystemActor
from foodable_api.core.collation import locale_compare, sort_key
from foodable_api.core.db import DatabaseError, Tx, run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.guard import (
    DestructiveWrite,
    Refused,
    SnapshotRecorder,
    ToolCaller,
    run_destructive,
    uncaptured_note,
    with_undo,
)
from foodable_api.core.ids import is_pg_uuid, new_id
from foodable_api.core.insights import GOAL_DAY_FIELDS
from foodable_api.core.js_number import (
    is_integer,
    math_round,
    number_to_string,
    string_to_number,
)
from foodable_api.core.js_text import JS_SPACE_RUN, js_length, js_trim, json_stringify
from foodable_api.core.mcp import text_result
from foodable_api.core.notify import Notify
from foodable_api.core.quantity import (
    Factors,
    dimension_of,
    is_quantity_unit,
    nutrition_scale_amount,
    to_grams,
)
from foodable_api.core.tool_context import NOT_A_MEMBER
from foodable_api.core.tz import today_date_param, validate_tz, wall_fields
from foodable_api.domains.foods import service as foods
from foodable_api.domains.goals import service as goals
from foodable_api.domains.household import service as household_service
from foodable_api.domains.nutrition import repository
from foodable_api.domains.profile import service as profile
from foodable_api.domains.profile.service import WeightUnit
from foodable_api.domains.water import service as water
from foodable_api.domains.weight import service as weight

type Row = dict[str, Any]
type Alcohol = str | None
"""The viewer's drink unit when they track alcohol, else None (shown nowhere)."""

logger = logging.getLogger(__name__)

NUTRIENTS = repository.MEAL_TOTAL_FIELDS
MAX_MEALS_PER_USER = 200_000


def js(value: float | int) -> str:
    """A number as a JS template literal prints it."""
    return number_to_string(float(value))


def r1(value: float) -> float:
    """``Math.round(n * 10) / 10``."""
    return math_round(value * 10) / 10


def _text(text: str, structured: Any = None) -> ToolResult:
    return text_result(text, structured)


# ---------------------------------------------------------------------------
# Who is looking (``buildMcpServer``'s per-request display settings)


@dataclass(frozen=True, slots=True)
class Display:
    """The token owner's display settings: their drink unit when they track
    alcohol, the nutrients they switched off, and whether widgets are on. The
    household token tracks no alcohol, hides nothing and shows widgets."""

    alcohol: Alcohol = None
    hidden_nutrients: tuple[str, ...] = ()
    widgets: bool = True


async def display_for(actor: Actor) -> Display:
    user_id = getattr(actor, "user_id", None)
    if not isinstance(user_id, str):
        return Display()
    found = await profile.get_profile(actor, user_id)
    alcohol = (
        (profile.drink_unit_of(found) or "us")
        if profile.alcohol_enabled_of(found)
        else None
    )
    stored = found.get("hidden_nutrients") if found else None
    hidden = tuple(
        n
        for n in profile.HIDEABLE_NUTRIENTS
        if isinstance(stored, list) and n in stored
    )
    return Display(alcohol, hidden, profile.widgets_enabled_of(found))


# ---------------------------------------------------------------------------
# Totals and their display (``mcp/shared.ts``)


def empty_totals() -> dict[str, float]:
    return {**dict.fromkeys(NUTRIENTS, 0.0), "water_ml": 0}


def sum_meals(meals: Iterable[Row]) -> dict[str, float]:
    """``sumMeals``: oldest first, a null adds nothing."""
    totals = empty_totals()
    for m in meals:
        for key in NUTRIENTS:
            v = m.get(key)
            if v is not None:
                totals[key] += v
    return totals


def nutrient_presence(meals: Sequence[Row]) -> dict[str, bool]:
    return {
        k: ins.day_carries(meals, k)
        for k in ("fiber_g", "sugar_g", "alcohol_g", "caffeine_mg")
    }


_ALL_RECORDED: dict[str, bool] = dict.fromkeys(
    ("fiber_g", "sugar_g", "alcohol_g", "caffeine_mg"), True
)


def sum_water(entries: Iterable[Row]) -> int:
    return sum(int(e["amount_ml"]) for e in entries)


def meal_breakdown(
    meals: Iterable[Row], date_tz: str | None, alcohol: Alcohol
) -> list[dict[str, Any]]:
    """``mealBreakdown``: each meal's figures for the widgets' macro rings."""

    def g(m: Row, key: str) -> float:
        return r1(m.get(key) or 0)

    return [
        {
            "description": m["description"],
            "meal_type": m.get("meal_type"),
            "date": ins.date_in_tz(m["logged_at"], date_tz) if date_tz else None,
            "calories": math_round(m.get("calories") or 0),
            "protein_g": g(m, "protein_g"),
            "carbs_g": g(m, "carbs_g"),
            "fat_g": g(m, "fat_g"),
            "fiber_g": g(m, "fiber_g"),
            "sugar_g": g(m, "sugar_g"),
            "alcohol_g": g(m, "alcohol_g") if alcohol else None,
            "caffeine_mg": None
            if m.get("caffeine_mg") is None
            else r1(m["caffeine_mg"]),
        }
        for m in meals
    ]


def totals_payload_of(
    totals: Mapping[str, float], alcohol: Alcohol, caffeine_recorded: bool
) -> dict[str, Any]:
    return {
        "calories": math_round(totals["calories"]),
        "protein_g": r1(totals["protein_g"]),
        "carbs_g": r1(totals["carbs_g"]),
        "fat_g": r1(totals["fat_g"]),
        "fiber_g": r1(totals["fiber_g"]),
        "sugar_g": r1(totals["sugar_g"]),
        "alcohol_g": r1(totals["alcohol_g"]) if alcohol else None,
        "caffeine_mg": r1(totals["caffeine_mg"]) if caffeine_recorded else None,
        "water_ml": totals["water_ml"],
    }


def trends_day_payload_of(bucket: ins.DailyBucket, alcohol: Alcohol) -> dict[str, Any]:
    totals = totals_payload_of(
        {
            **{k: bucket.value(k) for k in NUTRIENTS},
            "water_ml": bucket.water_ml,
        },
        alcohol,
        ins.day_carries(bucket.meals, "caffeine_mg"),
    )
    carries = {
        k: ins.day_carries(bucket.meals, k) for k in ("fiber_g", "sugar_g", "alcohol_g")
    }
    return {
        "date": bucket.date,
        **totals,
        "fiber_g": totals["fiber_g"] if carries["fiber_g"] else None,
        "sugar_g": totals["sugar_g"] if carries["sugar_g"] else None,
        "alcohol_g": None
        if totals["alcohol_g"] is None
        else totals["alcohol_g"]
        if carries["alcohol_g"]
        else None,
    }


def format_goal_line(
    label: str,
    unit: str,
    actual: float,
    target: float | None,
    direction: goals.Direction = "floor",
    actual_text: str | None = None,
) -> str:
    """``formatGoalLine``."""
    rounded = r1(actual)
    if target is None or not goals.has_active_target(target, direction):
        return (
            f"{label}: {actual_text if actual_text is not None else js(rounded) + unit}"
        )
    shown = actual_text if actual_text is not None else js(rounded)
    delta = r1(target - actual)
    if direction == "ceiling":
        pct = f"{js(math_round(actual / target * 100))}%, " if target > 0 else ""
        state = (
            f"{js(abs(delta))}{unit} over"
            if delta < 0
            else "clear"
            if target == 0
            else "under"
        )
        return f"{label}: {shown} / {js(target)}{unit} limit ({pct}{state})"
    pct = math_round(actual / target * 100)
    delta_str = (
        f"{js(delta)}{unit} to go" if delta > 0 else f"{js(abs(delta))}{unit} over"
    )
    return f"{label}: {shown} / {js(target)}{unit} ({js(pct)}%, {delta_str})"


def _recorded_goal_line(
    label: str,
    unit: str,
    actual: float,
    target: float | None,
    recorded: bool,
    direction: goals.Direction,
) -> str | None:
    if recorded:
        return format_goal_line(label, unit, actual, target, direction)
    if target is None or not goals.has_active_target(target, direction):
        return None
    noun = "limit" if direction == "ceiling" else "target"
    return f"{label}: not recorded / {js(target)}{unit} {noun}"


def format_progress(
    totals: Mapping[str, float],
    day_goals: Mapping[str, Any] | None,
    alcohol: Alcohol,
    present: Mapping[str, bool] = _ALL_RECORDED,
) -> str:
    """``formatProgress``: the day's figures against its goals, line by line."""

    def target(name: str) -> float | None:
        return day_goals.get(name) if day_goals else None

    lines: list[str | None] = [
        format_goal_line(
            "Calories", " kcal", totals["calories"], target("daily_calories")
        ),
        format_goal_line(
            "Protein", "g", totals["protein_g"], target("daily_protein_g")
        ),
        format_goal_line("Carbs", "g", totals["carbs_g"], target("daily_carbs_g")),
        format_goal_line("Fat", "g", totals["fat_g"], target("daily_fat_g")),
        _recorded_goal_line(
            "Fiber",
            "g",
            totals["fiber_g"],
            target("daily_fiber_g"),
            present["fiber_g"],
            "floor",
        ),
        _recorded_goal_line(
            "Sugar",
            "g",
            totals["sugar_g"],
            target("daily_sugar_g"),
            present["sugar_g"],
            "ceiling",
        ),
    ]
    if alcohol:
        lines.append(
            format_goal_line(
                "Alcohol",
                "g",
                totals["alcohol_g"],
                target("daily_alcohol_g"),
                "ceiling",
                goals.format_alcohol(totals["alcohol_g"], alcohol),
            )
        )
    lines.append(
        _recorded_goal_line(
            "Caffeine",
            " mg",
            math_round(totals["caffeine_mg"]),
            target("daily_caffeine_mg"),
            present["caffeine_mg"],
            "ceiling",
        )
    )
    lines.append(
        format_goal_line("Water", " ml", totals["water_ml"], target("daily_water_ml"))
    )
    return "\n".join(line for line in lines if line is not None)


def range_averages(
    per_day: Sequence[tuple[Sequence[Row], Mapping[str, float]]],
) -> tuple[dict[str, float], dict[str, int]]:
    """``rangeAverages``: per logged day; fiber, sugar, alcohol and caffeine over
    only the days that record them."""
    sums = empty_totals()
    for _, totals in per_day:
        for k in ("calories", "protein_g", "carbs_g", "fat_g", "water_ml"):
            sums[k] += totals[k]
    by_day = [meals for meals, _ in per_day]
    covered = {
        k: ins.covered_daily_average(by_day, k)
        for k in ("fiber_g", "sugar_g", "alcohol_g", "caffeine_mg")
    }
    n = len(per_day) or 1
    averages = {
        "calories": sums["calories"] / n,
        "protein_g": sums["protein_g"] / n,
        "carbs_g": sums["carbs_g"] / n,
        "fat_g": sums["fat_g"] / n,
        **{k: (avg if avg is not None else 0.0) for k, (avg, _) in covered.items()},
        "water_ml": math_round(sums["water_ml"] / n),
    }
    return averages, {k: days for k, (_, days) in covered.items()}


def logged_day_average_note(logged_days: int, days_in_range: float) -> str:
    if logged_days >= days_in_range:
        return ""
    return (
        f"\n\n(Daily averages are per logged day — {logged_days} of the "
        f"{js(days_in_range)} days in range. get_trends averages over all "
        f"{js(days_in_range)} calendar days instead, so its daily figures will be "
        "lower.)"
    )


def format_meal(meal: Mapping[str, Any], alcohol: Alcohol = None) -> str:
    """``formatMeal``: the meal's lines, as every meal tool prints them."""

    def item_line(item: Mapping[str, Any]) -> str:
        portions, amount, unit = (
            item.get("portions"),
            item.get("amount"),
            item.get("unit"),
        )
        if portions is not None:
            qty: str | None = f"{js(portions)} portion{'' if portions == 1 else 's'}"
        elif amount is not None and unit:
            qty = f"{js(amount)} {unit}"
        else:
            qty = None
        kcal = (
            f" — {js(item['calories'])} kcal"
            if item.get("calories") is not None
            else ""
        )
        return f"Item: {item['label']}{f' ({qty})' if qty else ''}{kcal}"

    def grams(key: str, label: str) -> str | None:
        v = meal.get(key)
        return f"{label}: {js(v)}g" if v is not None else None

    parts: list[str | None] = [
        foods.id_tag(str(meal["id"])).lstrip(),
        f"Time: {meal['logged_at']}",
        f"Type: {meal['meal_type']}" if meal.get("meal_type") else None,
        f"Description: {meal['description']}",
        f"Calories: {js(meal['calories'])}"
        if meal.get("calories") is not None
        else None,
        grams("protein_g", "Protein"),
        grams("carbs_g", "Carbs"),
        grams("fat_g", "Fat"),
        grams("fiber_g", "Fiber"),
        grams("sugar_g", "Sugar"),
        f"Alcohol: {goals.format_alcohol(meal['alcohol_g'], alcohol)}"
        if alcohol and meal.get("alcohol_g") is not None
        else None,
        f"Caffeine: {goals.format_mg(meal['caffeine_mg'])}"
        if meal.get("caffeine_mg") is not None
        else None,
        *(item_line(i) for i in _items(meal)),
        f"Notes: {meal['notes']}" if meal.get("notes") else None,
        batch_line(meal),
    ]
    return "\n".join(p for p in parts if p)


def batch_line(meal: Mapping[str, Any]) -> str | None:
    """The line that says a meal is one day of a range (a log with ``through``):
    its batch id and how many later days the range has. Nothing for a lone meal."""
    batch = meal.get("log_batch_id")
    if not batch:
        return None
    later = meal.get("later_in_batch")
    tail = (
        f"; {js(later)} later {'day' if later == 1 else 'days'} in the range"
        if later is not None
        else ""
    )
    return f"Range: log_batch_id {batch}{tail}"


def missing_nutrient_note(meal: Mapping[str, Any], strict: bool = False) -> str:
    """What the answer says of the fiber and sugar a meal lacks. While ``strict-macros``
    is on (``strict``) a meal's totals are its items' sum and ``update_meal`` refuses
    them, so the note names no way to fill them in."""
    missing = [k for k in ("fiber_g", "sugar_g") if meal.get(k) is None]
    if not missing:
        return ""
    if strict:
        return (
            f"\n\n(Not recorded on this meal: {', '.join(missing)}. A missing value is "
            "not a zero — it leaves the whole day out of that nutrient's totals, "
            "averages and goal line. A meal's totals are the sum of its items, so "
            "they cannot be filled in on the meal.)"
        )
    return (
        f"\n\n(Not recorded on this meal: {', '.join(missing)}. A missing value is "
        "not a zero — it leaves the whole day out of that nutrient's totals, "
        "averages and goal line. Estimate the value from the ingredients (0 where "
        "the food genuinely has none) and fill it in with update_meal, id "
        f"{meal['id']}.)"
    )


# ---------------------------------------------------------------------------
# Meals built from foods and recipes (``domain/meals.ts``, ``meal-write.ts``)


class MealItemsError(ApiError):
    """An item list that cannot become a meal, in the words the caller is told."""

    def __init__(self, message: str) -> None:
        super().__init__(Code.invalid_input, message)


@dataclass(frozen=True, slots=True)
class MealItemSpec:
    """One item of a meal: a catalog food (``food_id``, or a ``name`` found or
    created), or a recipe's ``portions``."""

    food_id: str | None = None
    recipe_id: str | None = None
    name: str | None = None
    amount: float | None = None
    unit: str | None = None
    portions: float | None = None
    new_food: bool | None = None
    logged: Mapping[str, Any] | None = field(default=None, compare=False, hash=False)
    """The stored line this spec re-creates (Again, an amount edit):
    the fallback figures for a unit the food cannot scale, rescaled by amount."""
    macros: foods.MacroFields | None = field(default=None, compare=False, hash=False)
    """The four macros a person's write sends for this item's food when it has none
    (``require_item_numbers``); never part of the item's identity."""


@dataclass(frozen=True, slots=True)
class RecipeMealSource:
    """A recipe's figures for ``portions`` of it, as the recipes domain works them
    out for the person whose meal it is (``macrosForPerson``)."""

    recipe_id: str
    name: str
    nutrients: Mapping[str, float | None]
    incomplete: bool


type RecipePortion = Callable[
    [Tx, str, str, float, str | None], Awaitable[RecipeMealSource | None]
]
"""``(tx, household_id, recipe_id, portions, for_user_id)``: the recipe's figures
for those portions, or None for no such recipe; it raises ``MealItemsError`` for a
draft that cannot be logged."""

_recipe_portion: RecipePortion | None = None


def install_recipe_portion(source: RecipePortion | None) -> None:
    """The recipes domain plugs in how a recipe portion is worked out; until it does,
    a recipe item is an unknown recipe."""
    global _recipe_portion
    _recipe_portion = source


async def recipe_portion(
    tx: Tx, household_id: str, recipe_id: str, portions: float, for_user_id: str | None
) -> RecipeMealSource | None:
    """The installed recipe source (``install_recipe_portion``), or None when no
    recipes domain is installed."""
    if _recipe_portion is None:
        return None
    return await _recipe_portion(tx, household_id, recipe_id, portions, for_user_id)


async def take_recipe_shares(
    tx: Tx, household_id: str, recipe_ids: Iterable[str | None]
) -> None:
    """Take the ``for share`` lock of each distinct recipe, lowest id first: the
    order a Saved bulk delete locks recipes in. Every writer that snapshots more
    than one recipe item in one transaction calls this before it snapshots them in
    item order, so it never holds a higher id while it waits on a lower one. A draft
    is left to its own snapshot to refuse; the lock is taken before that check."""
    for recipe_id in sorted({r for r in recipe_ids if r}, key=str.lower):
        with suppress(MealItemsError):
            await recipe_portion(tx, household_id, recipe_id, 1.0, None)


def one_transaction_if_recipe(
    actor: Actor, has_recipe: bool
) -> AbstractAsyncContextManager[Any]:
    """Every writer of a recipe item takes its snapshot and inserts the meal in one
    transaction, so the recipe's ``for share`` lock (``recipe_portion``) is held
    until the meal is stored and a recipe edit's re-snapshot finds it. The catalog
    step (``resolve_meal_items``) runs before it opens, so a named item's new food
    commits on its own; a write with no recipe item keeps its snapshot steps' own
    commits too, as it always had."""
    return run(actor) if has_recipe else nullcontext()


def specs_have_recipe(specs: Sequence[MealItemSpec] | None) -> bool:
    return any(js_trim(s.recipe_id or "") for s in specs or ())


def stored_has_recipe(items: Iterable[Mapping[str, Any]] | None) -> bool:
    return any(i.get("recipe_id") for i in items or ())


def _round_amount(amount: float) -> float:
    return math_round(amount * 10) / 10


def _empty_nutrients() -> dict[str, float | None]:
    return dict.fromkeys(NUTRIENTS, None)


def _scale_from_100(value: float | None, scale: float) -> float | None:
    return None if value is None else _round_amount(value * (scale / 100))


def _food_nutrients(food: foods.Food, scale: float | None) -> dict[str, float | None]:
    if scale is None:
        return _empty_nutrients()
    return {k: _scale_from_100(getattr(food, k), scale) for k in NUTRIENTS}


def _all_null(n: Mapping[str, float | None]) -> bool:
    return all(n[k] is None for k in NUTRIENTS)


def sum_item_nutrients(items: Iterable[Mapping[str, Any]]) -> dict[str, float | None]:
    """``sumItemNutrients``: a nutrient is null only when every item's is."""
    totals = _empty_nutrients()
    for item in items:
        for key in NUTRIENTS:
            value = item[key]
            if value is None:
                continue
            totals[key] = _round_amount((totals[key] or 0) + value)
    return totals


def parse_positive(value: float | None, label: str) -> float | None:
    if value is None:
        return None
    if not math.isfinite(value) or value <= 0:
        raise MealItemsError(f"Enter a {label} greater than zero.")
    return value


def _factors(food: foods.Food | None) -> Factors | None:
    """What an effective food converts with. Its ``quick_logged`` is the mark only while
    its own numbers are in use (``foods.numbers_are_per_serving``), so ``per_serving``
    reads the one rule."""
    if food is None:
        return None
    return Factors(
        food.grams_per_each,
        food.grams_per_ml,
        food.nutrition_basis,
        per_serving=food.quick_logged,
    )


def _default_unit(food: foods.Food | None) -> str:
    unit = (js_trim(food.default_unit) if food and food.default_unit else "") or "g"
    if (
        food is not None
        and food.nutrition_basis == "100ml"
        and is_quantity_unit(unit)
        and dimension_of(unit) == "mass"
    ):
        return "ml"
    return unit


def _rescale_logged(
    logged: Mapping[str, Any] | None, amount: float, unit: str
) -> tuple[dict[str, float | None], float | None] | None:
    """``rescaleLogged``: the logged figures at a new amount in the same unit, or
    None (no snapshot, another unit, no logged amount)."""
    if logged is None:
        return None
    before = logged.get("amount")
    if before is None or not float(before) > 0:
        return None
    logged_unit = (js_trim(logged.get("unit") or "") or "g").lower()
    if logged_unit != unit.lower():
        return None
    ratio = amount / float(before)

    def scale(value: Any) -> float | None:
        if value is None:
            return None
        return float(value) if ratio == 1 else _round_amount(float(value) * ratio)

    return {k: scale(logged.get(k)) for k in NUTRIENTS}, scale(logged.get("grams"))


def _typed_rescale(
    spec: MealItemSpec, food: foods.Food | None, amount: float | None, unit: str
) -> tuple[dict[str, float | None], float | None] | None:
    """The totals a person typed (a quick log's item, ``typed_totals``) at a new
    amount: the item's own figures scaled by the amount, never the food's, and no
    gram weight but the item's own. None unless the line is that item's food in the
    unit it was typed in: another unit or another food is no longer what was typed."""
    logged = spec.logged
    if (
        logged is None
        or not logged.get("typed_totals")
        or food is None
        or amount is None
        or logged.get("food_id") != food.id
    ):
        return None
    return _rescale_logged(logged, amount, unit)


def snapshot_food_item(
    spec: MealItemSpec, food: foods.Food | None, sort_order: int
) -> dict[str, Any]:
    """``snapshotFoodItem``: one food line's figures now. A line that re-creates an
    item whose totals were typed keeps them (``_typed_rescale``)."""
    amount = parse_positive(spec.amount, "amount")
    unit = (js_trim(spec.unit) if spec.unit else "") or _default_unit(food)
    typed = _typed_rescale(spec, food, amount, unit)
    grams = None if amount is None else to_grams(amount, unit, _factors(food))
    scale = (
        None if amount is None else nutrition_scale_amount(amount, unit, _factors(food))
    )
    # A unit the food cannot scale falls back to what the line was logged with.
    kept = (
        typed
        if typed is not None
        else _rescale_logged(spec.logged, amount, unit)
        if food is not None and amount is not None and scale is None
        else None
    )
    kept_grams = kept[1] if kept is not None else None
    nutrients = (
        kept[0]
        if kept is not None
        else (_food_nutrients(food, scale) if food else _empty_nutrients())
    )
    label = (
        (js_trim(spec.name) if spec.name else "")
        or (food.name if food else "")
        or (f"{js(amount)} {unit}" if amount is not None else "Food")
    )
    unknown = food is None or (scale is None and kept is None) or _all_null(nutrients)
    return {
        "food_id": food.id
        if food
        else (js_trim(spec.food_id) if spec.food_id else None),
        "recipe_id": None,
        "label": label,
        "amount": amount,
        "unit": unit,
        "grams": kept_grams if typed is not None or grams is None else grams,
        "portions": None,
        "recipe_version": None,
        **nutrients,
        "sort_order": sort_order,
        "typed_totals": typed is not None,
        "unknown": unknown,
    }


def snapshot_recipe_item(
    spec: MealItemSpec,
    source: RecipeMealSource,
    portions: float,
    sort_order: int,
    base: bool = False,
) -> dict[str, Any]:
    """A recipe line's figures now. ``base`` is stored as the item's
    ``recipe_version`` (``base``, or null for the person's own version), so a
    later re-snapshot keeps a meal logged on the base recipe on it."""
    nutrients = {k: source.nutrients.get(k) for k in NUTRIENTS}
    return {
        "food_id": None,
        "recipe_id": source.recipe_id,
        "label": (js_trim(spec.name) if spec.name else "") or source.name,
        "amount": None,
        "unit": None,
        "grams": None,
        "portions": portions,
        "recipe_version": "base" if base else None,
        **nutrients,
        "sort_order": sort_order,
        "typed_totals": False,
        "unknown": source.incomplete or _all_null(nutrients),
    }


def _unknown_item_label(
    item: Mapping[str, Any], by_id: Mapping[str, foods.Food]
) -> str:
    food = by_id.get(item["food_id"]) if item.get("food_id") else None
    unit = item.get("unit")
    if (
        food is not None
        and food.nutrition_basis == "100ml"
        and unit is not None
        and is_quantity_unit(unit)
        and dimension_of(unit) != "volume"
        and not ((food.grams_per_ml or 0) > 0)
    ):
        return f"{item['label']} (a per-100 ml food: log it in ml, or set its grams per ml)"
    return str(item["label"])


def item_list_digest(specs: Sequence[MealItemSpec]) -> str:
    """``itemListDigest``: ``JSON.stringify`` of the resolved items, so a retried
    write of the same list lands on the same idempotency key."""

    def value(v: float | None) -> str:
        return json_stringify("") if v is None else number_to_string(float(v))

    rows = [
        "{"
        f'"food_id":{json_stringify(js_trim(s.food_id) if s.food_id is not None else "")},'
        f'"recipe_id":{json_stringify(js_trim(s.recipe_id) if s.recipe_id is not None else "")},'
        f'"name":{json_stringify(js_trim(s.name or "").lower())},'
        f'"amount":{value(s.amount)},'
        f'"unit":{json_stringify(js_trim(s.unit or "").lower())},'
        f'"portions":{value(s.portions)}'
        "}"
        for s in specs
    ]
    return "[" + ",".join(rows) + "]"


def description_from_items(items: Iterable[Mapping[str, Any]]) -> str:
    def one(item: Mapping[str, Any]) -> str:
        portions = item.get("portions")
        if portions is not None:
            return (
                f"{js(portions)} portion{'' if portions == 1 else 's'} {item['label']}"
            )
        if item.get("amount") is not None and item.get("unit"):
            return f"{js(item['amount'])} {item['unit']} {item['label']}"
        return str(item["label"])

    return " + ".join(one(i) for i in items)


@dataclass(frozen=True, slots=True)
class ItemsWrite:
    """``mealWriteFromItems``: what a meal built from items writes."""

    totals: dict[str, float]
    """The non-null totals (a null total is left out, as TS's ``?? undefined``)."""
    items: list[dict[str, Any]]
    item_digest: str
    unknown_note: str
    description: str


@dataclass(frozen=True, slots=True)
class ResolvedItems:
    """The items of a meal after the catalog step: every named item is a food now."""

    specs: list[MealItemSpec]
    food_ids: list[str]


def _same_uuid(a: str | None, b: str | None) -> bool:
    """Whether two texts are one uuid, in any letter case or spelling Postgres reads."""
    try:
        return a is not None and b is not None and UUID(js_trim(a)) == UUID(js_trim(b))
    except ValueError:
        return False


def _keeps_typed_totals(spec: MealItemSpec) -> bool:
    """Whether a line only changes the amount of a quick log's item: it re-creates an
    item whose totals were typed (``logged``), names that item's food, and sends an
    amount in the unit it was typed in and no numbers of its own. Such a line reads none
    of its food's figures (``_typed_rescale``), so it never needs the food to be live."""
    logged = spec.logged
    return (
        logged is not None
        and logged.get("typed_totals") is True
        and not spec.recipe_id
        and not spec.new_food
        and spec.macros is None
        and spec.amount is not None
        and bool(spec.unit and js_trim(spec.unit))
        and js_trim(spec.unit or "").lower()
        == (js_trim(logged.get("unit") or "") or "g").lower()
        and _same_uuid(spec.food_id, logged.get("food_id"))
    )


async def _food_of_item(
    store: foods.FoodsStore, household_id: str, food_id: str, spec: MealItemSpec
) -> foods.Food:
    """The food a line names. A line that only changes a quick log's amount reads none
    of the food's figures, so a food archived or merged away since still names it;
    every other line needs a live food."""
    if _keeps_typed_totals(spec):
        kept = await foods.get_food(store, household_id, food_id)
        if kept is None:
            raise foods.FoodsInputError("Unknown food.")
        return kept
    return await foods.find_food_by_id(store, household_id, food_id)


async def resolve_meal_items(
    actor: Actor,
    household_id: str,
    items: Sequence[MealItemSpec],
    on_similar: Literal["ask", "create"] | None = None,
) -> ResolvedItems:
    """The catalog half of ``meal_write_from_items``: find each item's food (a name
    finds or creates a manual food). Raises ``MealItemsError`` for a list that
    cannot be logged and ``foods.SimilarFoodsError`` when ``on_similar`` is ``ask``
    and a name is close to foods the household has.

    Each catalog step commits on its own, as TS's autocommit foods store does, when
    the caller holds no transaction: a food created for a named item stays when a
    later item fails, so the next call answers alike on both servers. A writer that
    holds a recipe's share for its snapshot calls this first, outside that
    transaction, so a new food is never held uncommitted behind the share."""
    if (on_similar or "create") == "ask":
        names = [
            js_trim(s.name or "")
            for s in items
            if not js_trim(s.recipe_id or "")
            and not js_trim(s.food_id or "")
            and s.new_food is not True
            and js_trim(s.name or "")
        ]
        if names:
            async with run(actor) as tx:
                entries = await foods.similar_foods_for_names(
                    foods.store_of(tx), household_id, "food", names
                )
            if entries:
                raise foods.SimilarFoodsError(entries)
    resolved: list[MealItemSpec] = []
    food_ids: list[str] = []
    for spec in items:
        recipe_id = js_trim(spec.recipe_id) if spec.recipe_id is not None else None
        if recipe_id:
            resolved.append(_with(spec, recipe_id=recipe_id))
            continue
        food_id = js_trim(spec.food_id) if spec.food_id is not None else None
        if food_id:
            try:
                async with run(actor) as tx:
                    food = await _food_of_item(
                        foods.store_of(tx), household_id, food_id, spec
                    )
            except foods.FoodsInputError as error:
                raise MealItemsError(error.detail or "") from error
            food_ids.append(food.id)
            # A quick log's line keeps its label through a merge, which moves its item
            # to the kept food.
            kept_label = (
                str((spec.logged or {}).get("label") or "")
                if _keeps_typed_totals(spec)
                else ""
            )
            resolved.append(
                _with(spec, food_id=food.id, name=spec.name or kept_label or food.name)
            )
            continue
        name = js_trim(spec.name or "")
        if not name:
            raise MealItemsError("Each item needs a food, a recipe, or a name.")
        async with run(actor) as tx:
            food = await foods.find_or_create_manual_food(
                foods.store_of(tx), household_id, "food", name, on_similar="create"
            )
        food_ids.append(food.id)
        resolved.append(_with(spec, food_id=food.id, name=food.name))
    return ResolvedItems(resolved, food_ids)


async def snapshot_meal_items(
    actor: Actor,
    household_id: str,
    resolved: ResolvedItems,
    for_user_id: str | None = None,
) -> ItemsWrite:
    """The snapshot half of ``meal_write_from_items``: each resolved item's nutrition
    now, summed into the totals. A recipe item takes the recipe's ``for share`` lock
    (``recipe_portion``), and a meal of several takes them lowest recipe id first, the
    order a Saved bulk delete locks recipes in, so the two never wait on each other.
    Run it in the transaction that inserts the meal when the meal has a recipe item."""
    specs = resolved.specs
    async with run(actor) as tx:
        effective = await foods.effective_foods_by_ids(
            foods.store_of(tx), household_id, resolved.food_ids
        )
        by_id = {fid: eff.food for fid, eff in effective.items()}
        if not specs:
            raise MealItemsError("Add at least one food or recipe item.")
        sources: dict[int, tuple[float, RecipeMealSource | None] | MealItemsError] = {}
        for index in sorted(
            (i for i, spec in enumerate(specs) if spec.recipe_id),
            key=lambda i: (specs[i].recipe_id or "").lower(),
        ):
            spec = specs[index]
            assert spec.recipe_id is not None  # noqa: S101
            try:
                portions = parse_positive(spec.portions, "portion count") or 1.0
                source = (
                    await _recipe_portion(
                        tx, household_id, spec.recipe_id, portions, for_user_id
                    )
                    if _recipe_portion is not None
                    else None
                )
            except MealItemsError as error:
                sources[index] = error
                continue
            sources[index] = (portions, source)
        snapshots: list[dict[str, Any]] = []
        for index, spec in enumerate(specs):
            if spec.recipe_id:
                found = sources[index]
                if isinstance(found, MealItemsError):
                    raise found
                portions, source = found
                if source is None:
                    raise MealItemsError("Unknown recipe.")
                snapshots.append(
                    snapshot_recipe_item(
                        spec, source, portions, index, base=for_user_id is None
                    )
                )
                continue
            assert spec.food_id is not None  # noqa: S101
            food = by_id.get(spec.food_id)
            if food is None:
                raise MealItemsError("Unknown food.")
            snapshots.append(snapshot_food_item(spec, food, index))
    totals = sum_item_nutrients(snapshots)
    unknown = [_unknown_item_label(s, by_id) for s in snapshots if s["unknown"]]
    return ItemsWrite(
        totals={k: v for k, v in totals.items() if v is not None},
        items=[
            {"household_id": household_id, **{k: s[k] for k in ITEM_FIELDS}}
            for s in snapshots
        ],
        item_digest=item_list_digest(specs),
        unknown_note=f"\n\nNutrition unknown for: {', '.join(unknown)}."
        if unknown
        else "",
        description=description_from_items(snapshots),
    )


async def require_item_numbers(
    tx: Tx, household_id: str, resolved: ResolvedItems
) -> None:
    """Every food a person's write names ends with all four macros (``foods.
    require_numbers_all``), in one run over all of them: the ones with ``macros`` sent
    take them, and while ``strict-macros`` is on one that is short is refused naming
    every short food. The caller holds the transaction the meal is written in and has
    taken its recipes' shares first (lock order: recipes, then foods). A line that only
    changes a quick log's amount reads no number of its food, so it is not checked."""
    store = foods.store_of(tx)
    lines = [
        (spec.food_id, spec.macros)
        for spec in resolved.specs
        if spec.food_id and not spec.recipe_id and not _keeps_typed_totals(spec)
    ]
    catalog = await foods.foods_by_ids(
        store, household_id, list(dict.fromkeys(food_id for food_id, _ in lines))
    )
    await foods.require_numbers_all(
        store,
        household_id,
        [(catalog[food_id], macros) for food_id, macros in lines if food_id in catalog],
    )


async def _write_items_checked[T](
    actor: Actor,
    household_id: str,
    items: Sequence[MealItemSpec],
    on_similar: Literal["ask", "create"] | None,
    write: Callable[[ResolvedItems], Awaitable[T]],
) -> T:
    """A person's meal of items while ``strict-macros`` is on, or with macros sent:
    everything in one transaction, in the lock order (the recipes' shares, then the
    foods, each in id order), so a refusal leaves no food, number or meal and the
    recipes follow the saved numbers once it has committed. ``write`` gets the items
    after the check, and writes the meal."""
    try:
        async with run(actor) as tx:
            await take_recipe_shares(
                tx, household_id, [js_trim(i.recipe_id or "") for i in items]
            )
            resolved = await resolve_meal_items(actor, household_id, items, on_similar)
            await require_item_numbers(tx, household_id, resolved)
            return await write(resolved)
    finally:
        await recipe_follow.after_food_write(actor, household_id, [])


async def _checks_numbers(
    household_id: str,
    items: Sequence[MealItemSpec] | None,
    strict: bool | None = None,
) -> bool:
    """Whether a person's write of these items checks their foods' numbers: a food
    is named and ``strict-macros`` is on or some item came with ``macros``. ``strict``
    is the flag as the write already read it (it is read once per write)."""
    if not items or all(not (i.food_id or i.name) for i in items):
        return False
    if any(i.macros is not None for i in items):
        return True
    return strict if strict is not None else await foods.strict_macros_on(household_id)


async def meal_write_from_items(
    actor: Actor,
    household_id: str,
    items: Sequence[MealItemSpec],
    on_similar: Literal["ask", "create"] | None = None,
    for_user_id: str | None = None,
) -> ItemsWrite:
    """Resolve each item through the catalog (``resolve_meal_items``: a name finds
    or creates a manual food), snapshot its nutrition now, and sum the totals
    (``snapshot_meal_items``). Raises ``MealItemsError`` for a list that cannot be
    logged and ``foods.SimilarFoodsError`` when ``on_similar`` is ``ask`` and a name
    is close to foods the household has.

    Each catalog step commits on its own, as TS's autocommit foods store does, when
    the caller holds no transaction: a food created for a named item stays when a
    later item fails, so the next call answers alike on both servers. A caller that
    holds one (a recipe item's share, for the snapshot and the insert together) runs
    the two halves itself, resolving before it opens it. The meal and its items are
    written later (``insert_meal``, ``update_meal``)."""
    resolved = await resolve_meal_items(actor, household_id, items, on_similar)
    return await snapshot_meal_items(actor, household_id, resolved, for_user_id)


ITEM_FIELDS = (
    "food_id",
    "recipe_id",
    "label",
    "amount",
    "unit",
    "grams",
    "portions",
    "recipe_version",
    *NUTRIENTS,
    "sort_order",
    "typed_totals",
)


def _with(spec: MealItemSpec, **changes: Any) -> MealItemSpec:
    return replace(spec, **changes)


def caller_sent_totals(
    fields: Mapping[str, Any], unsent: frozenset[str] = frozenset()
) -> bool:
    """Whether the caller sent a total: a nutrient counts as sent when it is present
    and not null. ``unsent`` are the nutrients a tool's arguments read as 0 that came
    as null (``NutrientArgs.null_nutrients``), which are not sent either."""
    return any(fields.get(k) is not None and k not in unsent for k in NUTRIENTS)


COMPUTED_TOTALS_WARNING = (
    "Item nutrition was computed from the food list; the calories and macros you "
    "sent were ignored."
)


# ---------------------------------------------------------------------------
# The meal log (``db/nutrition.ts``)


@dataclass(slots=True)
class MealWrite:
    """``MealInput``: a meal to write. A nutrient left None is unknown."""

    description: str
    meal_type: str | None = None
    calories: float | None = None
    protein_g: float | None = None
    carbs_g: float | None = None
    fat_g: float | None = None
    fiber_g: float | None = None
    sugar_g: float | None = None
    alcohol_g: float | None = None
    caffeine_mg: float | None = None
    servings: float | None = None
    logged_at: str | None = None
    notes: str | None = None
    idempotency_key: str | None = None
    items: list[dict[str, Any]] | None = None
    item_digest: str | None = None


@dataclass(frozen=True, slots=True)
class Inserted:
    meal: Row
    deduplicated: bool


def _stored_integer(value: float | None) -> float | None:
    """``toStoredInteger``: ``Math.round``. A total that overflowed to infinity
    stays a float, so Postgres refuses it ("integer out of range") as it refuses
    TS's, and nothing is written."""
    if value is None:
        return None
    rounded = math_round(value)
    return int(rounded) if math.isfinite(rounded) else rounded


def _part(value: Any) -> str | float | None:
    return value if value is None or isinstance(value, str) else float(value)


def meal_idempotency_key(
    user_id: str,
    meal: MealWrite,
    logged_at: str,
    through: str | None = None,
    salt: str | None = None,
    first_day: str | None = None,
) -> str:
    """``mealIdempotencyKey``: the content's digest, so a replayed write finds the
    first one (the parts and their order are frozen). A range's copies carry their
    ``through`` day and the range's ``first_day`` too, so a one-day meal never
    matches one and a range that starts later is no replay of an earlier one;
    ``salt`` (a new
    batch id) makes a copy's key its own, for a keyless range day whose plain key
    an earlier identical range already holds."""
    parts: list[str | float | None] = [
        user_id,
        meal.description,
        meal.meal_type,
        _part(meal.calories),
        _part(meal.protein_g),
        _part(meal.carbs_g),
        _part(meal.fat_g),
        meal.notes,
        logged_at,
    ]
    if meal.item_digest:
        parts.append(meal.item_digest)
    if through is not None:
        parts.append(f"through:{through}")
    if first_day is not None:
        parts.append(f"from:{first_day}")
    if salt is not None:
        parts.append(f"batch:{salt}")
    return water.derive_idempotency_key(parts)


async def _write_meal(
    tx: Tx,
    user_id: str,
    write: MealWrite,
    meal: MealWrite,
    logged_at: str,
    key: str,
    log_batch_id: str | None,
    *,
    look_first: bool = True,
) -> Inserted:
    """One meal row (and its items) in the caller's transaction, unless ``key``
    already wrote one, which is then returned as ``deduplicated``. The insert runs
    in a savepoint, so losing a race on the unique key leaves the transaction
    usable. ``look_first`` is off when the caller already looked."""
    if look_first:
        existing = await repository.by_key(tx, user_id, key)
        if existing is not None:
            existing["items"] = await repository.items_of(tx, user_id, [existing["id"]])
            return Inserted(existing, True)
    row = {
        "id": new_id(),
        "user_id": user_id,
        "description": weight.decode_escape_sequences(meal.description),
        "meal_type": meal.meal_type,
        **{k: getattr(meal, k) for k in NUTRIENTS},
        "servings": math_round(meal.servings * 100) / 100
        if meal.servings is not None and not write.items
        else None,
        "logged_at": logged_at,
        "notes": weight.decode_escape_sequences(meal.notes)
        if meal.notes is not None
        else None,
        "idempotency_key": key,
        "log_batch_id": log_batch_id,
    }
    try:
        async with tx.connection.transaction():
            saved = await repository.insert(tx, row)
    except DatabaseError as error:
        if not isinstance(error.__cause__, pg_errors.UniqueViolation):
            raise
        raced = await repository.by_key(tx, user_id, key, "resolve idempotent meal")
        if raced is None:
            raise
        raced["items"] = await repository.items_of(tx, user_id, [raced["id"]])
        return Inserted(raced, True)
    if write.items:
        saved["items"] = await repository.replace_items(
            tx, user_id, saved["id"], write.items, new_id
        )
    return Inserted(saved, False)


def _day_key(user_id: str, meal: MealWrite, logged_at: str) -> str:
    """The idempotency key of a one-day meal: the caller's, else the content's."""
    return (
        meal.idempotency_key
        if meal.idempotency_key is not None
        else meal_idempotency_key(user_id, meal, logged_at)
    )


async def insert_meal_in(tx: Tx, user_id: str, write: MealWrite) -> Inserted:
    """``insertMeal`` in the caller's transaction: the cook sheet's meals share the
    cook's, so a refused cook logs nothing. Write the meal (and its items) unless
    its idempotency key already wrote one, which is then returned as
    ``deduplicated``."""
    meal = replace(write, calories=_stored_integer(write.calories))
    logged_at = (
        meal.logged_at if meal.logged_at is not None else profile.js_iso(clock.now())
    )
    key = _day_key(user_id, meal, logged_at)
    return await _write_meal(tx, user_id, write, meal, logged_at, key, None)


async def insert_meal(actor: Actor, user_id: str, write: MealWrite) -> Inserted:
    """``insertMeal``: write the meal (and its items) unless its idempotency key
    already wrote one, which is then returned as ``deduplicated``."""
    async with run(actor) as tx:
        return await insert_meal_in(tx, user_id, write)


async def insert_keyed_in(
    tx: Tx, user_id: str, write: MealWrite, key: str, log_batch_id: str | None
) -> Inserted:
    """One meal of a recipe log, written under its own explicit key in the caller's
    transaction (the key is never derived from the content, so two identical logs
    are two meals). ``deduplicated`` when the key already wrote one, which the
    caller answers instead of writing."""
    meal = replace(write, calories=_stored_integer(write.calories))
    logged_at = (
        meal.logged_at if meal.logged_at is not None else profile.js_iso(clock.now())
    )
    return await _write_meal(
        tx, user_id, write, meal, logged_at, key, log_batch_id, look_first=False
    )


async def keys_in_use(tx: Tx, user_id: str, keys: Sequence[str]) -> set[str]:
    """The idempotency keys among ``keys`` that already wrote one of the person's
    meals."""
    return await repository.existing_keys(tx, user_id, keys)


async def meals_with_keys(tx: Tx, user_id: str, keys: Sequence[str]) -> list[Row]:
    """The person's meals those keys wrote, oldest first."""
    return await repository.meals_by_keys(tx, user_id, keys)


@dataclass(frozen=True, slots=True)
class RecipeMeal:
    """One recipe item of a current member's meal: what ``upcoming_recipe_needs``
    reads, and nothing else of the meal. ``owner_today`` is the owner's own today
    (their zone, at the instant the household's today was read)."""

    meal_id: str
    owner_id: str
    recipe_id: str
    recipe_version: str | None
    day: str
    meal_type: str | None
    portions: float
    owner_today: str


async def member_zones(
    tx: Tx, household_id: str, fallback: str = "UTC"
) -> dict[str, str]:
    """Each current member's zone as the api reads it everywhere
    (``viewer_timezone``): theirs when it is one ``Intl`` takes, else ``fallback``
    (UTC unless a caller counts such a member's days by another clock). A member's
    days are cut in Python from this, never by Postgres, which reads an offset zone
    with the opposite sign and does not know an ICU alias."""
    return {
        user_id: tz if tz and validate_tz(tz) else fallback
        for user_id, tz in await repository.member_timezones(tx, household_id)
    }


@dataclass(frozen=True, slots=True)
class HouseholdDays:
    """Days counted from the household's own calendar: ``zone`` is the household's,
    ``now`` the instant its today was read at."""

    zone: str
    now: datetime


def _member_window(
    start: str, end: str, tz: str, household: HouseholdDays | None
) -> tuple[str, str]:
    """A member's UTC window for ``start`` to ``end``. Plain days are the member's
    own local days. Household days (``start`` is the household's today) are moved by
    how far the member's calendar is from the household's right now, so the window
    opens on the member's own today and spans as many days."""
    if household is not None:
        behind = (
            datetime.fromisoformat(profile.date_in_tz(household.now, tz)).toordinal()
            - datetime.fromisoformat(
                profile.date_in_tz(household.now, household.zone)
            ).toordinal()
        )
        start, end = profile.shift_date(start, behind), profile.shift_date(end, behind)
    return _window(start, end, tz)


async def recipe_meals_between(
    tx: Tx,
    household_id: str,
    start: str,
    end: str,
    household: HouseholdDays | None = None,
) -> list[RecipeMeal]:
    """Every recipe item of a current member's meal on a local day (in that
    member's own zone) from ``start`` to ``end``, in day order (a gone or draft
    recipe is left out). With ``household``, ``start`` to ``end`` are the
    household's days and each member's span begins on their own today
    (``_member_window``)."""
    zones = await member_zones(tx, household_id)
    now = clock.now() if household is None else household.now
    found = await repository.recipe_meals_between(
        tx,
        household_id,
        [
            (uid, *_member_window(start, end, tz, household))
            for uid, tz in zones.items()
        ],
    )
    meals = [
        RecipeMeal(
            str(r["meal_id"]),
            str(r["owner_id"]),
            str(r["recipe_id"]),
            None if r["recipe_version"] is None else str(r["recipe_version"]),
            ins.date_in_tz(r["logged_at"], zones[str(r["owner_id"])]),
            None if r["meal_type"] is None else str(r["meal_type"]),
            float(r["portions"]),
            ins.date_in_tz(now, zones[str(r["owner_id"])]),
        )
        for r in found
    ]
    meals.sort(key=lambda meal: meal.day)  # stable: meal id, then line order
    return meals


async def meal_holds_recipe(
    tx: Tx, household_id: str, meal_id: str, recipe_id: str
) -> bool:
    """Whether ``meal_id`` is a meal of this household that holds ``recipe_id``."""
    return await repository.meal_holds_recipe(tx, household_id, meal_id, recipe_id)


@dataclass(frozen=True, slots=True)
class FutureRecipeItem:
    """A recipe item on a meal dated today or later, as stored, with the meal
    locked for the re-snapshot."""

    item_id: str
    meal_id: str
    owner_id: str
    recipe_id: str
    recipe_version: str | None
    portions: float
    figures: dict[str, float | None]


async def _todays_by_owner(
    tx: Tx, household_id: str, now: datetime
) -> list[tuple[str, str]]:
    """``(user_id, instant)`` for each current member: the start of their today, in
    their own zone (``now`` read in it). A member who set no zone of their own has
    their days counted by the household's clock (its stored zone, else its owner's,
    else UTC), read in this transaction. A person who left the household has none, so
    none of their meals is ever read or written by a follow."""
    clock_zone = await household_service.clock_zone(tx, household_id)
    zones = await member_zones(tx, household_id, clock_zone)
    return [
        (
            uid,
            profile.js_iso(
                profile.zoned_day_start_utc(profile.date_in_tz(now, tz), tz)
            ),
        )
        for uid, tz in zones.items()
    ]


async def future_recipe_items(
    tx: Tx, household_id: str, recipe_ids: Sequence[str], now: datetime
) -> list[FutureRecipeItem]:
    """The items of these recipes on current members' meals dated today or later in
    each member's own zone (``now`` read in it). Their meals are locked ``for update``
    in id order first, so a hand edit of one is waited for and then read."""
    meal_ids = await repository.lock_future_recipe_meals(
        tx, recipe_ids, await _todays_by_owner(tx, household_id, now)
    )
    return [
        FutureRecipeItem(
            str(r["id"]),
            str(r["meal_id"]),
            str(r["user_id"]),
            str(r["recipe_id"]),
            None if r["recipe_version"] is None else str(r["recipe_version"]),
            float(r["portions"]),
            {k: _num(r.get(k)) for k in NUTRIENTS},
        )
        for r in await repository.recipe_items_of_meals(tx, meal_ids, recipe_ids)
    ]


@dataclass(frozen=True, slots=True)
class MealItemRef:
    """A food item on a meal dated today or later, as stored: the item, its meal, its
    food and the member whose meal it is. ``item`` is the stored row, read with the
    meal locked for the re-snapshot."""

    item_id: str
    meal_id: str
    food_id: str
    user_id: str
    item: Mapping[str, Any] = field(compare=False, hash=False)


async def future_food_items(
    tx: Tx, household_id: str, food_ids: Sequence[str], now: datetime | None = None
) -> list[MealItemRef]:
    """The twin of ``future_recipe_items`` for food items: the items of these foods,
    and of the plain food each one is a product of (it reads through them), on current
    members' meals dated today or later in each member's own zone. An item whose totals
    a person typed (``repository.AUTOMATIC_ITEM``) is never one. Their meals are locked
    ``for update`` in id order first, so a hand edit of one is waited for and then read;
    an item read here is read with its meal held."""
    readers = await repository.foods_with_readers(tx, household_id, food_ids)
    if not readers:
        return []
    meal_ids = await repository.lock_future_food_meals(
        tx,
        readers,
        await _todays_by_owner(tx, household_id, clock.now() if now is None else now),
    )
    named = set(readers)
    return [
        MealItemRef(
            str(r["id"]), str(r["meal_id"]), str(r["food_id"]), str(r["user_id"]), r
        )
        for r in await repository.items_with_rule(tx, meal_ids)
        if r["follows"] and r["food_id"] is not None and str(r["food_id"]) in named
    ]


def figures_differ(
    old: Mapping[str, float | None], new: Mapping[str, float | None]
) -> bool:
    """Whether any nutrient of the recomputed item differs from the stored one."""
    for key in NUTRIENTS:
        a, b = old.get(key), new.get(key)
        if a is None or b is None:
            if a is not b:
                return True
        elif abs(a - b) > 1e-9:
            return True
    return False


def moved_totals(
    meal: Mapping[str, Any],
    old: Mapping[str, float | None],
    new: Mapping[str, float | None],
    sums: Mapping[str, float | None] | None,
) -> dict[str, Any]:
    """The patch that moves a meal's totals by one item's change only, so the meal's
    other items and a hand edit of it stay. A calorie total moves by the rounded new
    item minus the rounded old one. A figure the item no longer knows is the
    exception: null means unknown, never zero, so that total is what the meal's items
    now sum to (``sums``, null when none of them knows it), as a fresh log writes it.
    The rule for a total a person set; ``restated_totals`` decides when it applies."""
    patch: dict[str, Any] = {}
    for key in NUTRIENTS:
        was, now = old.get(key), new.get(key)
        if was == now or (
            was is not None and now is not None and abs(was - now) < 1e-9
        ):
            continue
        total = _num(meal.get(key))
        if now is None:
            known = (sums or {}).get(key)
            if key == "calories":
                stored = _stored_integer(known)
                patch[key] = None if stored is None else max(0, int(stored))
            else:
                patch[key] = known
        elif key == "calories":
            moved = (_stored_integer(now) or 0) - (_stored_integer(was) or 0)
            stored = _stored_integer((total or 0) + moved)
            patch[key] = None if stored is None else max(0, int(stored))
        else:
            moved = now - (was or 0.0)
            patch[key] = max(0.0, r1((total or 0.0) + moved))
    return patch


def fresh_totals(items: Iterable[Mapping[str, Any]]) -> dict[str, float | None]:
    """The totals a fresh log of these items stores for their meal: each nutrient's
    sum (``sum_item_nutrients``), calories rounded to the whole number the column
    holds."""
    return {
        k: _stored_integer(v) if k == "calories" else v
        for k, v in sum_item_nutrients(items).items()
    }


def _same_total(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) < 1e-9


def restated_totals(
    meal: Mapping[str, Any],
    before: Sequence[Mapping[str, float | None]],
    after: Sequence[Mapping[str, float | None]],
    steps: Sequence[tuple[Mapping[str, float | None], Mapping[str, float | None]]],
) -> dict[str, Any]:
    """The patch for a meal's totals once some of its items took new figures: the one
    rule of a recipe item's change and a food item's. ``before`` and ``after`` are the
    nutrients of every item of the meal as stored and as restated, in line order;
    ``steps`` are the changed items' ``(old, new)``. A nutrient whose total was what a
    fresh log of the items would store is what a fresh log of them stores now, so a
    meal nobody edited never drifts from its items however many follows it takes; a
    total a person set moves by the change alone (``moved_totals``), unless an item
    stops knowing the nutrient: then it is what the items that still know it add up to,
    whichever other items changed beside it and in whatever order. One no item changed
    keeps its value: the patch holds only the totals that moved, though the
    bulk write of a food item follow (``_restate_food_items``) stores all of a changed
    meal's totals again, each as the 15 significant digits a float written to a numeric
    column keeps (``numeric_column``), so a total with more digits loses the rest."""
    summed_before, summed_after = fresh_totals(before), fresh_totals(after)
    state = dict(meal)
    moved: dict[str, Any] = {}
    for old, new in steps:
        patch = moved_totals(state, old, new, summed_after)
        state.update(patch)
        moved.update(patch)
    lost = {
        key
        for old, new in steps
        for key in NUTRIENTS
        if old.get(key) is not None and new.get(key) is None
    }
    return {
        key: summed_after[key]
        if key in lost or _same_total(_num(meal.get(key)), summed_before[key])
        else value
        for key, value in moved.items()
    }


async def restate_recipe_item(
    tx: Tx, item: FutureRecipeItem, figures: Mapping[str, float | None]
) -> bool:
    """Give a stored recipe item its recomputed figures and move its meal's totals
    with that change (``restated_totals``). False when nothing differed."""
    if not figures_differ(item.figures, figures):
        return False
    meal = await repository.by_id(tx, item.owner_id, item.meal_id)
    if meal is None:  # pragma: no cover - the meal is locked
        return False
    rows = await repository.items_of(tx, item.owner_id, [item.meal_id])
    before = [{k: _num(row.get(k)) for k in NUTRIENTS} for row in rows]
    new = {k: figures.get(k) for k in NUTRIENTS}
    after = [
        new if str(row["id"]) == item.item_id else figs
        for row, figs in zip(rows, before, strict=True)
    ]
    await repository.update_item_figures(tx, item.item_id, item.owner_id, new)
    patch = restated_totals(meal, before, after, [(item.figures, figures)])
    if patch:
        await repository.update(tx, item.owner_id, item.meal_id, patch)
    return True


@dataclass(frozen=True, slots=True)
class FoodItemChange:
    """A food item whose figures differ from what its food gives now: what it holds
    and what it is to hold, nutrients and gram weight."""

    ref: MealItemRef
    old: dict[str, float | None]
    new: dict[str, float | None]
    old_grams: float | None
    new_grams: float | None


def _grams_differ(old: float | None, new: float | None) -> bool:
    if old is None or new is None:
        return old is not new
    return abs(old - new) > 1e-9


def food_item_change(
    ref: MealItemRef, effective: foods.EffectiveFood | None
) -> FoodItemChange | None:
    """What a food item holds against what logging its food in its amount and unit
    would write now, through ``snapshot_food_item`` (the one formula a fresh log, an
    amount edit and Again use): None when nothing differs, and for an item the food
    cannot give numbers to (a food archived or gone, an item with no amount or unit).
    An item whose unit the food cannot convert keeps its own snapshot, as an amount
    edit does."""
    food = None if effective is None else effective.food
    item = ref.item
    amount = _num(item.get("amount"))
    if food is None or food.archived_at or amount is None or amount <= 0:
        return None
    if not js_trim(item.get("unit") or ""):
        return None
    snap = snapshot_food_item(
        _to_recompute(_spec_for_changed(item, amount), item),
        food,
        int(item.get("sort_order") or 0),
    )
    new = {k: _num(snap[k]) for k in NUTRIENTS}
    old = {k: _num(item.get(k)) for k in NUTRIENTS}
    old_grams, new_grams = _num(item.get("grams")), _num(snap["grams"])
    if not figures_differ(old, new) and not _grams_differ(old_grams, new_grams):
        return None
    return FoodItemChange(ref, old, new, old_grams, new_grams)


async def _restate_food_items(tx: Tx, changes: Sequence[FoodItemChange]) -> None:
    """Write the changed figures of food items and move each meal's totals with them
    (``restated_totals``), in one statement for the items and one for the meals, after
    one that reads every item of those meals: the meals are held, so what is read here
    is what is written over."""
    meal_ids = sorted({c.ref.meal_id for c in changes})
    meals = {str(r["id"]): dict(r) for r in await repository.meals_by_ids(tx, meal_ids)}
    stored: dict[str, list[tuple[str, dict[str, float | None]]]] = {}
    for row in await repository.items_with_rule(tx, meal_ids):
        stored.setdefault(str(row["meal_id"]), []).append(
            (str(row["id"]), {k: _num(row.get(k)) for k in NUTRIENTS})
        )
    for meal_id in meal_ids:
        meal = meals.get(meal_id)
        if meal is None:  # pragma: no cover - the meal is locked
            continue
        mine = {c.ref.item_id: c for c in changes if c.ref.meal_id == meal_id}
        before = [figures for _, figures in stored[meal_id]]
        after = [
            dict(mine[item_id].new) if item_id in mine else figures
            for item_id, figures in stored[meal_id]
        ]
        steps = [
            (mine[item_id].old, mine[item_id].new)
            for item_id, _ in stored[meal_id]
            if item_id in mine
        ]
        meal.update(restated_totals(meal, before, after, steps))
    await repository.update_items_figures(
        tx, [(c.ref.item_id, {**c.new, "grams": c.new_grams}) for c in changes]
    )
    await repository.update_meals_totals(
        tx,
        [(i, {k: meals[i].get(k) for k in NUTRIENTS}) for i in meal_ids if i in meals],
    )


async def resnapshot_food_meals(
    tx: Tx, household_id: str, food_ids: Sequence[str]
) -> int:
    """The twin of ``recipes.resnapshot_recipe_meals`` for food items: give the food
    items of meals dated today or later (each in its owner's zone) the numbers their
    food gives now, and move each meal's totals by that change alone, so earlier meals,
    other items, a typed item and a hand edit of a meal stay. It reads ``tx`` as the
    recipe twin does (the caller's one transaction), takes the meals ``for update`` in
    id order and nothing else, and writes only the items whose figures differ, so a
    second run writes nothing. Returns how many items changed."""
    refs = await future_food_items(tx, household_id, food_ids)
    if not refs:
        return 0
    effective = await foods.effective_foods_by_ids(
        foods.store_of(tx), household_id, [r.food_id for r in refs]
    )
    changes = [
        change
        for ref in refs
        if (change := food_item_change(ref, effective.get(ref.food_id))) is not None
    ]
    if not changes:
        return 0
    await _restate_food_items(tx, changes)
    return len(changes)


FOLLOW_FOODS_PER_TRANSACTION = 100
"""How many foods' items one transaction re-snapshots: it holds the meals of those
foods until it commits, so an Open Food Facts update that changes hundreds of foods
takes a handful of short ones, not one that makes a person's edit wait."""

FAILED_FOLLOW = "re-snapshot of the meal items of foods %s failed"
"""The line that says a follow failed, and names the foods whose items stay as they
were (``tests/domains/nutrition/conftest.py`` fails a test that logs it)."""

_ONE_FOODS_FAULT = frozenset({"22", "23", "40"})
"""The SQLSTATE classes ``retry_foods_one_by_one`` retries."""


def _driver_error(error: BaseException) -> pg_errors.Error | None:
    """The driver's error under ``error``: a failed statement arrives as a
    ``DatabaseError`` that keeps it as its cause."""
    current: BaseException | None = error
    for _ in range(4):
        if current is None:
            return None
        if isinstance(current, pg_errors.Error):
            return current
        current = current.__cause__
    return None


def retry_foods_one_by_one(error: BaseException) -> bool:
    """Whether a follow of several foods that failed with ``error`` is worth following
    again one food at a time, each in its own transaction. Decided from the driver's
    error, by its SQLSTATE class (a deadlock and a serialisation failure are not
    subclasses of one type, so the class is what tells them):

    - **Retried.** Class 22, a data exception (a figure a column cannot hold: the
      integer ``meals.calories`` out of range is 22003), and class 23, an integrity
      violation (a check a figure breaks): one food's numbers failed the whole
      transaction, so the others follow once it is out of the way. Class 40, a
      deadlock Postgres broke (40P01) or a serialisation failure (40001): the
      transaction was rolled back for a concurrent write, and smaller ones hold fewer
      locks at once, so one try one by one is worth it (the pass is not tried again).
    - **Not retried, logged once for the chunk.** What would repeat for each food, each
      waiting first: a statement or lock timeout and a cancelled statement (57014 and
      55P03), a lost or unavailable connection (class 08, class 57, and an
      ``OperationalError`` or ``InterfaceError`` with no SQLSTATE), a pool with no
      connection to give (``PoolTimeout``), and an error that is no driver error at
      all (a bug here, which fails every food the same way)."""
    found = _driver_error(error)
    return found is not None and (found.sqlstate or "")[:2] in _ONE_FOODS_FAULT


async def _follow_foods_in_one_transaction(
    actor: Actor, household_id: str, food_ids: Sequence[str]
) -> int:
    async with run(actor) as tx:
        return await resnapshot_food_meals(tx, household_id, food_ids)


async def _follow_each_food(
    actor: Actor, household_id: str, food_ids: Sequence[str]
) -> int:
    """A chunk that failed, followed again with each food in a transaction of its own,
    so that only a food that fails stays stale and the log names it. A failure that
    would repeat for the next food (``retry_foods_one_by_one`` says no) ends the pass,
    and is logged once for the foods it leaves."""
    changed = 0
    for at, food_id in enumerate(food_ids):
        try:
            changed += await _follow_foods_in_one_transaction(
                actor, household_id, [food_id]
            )
        except Exception as err:
            if retry_foods_one_by_one(err):
                logger.exception(FAILED_FOLLOW, [food_id])
                continue
            logger.exception(FAILED_FOLLOW, list(food_ids[at:]))
            break
    return changed


async def resnapshot_food_items(
    actor: Actor, household_id: str, food_ids: Sequence[str]
) -> int:
    """Re-snapshot the food items of each owner's today and later after a change to
    these foods (an edit, a usual, a filed product, a merge, an undo, an Open Food
    Facts update, a stored fallback), one transaction per
    ``FOLLOW_FOODS_PER_TRANSACTION`` foods, all the items of those foods in it. A
    failure is logged and never raised: those items keep their last snapshot until the
    food's next write, as a recipe's meals do. When a transaction of several foods
    fails for a reason one food can have (``retry_foods_one_by_one``), its foods are
    followed again one at a time, so only the food that fails stays stale and the log
    names it; a failure that would repeat for each is logged once for the transaction.
    Returns how many items changed."""
    ids = [f for f in dict.fromkeys(food_ids) if f]
    ids = [f for f in ids if is_pg_uuid(f)]  # one that is no uuid fails its whole chunk
    changed = 0
    for start in range(0, len(ids), FOLLOW_FOODS_PER_TRANSACTION):
        chunk = ids[start : start + FOLLOW_FOODS_PER_TRANSACTION]
        try:
            changed += await _follow_foods_in_one_transaction(
                actor, household_id, chunk
            )
        except Exception as err:
            if len(chunk) == 1 or not retry_foods_one_by_one(err):
                logger.exception(FAILED_FOLLOW, chunk)
                continue
            logger.warning(
                "one transaction for %d foods ended in %s: following each food in "
                "its own transaction",
                len(chunk),
                type(_driver_error(err)).__name__,
            )
            changed += await _follow_each_food(actor, household_id, chunk)
    return changed


async def resnapshot_food_items_after_write(
    actor: Actor, household_id: str, food_ids: Sequence[str]
) -> None:
    """``resnapshot_food_items`` once a write that changes the numbers foods give has
    committed. The recipes domain installs it into ``core/recipe_follow.py``
    (``install_seams``), where ``after_food_write`` calls it beside the recipes'
    follow."""
    await resnapshot_food_items(actor, household_id, food_ids)


@dataclass(frozen=True, slots=True)
class InsertedRange:
    """The meals of one range write, oldest day first; ``deduplicated`` when the
    first day's key had already written them (a retry), then the stored batch."""

    meals: list[Row]
    deduplicated: bool


async def _stored_batch(tx: Tx, user_id: str, first_key: str) -> InsertedRange:
    """The meals a range's first-day key already wrote: its whole batch."""
    first = await repository.by_key(tx, user_id, first_key, "resolve idempotent meal")
    if first is None:  # pragma: no cover - the key was just seen
        raise LookupError("resolve idempotent meal: the meal is gone")
    batch_id = first.get("log_batch_id")
    meals = (
        await repository.batch_meals(tx, user_id, str(batch_id))
        if batch_id is not None
        else [first]
    )
    return InsertedRange(await repository.attach_items(tx, user_id, meals), True)


def _range_keys(
    user_id: str, meal: MealWrite, days: Sequence[profile.RangeDay], through: str
) -> list[str]:
    """The idempotency key of each day of a range: ``<idempotency_key>:<day>`` when
    the caller sent one, else the content's key carrying ``through`` and the first
    day."""
    return [
        f"{meal.idempotency_key}:{d.day}"
        if meal.idempotency_key is not None
        else meal_idempotency_key(
            user_id, meal, d.logged_at, through, first_day=days[0].day
        )
        for d in days
    ]


async def insert_meal_range(
    actor: Actor,
    user_id: str,
    write: MealWrite,
    days: Sequence[profile.RangeDay],
    through: str,
) -> InsertedRange:
    """One meal per day of ``days`` (two or more), each a copy of ``write`` at the
    day's own time, all in one transaction under a new ``log_batch_id``: every day
    or none. A copy's key is ``<idempotency_key>:<day>``, or with no key the
    content key carrying ``through``; when the first day's key already wrote a meal,
    nothing is written and that meal's batch is answered. A caller's key that
    already wrote a later day only is a different request, refused. With no key
    sent, any other overlap with an earlier identical range is no replay: the days
    whose plain key is taken get a key salted with the new batch id, so the whole
    range is written as fresh meals (identical meals are allowed)."""
    meal = replace(write, calories=_stored_integer(write.calories))
    keys = _range_keys(user_id, meal, days, through)
    batch_id = new_id()
    async with run(actor) as tx:
        found = await repository.existing_keys(tx, user_id, keys)
        if keys[0] in found:
            return await _stored_batch(tx, user_id, keys[0])
        if found and write.idempotency_key is not None:
            raise ApiError(
                Code.conflict,
                "That idempotency_key already wrote some of these days. Use a new "
                "key for a different range.",
            )
        if found:
            keys = [
                meal_idempotency_key(
                    user_id, meal, d.logged_at, through, batch_id, days[0].day
                )
                if key in found
                else key
                for d, key in zip(days, keys, strict=True)
            ]
        written: list[Row] = []
        for index, (day, key) in enumerate(zip(days, keys, strict=True)):
            done = await _write_meal(
                tx,
                user_id,
                write,
                meal,
                day.logged_at,
                key,
                batch_id,
                look_first=False,
            )
            if done.deduplicated:
                if index == 0:
                    return await _stored_batch(tx, user_id, key)
                raise ApiError(
                    Code.conflict, "A meal of this range was written by another call."
                )
            written.append(done.meal)
        return InsertedRange(written, False)


_UNSET: Any = object()


@dataclass(slots=True)
class MealPatch:
    """``Partial<MealInput>``: only the fields set (not ``_UNSET``) change."""

    description: Any = _UNSET
    meal_type: Any = _UNSET
    calories: Any = _UNSET
    protein_g: Any = _UNSET
    carbs_g: Any = _UNSET
    fat_g: Any = _UNSET
    fiber_g: Any = _UNSET
    sugar_g: Any = _UNSET
    alcohol_g: Any = _UNSET
    caffeine_mg: Any = _UNSET
    servings: Any = _UNSET
    logged_at: Any = _UNSET
    notes: Any = _UNSET
    items: Any = _UNSET
    item_digest: Any = _UNSET

    def given(self, name: str) -> bool:
        return getattr(self, name) is not _UNSET

    def get(self, name: str) -> Any:
        value = getattr(self, name)
        return None if value is _UNSET else value


def _updated_key(user_id: str, existing: Row, patch: MealPatch) -> str | None:
    """``updatedMealIdempotencyKey``: a server-derived key follows the content."""
    if not str(existing.get("idempotency_key") or "").startswith("auto:"):
        return None

    def kept(name: str) -> Any:
        return patch.get(name) if patch.given(name) else existing.get(name)

    calories = (
        _stored_integer(patch.get("calories"))
        if patch.given("calories")
        else existing.get("calories")
    )

    def either(name: str) -> Any:
        given = patch.get(name)
        return given if given is not None else existing.get(name)

    merged = MealWrite(
        description=either("description"),
        meal_type=either("meal_type"),
        calories=calories,
        protein_g=kept("protein_g"),
        carbs_g=kept("carbs_g"),
        fat_g=kept("fat_g"),
        notes=either("notes"),
        item_digest=patch.get("item_digest"),
    )
    logged_at = (
        patch.get("logged_at")
        if patch.get("logged_at") is not None
        else profile.js_iso(profile.parse_instant(existing["logged_at"]))
    )
    return meal_idempotency_key(user_id, merged, logged_at)


def is_quick_log(items: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a meal's items are a quick log's: one item, whose totals were typed."""
    return len(items) == 1 and bool(items[0].get("typed_totals"))


# ---------------------------------------------------------------------------
# Locked meals: while ``strict-macros`` is on a meal's totals are the sum of its
# items, so a meal with no items cannot change its totals or take items.

TOTALS_FROM_ITEMS = (
    "A meal's totals are the sum of its items. Change an item's amount instead."
)
LOGGED_WITH_TOTALS_AND_ITEMS = (
    "A meal's totals are the sum of its items. Send the items without totals, or "
    "the totals without items."
)
MEAL_LOCKED = (
    "This meal has no items, so its totals and items cannot change. Its time, meal "
    "type, description and notes can, and it can be deleted."
)
MEAL_LOCKED_AGAIN = (
    "This meal has no items, so it cannot be logged again. Delete it, or log a meal "
    "with items."
)
MEAL_NEEDS_ITEM = "A meal needs at least one item; delete the meal instead"


def is_locked_meal(item_count: int) -> bool:
    """The one rule for a locked meal, which every refusal and every meal row's
    ``locked`` ask: it has no items. A quick log has one item, so it is not locked."""
    return item_count == 0


def refuse_item_change(
    item_count: int, *, adds: bool, empties: bool, totals: bool
) -> None:
    """The refusal for a change to a meal that holds ``item_count`` items, while
    ``strict-macros`` is on (the caller read the flag once and calls this only
    then). A locked meal refuses items and totals (``adds``, ``totals``: a servings
    change is one); an item meal refuses to be left with none (``empties``). Time,
    meal type, description and notes are no change of either."""
    if is_locked_meal(item_count):
        if adds or totals:
            raise ApiError(Code.meal_locked, MEAL_LOCKED)
    elif empties:
        raise ApiError(Code.meal_needs_item, MEAL_NEEDS_ITEM)


async def write_household(
    household_id_of: Callable[[], Awaitable[str]], *, needed: bool
) -> tuple[str, bool]:
    """The household a meal write is in and whether ``strict-macros`` is on for it,
    read once for all this domain decides about the write (the foods domain's check
    of a food's numbers reads it itself). ``needed`` is a write that names foods: a
    person in no household is refused as it always was. Any other write of a person
    with none has no food to keep and no flag to read."""
    if needed:
        household_id = await household_id_of()
    else:
        kept = await _household_to_keep_food(household_id_of)
        if kept is None:
            return "", False
        household_id = kept
    return household_id, await foods.strict_macros_on(household_id)


async def update_meal(
    actor: Actor,
    user_id: str,
    meal_id: str,
    patch: MealPatch,
    *,
    strict: bool = False,
) -> Row:
    """``updateMeal``: change the given fields; items given replace the meal's.
    ``strict`` is ``strict-macros`` as the caller read it once for the write: a
    meal with no items then refuses items and totals, and an item meal refuses to be
    left with none, before anything is written."""
    async with run(actor) as tx:
        # Under the flag the meal is locked first, so the count of its items below is
        # of the meal as the edit before this one left it, and no edit slips items onto
        # a meal with none or empties one that has them between the count and the write.
        existing = await repository.by_id(
            tx, user_id, meal_id, "update meal", lock=strict
        )
        if existing is None:
            raise ApiError(Code.not_found, "Failed to update meal: meal not found")
        if strict:
            new_items = patch.get("items")
            held = (await repository.item_counts(tx, user_id, [meal_id])).get(
                str(existing["id"]), 0
            )
            refuse_item_change(
                held,
                adds=bool(new_items),
                empties=new_items is not None and not new_items,
                totals=patch.given("servings")
                or any(patch.given(k) for k in NUTRIENTS),
            )
        update: dict[str, Any] = {}
        if patch.given("description"):
            update["description"] = weight.decode_escape_sequences(patch.description)
        if patch.given("meal_type"):
            update["meal_type"] = patch.meal_type
        if patch.given("calories"):
            update["calories"] = _stored_integer(patch.calories)
        for key in NUTRIENTS[1:]:
            if patch.given(key):
                update[key] = getattr(patch, key)
        if patch.given("logged_at"):
            update["logged_at"] = patch.logged_at
        if patch.given("notes"):
            update["notes"] = (
                weight.decode_escape_sequences(patch.notes)
                if patch.notes is not None
                else None
            )
        if patch.given("servings"):
            update["servings"] = (
                None
                if patch.servings is None
                else math_round(patch.servings * 100) / 100
            )
        elif existing.get("servings") is not None and (
            patch.given("items") or any(patch.given(k) for k in NUTRIENTS)
        ):
            update["servings"] = None
        new_key = _updated_key(user_id, existing, patch)
        if new_key is not None:
            update["idempotency_key"] = new_key
        saved = (
            await repository.update(tx, user_id, meal_id, update)
            if update
            else existing
        )
        saved["items"] = (
            await repository.replace_items(
                tx, user_id, saved["id"], patch.items, new_id
            )
            if patch.get("items") is not None
            else await repository.items_of(tx, user_id, [saved["id"]])
        )
        typed = {k: getattr(patch, k) for k in NUTRIENTS if patch.given(k)}
        if typed and is_quick_log(saved["items"]):
            # The one item of a quick log holds the numbers typed for the meal, so a
            # number given for the meal is the item's too: Again and an amount change
            # read it. Next to new items it fills only what they do not know.
            item = saved["items"][0]
            if patch.get("items") is not None:
                typed = {k: v for k, v in typed.items() if item[k] is None}
            if typed:
                await repository.update_item_figures(tx, item["id"], user_id, typed)
                item.update(typed)
        return saved


@dataclass(frozen=True, slots=True)
class Logged:
    """A meal written by ``log_meal`` or ``edit_meal``; ``notes`` are what the
    caller is told about the figures (each starts with a blank line). ``meal`` is
    the earliest day's; ``meal_ids`` are every meal written, in date order, and
    ``log_batch_id`` the batch of a range of two days or more."""

    meal: Row
    deduplicated: bool
    notes: list[str]
    meal_ids: tuple[str, ...] = ()
    log_batch_id: str | None = None
    strict: bool = False
    """``strict-macros`` as the write read it, for the note the tool adds after it."""


def _item_notes(fields: Mapping[str, Any], computed: ItemsWrite) -> list[str]:
    notes: list[str] = []
    if caller_sent_totals(fields):
        notes.append(f"\n\n{COMPUTED_TOTALS_WARNING}")
    if computed.unknown_note:
        notes.append(computed.unknown_note)
    return notes


# ---------------------------------------------------------------------------
# A quick log: typed totals and no items


QUICK_LOG_NEXT_STEP = (
    " Ask the person for what is missing, then send the log again with all four "
    "macros: calories, protein_g, carbs_g and fat_g. If the household already has "
    "this food (search_food), log it with items instead: its food_id, an amount "
    "and a unit, and no totals."
)
"""What an agent does about a quick log that is short of macros: give all four, or,
when the household has the food its description names, log it with items. It is not
to save a food with ``upsert_food``: one meal's numbers are for a serving, not per
100 g."""

QUICK_LOG_NAME_UNITS = 100
"""The longest name a quick log's food takes, in UTF-16 units: the longest a shared
recipe's food name may be, and far under the name index's size limit in any script."""


@dataclass(frozen=True, slots=True)
class MealTotals:
    """The eight nutrition fields of a ``log_meal`` with no items. None is unknown,
    and a typed zero is a number."""

    calories: float | None = None
    protein_g: float | None = None
    carbs_g: float | None = None
    fat_g: float | None = None
    fiber_g: float | None = None
    sugar_g: float | None = None
    alcohol_g: float | None = None
    caffeine_mg: float | None = None

    @classmethod
    def of(cls, write: MealWrite) -> MealTotals:
        return cls(**{k: getattr(write, k) for k in NUTRIENTS})

    def values(self) -> dict[str, float | None]:
        return {k: getattr(self, k) for k in NUTRIENTS}

    @property
    def missing(self) -> tuple[str, ...]:
        """The macros not typed, in the order a refusal names them."""
        return tuple(k for k in foods.MACRO_KEYS if getattr(self, k) is None)


def quick_log_name(description: str) -> str:
    """The name a quick log's food takes from its description: the text as the meal
    keeps it, trimmed, and when it is longer than ``QUICK_LOG_NAME_UNITS`` UTF-16
    units its first ones, cut at the last space within them (or at the limit when
    there is none). A character is never split: a pair of units stays whole, and a
    joiner is not left dangling. The cut looks only at those first units, so two
    descriptions that start the same name one food. Refused when nothing is left."""
    text = js_trim(weight.decode_escape_sequences(description))
    if not text:
        raise foods.FoodsInputError("Enter a food name.")
    if js_length(text) <= QUICK_LOG_NAME_UNITS:
        return text
    used = end = 0
    for char in text:
        used += 2 if ord(char) > 0xFFFF else 1
        if used > QUICK_LOG_NAME_UNITS:
            break
        end += 1
    head = text[:end]
    spaces = list(JS_SPACE_RUN.finditer(head))
    name = js_trim(head[: spaces[-1].start()] if spaces else head)
    return name.rstrip("\u200d") or head


QUICK_CALORIES = "Quick calories"
"""The name the quick-log sheet fills in until someone names what they ate: a log left
with it makes no food and uses none."""

QUICK_CALORIES_REFUSAL = "Name what you ate, so it can be saved as a food."


def is_quick_calories(description: str) -> bool:
    """Whether a log's description is still ``Quick calories``, read as the api reads
    any food's name: its literal escapes decoded and the JavaScript whitespace around it
    trimmed (tab, line breaks, the no-break space and the rest of that set), the runs of
    that whitespace inside it made one space, and upper case ignored
    (``normalize_food_name``). So ``  QUICK CALORIES\t``, ``Quick\u00a0\u00a0calories``
    and ``Quick calories`` are one name; ``Quick-calories``, ``Quick calories lunch``
    and a name with a zero-width space in it are not. A description with no name in it
    is not this one: it is refused as it always was."""
    try:
        name = quick_log_name(description)
    except foods.FoodsInputError:
        return False
    placeholder = foods.normalize_food_name(QUICK_CALORIES)
    return foods.normalize_food_name(name) == placeholder


async def quick_log_food(
    store: foods.FoodsStore,
    household_id: str,
    actor: Actor,
    description: str,
    totals: MealTotals,
) -> foods.Food:
    """The food a quick log is of: the household's live food with the name the
    description makes (found as ``find_or_create_manual_food`` finds one, and then
    never changed), else a new plain food holding the typed numbers for one serving,
    marked ``quick_logged``. It has no weight: the numbers sit in the per 100 g columns,
    but only "each" scales them, by the count, and a weight per piece is stored only when
    someone types one. Losing the name to a log made at once reuses that log's food."""
    return await foods.find_or_create_manual_food(
        store,
        household_id,
        "food",
        quick_log_name(description),
        fields={
            **totals.values(),
            "nutrition_basis": "100g",
            "nutrition_source": "manual",
            "default_unit": "each",
            "quick_logged": True,
            "created_by": getattr(actor, "user_id", None),
        },
    )


def _quick_item(
    household_id: str, food: foods.Food, totals: MealTotals
) -> dict[str, Any]:
    """The one item of a quick log's meal: one "each" of its food, with the typed
    numbers as its own snapshot and no gram weight."""
    return {
        "household_id": household_id,
        "food_id": food.id,
        "recipe_id": None,
        "label": food.name,
        "amount": 1.0,
        "unit": "each",
        "grams": None,
        "portions": None,
        "recipe_version": None,
        **totals.values(),
        "sort_order": 0,
        "typed_totals": True,
    }


async def _quick_log(
    actor: Actor,
    user_id: str,
    write: MealWrite,
    days: list[profile.RangeDay] | None,
    through: str | None,
    household_id: str,
    strict: bool,
) -> Logged:
    """A ``log_meal`` with typed totals and no items. With all four macros it is one
    transaction: the food (found by name or made), the meal and its item. With fewer
    it is the totals-only meal it always was, or, with ``strict-macros`` on (``strict``,
    read once by the caller), refused before anything is written. A log still named
    "Quick calories" makes no food even with all four (``is_quick_calories``)."""
    totals = MealTotals.of(write)
    if totals.missing:
        if strict:
            # It is the log that lacks numbers, whatever the household holds under
            # its name, so the answer speaks of the log.
            short = foods.ShortFood(quick_log_name(write.description), totals.missing)
            raise foods.needs_macros_error(
                [short],
                next_step=QUICK_LOG_NEXT_STEP,
                detail=f"This log needs {short.words}.",
            )
        return await _write_logged(actor, user_id, write, days, through, [], strict)
    if is_quick_calories(write.description):
        # The sheet's own placeholder name: no food is made for it, and none that has
        # the name is used. With ``strict-macros`` on it waits for a name; off, it is
        # the totals-only meal it always was.
        if strict:
            raise ApiError(
                Code.invalid_input, QUICK_CALORIES_REFUSAL, field="description"
            )
        return await _write_logged(actor, user_id, write, days, through, [], strict)
    if days is None and write.logged_at is None:
        write = replace(write, logged_at=profile.js_iso(clock.now()))
    async with run(actor) as tx:
        if await _already_written(tx, user_id, write, days, through):
            # A retry, also of a meal an earlier version wrote with no item: the
            # stored meal answers, and no food is made for it.
            return await _write_logged(actor, user_id, write, days, through, [], strict)
        food = await quick_log_food(
            foods.store_of(tx), household_id, actor, write.description, totals
        )
        item = _quick_item(household_id, food, totals)
        with_item = replace(write, items=[item], item_digest=None)
        return await _write_logged(actor, user_id, with_item, days, through, [], strict)


async def _already_written(
    tx: Tx,
    user_id: str,
    write: MealWrite,
    days: list[profile.RangeDay] | None,
    through: str | None,
) -> bool:
    """Whether the key this write would be stored under already wrote a meal (the
    first day's, for a range). The key is the content's, so it does not change with
    the item a quick log adds."""
    meal = replace(write, calories=_stored_integer(write.calories))
    if days is not None and through is not None:
        (first, *_) = _range_keys(user_id, meal, days, js_trim(through))
        return bool(await repository.existing_keys(tx, user_id, [first]))
    logged_at = meal.logged_at if meal.logged_at is not None else ""
    key = _day_key(user_id, meal, logged_at)
    return await repository.by_key(tx, user_id, key) is not None


async def _household_to_keep_food(
    household_id_of: Callable[[], Awaitable[str]],
) -> str | None:
    """The household a quick log keeps its food in, or ``None`` for a signed-in
    person who has none. Only that refusal is swallowed: any other failure of the
    lookup is the caller's."""
    try:
        return await household_id_of()
    except ApiError as error:
        if error.code == Code.forbidden and error.detail == NOT_A_MEMBER:
            return None
        raise


async def log_meal(
    actor: Actor,
    user_id: str,
    write: MealWrite,
    items: Sequence[MealItemSpec] | None,
    household_id_of: Callable[[], Awaitable[str]],
    on_similar: Literal["ask", "create"] = "ask",
    base_recipe: bool = False,
    *,
    through: str | None = None,
    check_numbers: bool = False,
    unsent: frozenset[str] = frozenset(),
) -> Logged:
    """Log a meal: free text as given, or built from ``items`` (foods and recipe
    portions), whose snapshot totals replace any figures in ``write``. The one
    write path behind ``log_meal``, the web's log sheet and the kitchen and recipe
    domains. ``foods.SimilarFoodsError`` when ``on_similar`` is ``ask`` and a named
    item is close to a catalog food. ``base_recipe`` logs a recipe item from the
    household's base recipe rather than ``user_id``'s own version. ``through`` (a
    ``YYYY-MM-DD`` day) writes one copy per day from the meal's day through it, in
    one transaction under one ``log_batch_id``; a ``through`` equal to the day is
    the plain one-day write.

    ``check_numbers`` is for a person naming foods (the route and the tool): while
    ``strict-macros`` is on, or when an item came with ``macros``, every food ends
    with all four macros or the meal is refused, all in one transaction
    (``_write_items_checked``).

    While ``strict-macros`` is on a log with neither items nor a total is refused as a
    quick log with fewer than four macros is: its meal would have no items, so no
    number could ever be put on it. ``unsent`` are the nutrients the caller sent as
    null (``NutrientArgs.null_nutrients``): while the flag is on they are not sent, and
    with it off they are the 0 they read as."""
    days = await _range_of(actor, user_id, write, through)
    # The flag is read once, here, for the whole write. A person with no household has
    # nowhere to keep a food and no flag: the meal is the one they always logged.
    household_id, strict = await write_household(household_id_of, needed=bool(items))
    if strict and unsent:
        write = replace(write, **dict.fromkeys(unsent))
    typed = caller_sent_totals({k: getattr(write, k) for k in NUTRIENTS})
    if items and typed and strict:
        raise ApiError(Code.meal_totals_from_items, LOGGED_WITH_TOTALS_AND_ITEMS)
    if not items and household_id and (typed or strict):
        return await _quick_log(
            actor, user_id, write, days, through, household_id, strict
        )

    async def snapshot_and_write(resolved: ResolvedItems | None) -> Logged:
        notes: list[str] = []
        to_write = write
        if resolved is not None:
            computed = await snapshot_meal_items(
                actor, household_id, resolved, None if base_recipe else user_id
            )
            notes = _item_notes({k: getattr(write, k) for k in NUTRIENTS}, computed)
            to_write = MealWrite(
                description=write.description or computed.description,
                meal_type=write.meal_type,
                notes=write.notes,
                idempotency_key=write.idempotency_key,
                logged_at=write.logged_at,
                **computed.totals,
                items=computed.items,
                item_digest=computed.item_digest,
            )
        return await _write_logged(
            actor, user_id, to_write, days, through, notes, strict
        )

    if check_numbers and items and await _checks_numbers(household_id, items, strict):
        return await _write_items_checked(
            actor, household_id, items, on_similar, snapshot_and_write
        )
    # The catalog commits before the recipe's share is taken; only the snapshot and
    # the insert share one transaction.
    resolved = (
        await resolve_meal_items(actor, household_id, items, on_similar)
        if items
        else None
    )
    async with one_transaction_if_recipe(actor, specs_have_recipe(items)):
        return await snapshot_and_write(resolved)


async def log_computed(
    actor: Actor, user_id: str, write: MealWrite, through: str | None
) -> Logged:
    """A meal whose figures are already worked out (a recipe portion), written as
    ``log_meal`` writes one: a single day, or a range with ``through``."""
    days = await _range_of(actor, user_id, write, through)
    return await _write_logged(actor, user_id, write, days, through, [])


async def _write_logged(
    actor: Actor,
    user_id: str,
    write: MealWrite,
    days: list[profile.RangeDay] | None,
    through: str | None,
    notes: list[str],
    strict: bool = False,
) -> Logged:
    if days is not None and through is not None:
        done = await insert_meal_range(
            actor,
            user_id,
            replace(write, logged_at=days[0].logged_at),
            days,
            js_trim(through),
        )
        first = done.meals[0]
        return Logged(
            first,
            done.deduplicated,
            notes,
            tuple(str(m["id"]) for m in done.meals),
            None if first.get("log_batch_id") is None else str(first["log_batch_id"]),
            strict,
        )
    inserted = await insert_meal(actor, user_id, write)
    return Logged(
        inserted.meal,
        inserted.deduplicated,
        notes,
        (str(inserted.meal["id"]),),
        None,
        strict,
    )


def range_note(logged: Logged) -> str:
    """What a range write adds to the tool's text: how many meals it wrote (or
    found, on a retry), their ids in date order and the batch they share. Nothing
    for a one-day meal."""
    if len(logged.meal_ids) < 2:
        return ""
    tags = "".join(foods.id_tag(i) for i in logged.meal_ids)
    return (
        f"\n\n{'Found' if logged.deduplicated else 'Logged'} "
        f"{len(logged.meal_ids)} meals in one range (log_batch_id "
        f"{logged.log_batch_id}); the meal above is the first day's. All the "
        f"meals, in date order:{tags}. To remove a range, delete_meal with "
        'scope "following" on its first day.'
    )


async def _range_of(
    actor: Actor, user_id: str, write: MealWrite, through: str | None
) -> list[profile.RangeDay] | None:
    """The days a write with ``through`` covers (None without one, and for a
    ``through`` equal to the day: a plain one-day meal), refused when ``through``
    is not a usable day. Read before anything is written."""
    if through is None:
        return None
    tz = await viewer_timezone(actor, user_id)
    now = clock.now()
    first = write.logged_at if write.logged_at is not None else profile.js_iso(now)
    days = profile.range_days(
        profile.to_ms(profile.parse_instant(first)),
        through,
        tz,
        profile.date_in_tz(now, tz),
    )
    return days if len(days) > 1 else None


async def _with_typed_items(
    actor: Actor, user_id: str, meal_id: str, specs: Sequence[MealItemSpec]
) -> list[MealItemSpec]:
    """``specs`` with each line of a food the meal holds an item of whose totals were
    typed (a quick log's) set to re-create that item (``logged``), so the same food
    in the same unit keeps what was typed, scaled by the new amount. An item is
    taken by one line only, and a line that has one keeps it: this runs before the
    foods are looked up and again after, when a line that gave a name has its food."""
    taken = {str(spec.logged["id"]) for spec in specs if spec.logged is not None}
    async with run(actor) as tx:
        held = [
            i
            for i in await repository.items_of(tx, user_id, [meal_id])
            if i.get("typed_totals") and i.get("food_id") and str(i["id"]) not in taken
        ]
    if not held:
        return list(specs)
    out: list[MealItemSpec] = []
    for spec in specs:
        item = (
            next((i for i in held if _same_uuid(i["food_id"], spec.food_id)), None)
            if spec.logged is None
            else None
        )
        if item is None:
            out.append(spec)
            continue
        held.remove(item)
        out.append(replace(spec, logged=item))
    return out


async def _refuse_item_change_of(
    actor: Actor, user_id: str, meal_id: str, items: Sequence[MealItemSpec]
) -> None:
    """The refusal for ``items`` sent to this meal, before any food they name is
    looked up or made: nothing is written on a refusal. A meal that is not there, or
    an id that is no uuid, is left to the write, which answers it as it always did. The
    write counts the meal's items again under its row lock and decides on that."""
    if not is_pg_uuid(meal_id):
        return
    async with run(actor) as tx:
        meal = await repository.by_id(tx, user_id, meal_id, "update meal")
        if meal is None:
            return
        counts = await repository.item_counts(tx, user_id, [str(meal["id"])])
        held = counts.get(str(meal["id"]), 0)
    refuse_item_change(held, adds=bool(items), empties=not items, totals=False)


async def edit_meal(
    actor: Actor,
    user_id: str,
    meal_id: str,
    given: Mapping[str, Any],
    items: Sequence[MealItemSpec] | None,
    household_id_of: Callable[[], Awaitable[str]],
    *,
    check_numbers: bool = False,
    unsent: frozenset[str] = frozenset(),
) -> Logged:
    """Change the fields in ``given``; with ``items``, the meal's items and totals
    are rebuilt from them (``update_meal``'s path). ``check_numbers`` and ``unsent``
    are as for ``log_meal``."""
    household_id, strict = await write_household(household_id_of, needed=bool(items))
    if strict:
        if caller_sent_totals(given, unsent):
            raise ApiError(Code.meal_totals_from_items, TOTALS_FROM_ITEMS)
        # A nutrient sent as null changes nothing while the totals are the items' sum.
        given = {k: v for k, v in given.items() if k not in NUTRIENTS}
        if items is not None:
            await _refuse_item_change_of(actor, user_id, meal_id, items)
    if items:
        # Before the foods are looked up: a line that only changes a quick log's
        # amount may name a food archived or merged away since.
        items = await _with_typed_items(actor, user_id, meal_id, items)

    async def was_quick_log() -> bool:
        """A quick log that is still one keeps the text typed for it, as its edit sheet
        does: its item is named by its food, which may hold less of that text."""
        async with run(actor) as tx:
            return is_quick_log(await repository.items_of(tx, user_id, [meal_id]))

    async def snapshot_and_write(resolved: ResolvedItems | None) -> Logged:
        patch = dict(given)
        notes: list[str] = []
        if resolved is not None:
            resolved = ResolvedItems(
                await _with_typed_items(actor, user_id, meal_id, resolved.specs),
                resolved.food_ids,
            )
            computed = await snapshot_meal_items(actor, household_id, resolved, user_id)
            notes = _item_notes(given, computed)
            if patch.get("description") is None:
                patch.pop("description", None)
                if not (is_quick_log(computed.items) and await was_quick_log()):
                    patch["description"] = computed.description
            patch = {
                **patch,
                **computed.totals,
                "items": computed.items,
                "item_digest": computed.item_digest,
            }
        meal = await update_meal(
            actor, user_id, meal_id, MealPatch(**patch), strict=strict
        )
        return Logged(meal, False, notes, (str(meal["id"]),), None, strict)

    if check_numbers and items and await _checks_numbers(household_id, items, strict):
        return await _write_items_checked(
            actor, household_id, items, None, snapshot_and_write
        )
    resolved = await resolve_meal_items(actor, household_id, items) if items else None
    async with one_transaction_if_recipe(actor, specs_have_recipe(items)):
        return await snapshot_and_write(resolved)


async def get_meal(actor: Actor, user_id: str, meal_id: str) -> Row | None:
    """``getMealById``: the meal with its items and ``later_in_batch``, or None."""
    tz = await profile.user_timezone(actor, user_id)
    async with run(actor) as tx:
        meal = await repository.by_id(tx, user_id, meal_id)
        if meal is None:
            return None
        (marked,) = await mark_batches(tx, user_id, [meal], tz)
        return (await repository.attach_items(tx, user_id, [marked]))[0]


type DeleteScope = Literal["one", "following"]


async def _meals_to_delete(
    tx: Tx, tz: str, user_id: str, meal_id: str, scope: DeleteScope
) -> list[Row]:
    """The person's meals a delete of ``meal_id`` takes, oldest first, **locked**
    ``for update`` (the lock comes first, before anything is recorded or deleted):
    that meal; and for ``following`` of a meal in a batch, every meal of the same
    batch and person on or after that meal's local day, edited ones included. An id
    that is no uuid, or no meal of the person's, takes nothing."""
    if not is_pg_uuid(meal_id):
        return []
    meal = await repository.by_id(tx, user_id, meal_id)
    if meal is None:
        return []
    batch_id = meal.get("log_batch_id")
    if scope == "one" or batch_id is None:
        locked = await repository.lock_one(tx, user_id, meal_id)
        return [] if locked is None else [locked]
    # One ordered statement locks the whole batch, so two concurrent deletes of
    # one batch take its rows in the same order and cannot deadlock.
    batch = await repository.lock_batch(tx, user_id, str(batch_id))
    tapped = next((m for m in batch if str(m["id"]) == meal_id), None)
    if tapped is None:
        return []
    day = profile.date_in_tz(profile.parse_instant(tapped["logged_at"]), tz)
    since = profile.zoned_day_start_utc(day, tz)
    found = [
        m
        for m in batch
        if profile.to_ms(profile.parse_instant(m["logged_at"])) >= since
    ]
    # Locked in id order; answered in date order.
    found.sort(
        key=lambda m: (
            profile.to_ms(profile.parse_instant(m["logged_at"])),
            str(m["id"]),
        )
    )
    return found


async def delete_meal_scoped(
    actor: Actor, user_id: str, meal_id: str, scope: DeleteScope = "one"
) -> list[str]:
    """Delete one of the person's meals, or with ``following`` the meal and the
    later days of its batch, in one transaction that locks them first. The ids
    deleted in date order; none when the meal is not the person's. (The web's
    delete: no undo, as web deletes work.)"""
    tz = await viewer_timezone(actor, user_id)
    async with run(actor) as tx:
        found = await _meals_to_delete(tx, tz, user_id, meal_id, scope)
        ids = [str(m["id"]) for m in found]
        await repository.delete_ids(tx, user_id, ids)
    return ids


def _window(start: str, end: str, tz: str) -> tuple[str, str]:
    lower = profile.js_iso(profile.zoned_day_start_utc(start, tz))
    upper = profile.js_iso(profile.zoned_next_day_start_utc(end, tz))
    return lower, upper


async def mark_batches(tx: Tx, user_id: str, meals: list[Row], tz: str) -> list[Row]:
    """Each meal with ``later_in_batch``: how many other meals of the person's in
    its ``log_batch_id`` a ``following`` delete takes with it, that is those on or
    after the meal's local day (0 for a meal with no batch). The web shows "Delete
    this and later" only above 0, and counts its confirm from it."""
    for meal in meals:
        meal["later_in_batch"] = 0
    batches = sorted({str(m["log_batch_id"]) for m in meals if m.get("log_batch_id")})
    if not batches:
        return meals
    days: dict[str, list[str]] = {}
    for row in await repository.batch_times(tx, user_id, batches):
        days.setdefault(str(row["log_batch_id"]), []).append(
            ins.date_in_tz(row["logged_at"], tz)
        )
    for meal in meals:
        if meal.get("log_batch_id"):
            mine = ins.date_in_tz(meal["logged_at"], tz)
            on_or_after = sum(
                1 for day in days[str(meal["log_batch_id"])] if day >= mine
            )
            meal["later_in_batch"] = max(on_or_after - 1, 0)
    return meals


async def meals_between(
    actor: Actor, user_id: str, start: str, end: str, tz: str, *, items: bool = True
) -> list[Row]:
    """``getMealsInRange``: the meals from the start of local day ``start`` to the
    end of ``end``, oldest first, with their items and ``later_in_batch``."""
    lower, upper = _window(start, end, tz)
    async with run(actor) as tx:
        meals = await mark_batches(
            tx, user_id, await repository.in_window(tx, user_id, lower, upper), tz
        )
    if not items:
        return meals
    async with run(actor) as tx:
        return await repository.attach_items(tx, user_id, meals)


def days_of(meals: Sequence[Row], tz: str) -> list[dict[str, Any]]:
    """Each local day with a meal: its count and totals, oldest first; a nutrient
    no meal of the day recorded is None, not zero (the web's day sheet)."""
    by_day: dict[str, list[Row]] = {}
    for meal in meals:
        by_day.setdefault(ins.date_in_tz(meal["logged_at"], tz), []).append(meal)
    out: list[dict[str, Any]] = []
    for day, day_meals in by_day.items():
        totals: dict[str, Any] = dict(sum_meals(day_meals))
        for key, carried in nutrient_presence(day_meals).items():
            if not carried:
                totals[key] = None
        out.append({"date": day, "meal_count": len(day_meals), **totals})
    return out


async def day_totals(
    actor: Actor, user_id: str, date: str, tz: str
) -> dict[str, float]:
    """``sumMeals(getMealsByDate(...))``: the day's meal totals, oldest first, a null
    adding nothing (``water_ml`` is 0)."""
    lower, upper = _window(date, date, tz)
    async with run(actor) as tx:
        rows = await repository.totals_in_window(tx, user_id, lower, upper)
    return sum_meals(rows)


async def count_meals(actor: Actor, user_id: str) -> int:
    async with run(actor) as tx:
        return await repository.count(tx, user_id)


def tokenize_query(query: str) -> list[str]:
    return [t for t in JS_SPACE_RUN.split(query.lower()) if t][:5]


async def search_meals(
    actor: Actor,
    user_id: str,
    queries: Sequence[str],
    limit: int,
    since_iso: str,
    tz: str,
) -> list[Row]:
    """``searchMeals``: meals whose description or notes hold every word of one of
    the queries, newest first. Only past meals: a meal pre-logged after the
    person's today is not history yet (D10), so the search ends with today."""
    tokenized = [t for t in (tokenize_query(q) for q in queries) if t]
    if not tokenized:
        return []
    today = profile.date_in_tz(clock.now(), tz)
    before_iso = _window(today, today, tz)[1]
    merged: list[Row] = []
    seen: set[str] = set()
    async with run(actor) as tx:
        for tokens in tokenized:
            for column in ("description", "notes"):
                for meal in await repository.search(
                    tx, user_id, tokens, column, limit, since_iso, before_iso
                ):
                    if meal["id"] not in seen:
                        seen.add(meal["id"])
                        merged.append(meal)
    # Newest first, ties in the order found (a stable sort, as JS's).
    # ``localeCompare``: ICU orders '.' before '+', so a fractional second sorts
    # after the whole second it starts, unlike a code-unit compare.
    merged.sort(key=lambda m: sort_key(str(m["logged_at"])), reverse=True)
    async with run(actor) as tx:
        return await repository.attach_items(tx, user_id, merged[:limit])


# ---------------------------------------------------------------------------
# search_meals' answer (``search.ts``)


def _normalize_description(description: str) -> str:
    text = JS_SPACE_RUN.sub(" ", js_trim(description.lower()))
    return re.sub(r"[.,!]+$", "", text)


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    return (
        ordered[mid] if len(ordered) % 2 == 1 else (ordered[mid - 1] + ordered[mid]) / 2
    )


def _median_of(
    meals: Sequence[Row], key: str, rounding: Callable[[float], float]
) -> float | None:
    m = _median([v for v in (meal.get(key) for meal in meals) if v is not None])
    return None if m is None else rounding(m)


def _items(meal: Mapping[str, Any]) -> list[Row]:
    items: list[Row] | None = meal.get("items")
    return items or []


def _variation_key(meal: Row) -> str:
    items = _items(meal)
    with_food = [i["food_id"] for i in items if i.get("food_id")]
    if with_food and len(with_food) == len(items):
        return "foods:" + "\0".join(sorted(set(with_food)))
    return "text:" + _normalize_description(meal["description"])


@dataclass(slots=True)
class _Variation:
    label: str
    count: int
    last_logged_at: str
    typical: dict[str, float | None] = field(default_factory=dict[str, float | None])


def _variations(meals: Sequence[Row]) -> list[_Variation]:
    groups: dict[str, list[Row]] = {}
    for meal in meals:
        groups.setdefault(_variation_key(meal), []).append(meal)
    out: list[_Variation] = []
    for group in groups.values():
        newest = group[0]
        for b in group[1:]:
            if locale_compare(str(b["logged_at"]), str(newest["logged_at"])) > 0:
                newest = b
        typical = {
            "calories": _median_of(group, "calories", math_round),
            "protein_g": _median_of(group, "protein_g", r1),
            "carbs_g": _median_of(group, "carbs_g", r1),
            "fat_g": _median_of(group, "fat_g", r1),
            "fiber_g": _median_of(group, "fiber_g", r1),
            "sugar_g": _median_of(group, "sugar_g", r1),
            "caffeine_mg": _median_of(group, "caffeine_mg", math_round),
        }
        out.append(
            _Variation(
                newest["description"], len(group), str(newest["logged_at"]), typical
            )
        )
    # Most logged first, then the most recently logged (stable sorts).
    out.sort(key=lambda v: sort_key(v.last_logged_at), reverse=True)
    out.sort(key=lambda v: v.count, reverse=True)
    return out


def _format_variation(v: _Variation, index: int, tz: str) -> str:
    parts = [
        f"{index + 1}. {v.label} — logged {v.count}×, last on "  # noqa: RUF001
        f"{ins.date_in_tz(v.last_logged_at, tz)}"
    ]
    t = v.typical
    named = [
        ("protein_g", "g protein"),
        ("carbs_g", "g carbs"),
        ("fat_g", "g fat"),
        ("fiber_g", "g fiber"),
        ("sugar_g", "g sugar"),
        ("caffeine_mg", " mg caffeine"),
    ]
    macros = [f"{js(t[k])}{label}" for k, label in named if t[k] is not None]  # type: ignore[arg-type]
    if t["calories"] is not None:
        tail = f" ({', '.join(macros)})" if macros else ""
        parts.append(f"typically ~{js(t['calories'])} kcal{tail}")
    elif macros:
        parts.append(f"typically {', '.join(macros)}, no calorie figure logged")
    else:
        parts.append("(no macros logged)")
    return ", ".join(parts)


def _format_recent(meal: Row, tz: str) -> str:
    kind = f" {meal['meal_type']}" if meal.get("meal_type") else ""
    kcal = f" — {js(meal['calories'])} kcal" if meal.get("calories") is not None else ""
    return (
        f"- {ins.date_in_tz(meal['logged_at'], tz)}{kind}: {meal['description']}"
        f"{kcal} [id: {meal['id']}]"
    )


def format_meal_search_results(
    meals: Sequence[Row], queries: Sequence[str], tz: str
) -> str:
    label = " / ".join(f'"{q}"' for q in queries)
    variations = _variations(meals)
    shown = variations[:10]
    hidden = len(variations) - len(shown)
    more = (
        [f"(…and {hidden} more variation{'' if hidden == 1 else 's'})"]
        if hidden > 0
        else []
    )
    sections = [
        f"Found {len(meals)} past meal{'' if len(meals) == 1 else 's'} matching {label}.",
        "\n".join(
            [
                "Variations (by frequency):",
                *(_format_variation(v, i, tz) for i, v in enumerate(shown)),
                *more,
            ]
        ),
        "\n".join(
            [
                "Most recent matching entries:",
                *(_format_recent(m, tz) for m in meals[:5]),
            ]
        ),
        "When logging from a photo, present these variations to the user as options "
        "before logging. Reuse the figures above for a repeat of the same meal — and "
        "where a variation shows no fiber or sugar, that is missing data rather than "
        "a zero, so estimate those two when you log the repeat instead of leaving them "
        "out again.",
    ]
    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Bulk import (``domain/import.ts``): validated rows, then the one write path

MAX_ROWS_PER_CALL = 50
MAX_CALORIES = 20_000
MAX_MACRO_G = 5_000
MAX_ALCOHOL_G = 500
MAX_CAFFEINE_MG = 5_000
_MAX_DESCRIPTION_CHARS = 2_000
_MAX_NOTES_CHARS = 4_000
_MAX_PAST_MS = 20 * 365.25 * 24 * 3600 * 1000
_KCAL_TOLERANCE_FRACTION = 0.005
_MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")
_BLANK_TOKENS = frozenset({"", "-", "--", "n/a", "na", "null", "none"})
_SOURCE_APP_LABELS = {
    "myfitnesspal": "MyFitnessPal",
    "cronometer": "Cronometer",
    "loseit": "Lose It!",
    "lose-it": "Lose It!",
    "macrofactor": "MacroFactor",
    "nutritionix": "Nutritionix",
    "fatsecret": "FatSecret",
}
KNOWN_SOURCE_APPS = ("myfitnesspal", "cronometer", "loseit", "macrofactor")
_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE | re.ASCII,
)
# TS tests ``/[\uD800-\uDFFF]/`` (no ``u`` flag) on UTF-16 text, so it matches any
# surrogate half: a lone one, and each half of an astral character (an emoji).
_SURROGATE_HALF = re.compile(r"[\ud800-\udfff\U00010000-\U0010ffff]")

type RowStatus = Literal[
    "created",
    "deduplicated",
    "failed",
    "would_create",
    "would_deduplicate",
    "not_attempted",
]


@dataclass(slots=True)
class ImportRow:
    """One row of a file to import; a field left None was not sent."""

    source_line: float
    description: str | None = None
    logged_at: str | None = None
    timezone: str | None = None
    meal_type: str | None = None
    calories: float | None = None
    protein_g: float | None = None
    carbs_g: float | None = None
    fat_g: float | None = None
    fiber_g: float | None = None
    sugar_g: float | None = None
    alcohol_g: float | None = None
    caffeine_mg: float | None = None
    notes: str | None = None
    client_row_id: str | None = None
    source_id: str | None = None


@dataclass(slots=True)
class BulkImport:
    meals: list[ImportRow]
    expected_row_count: float
    expected_total_kcal: float | None = None
    dry_run: bool = False
    on_error: Literal["continue", "abort"] = "continue"
    rows_skipped: float = 0
    unmapped_columns: list[str] = field(default_factory=list[str])
    source_app: str | None = None


def _row_error(
    code: str, field_name: str | None, message: str, fix: str | None
) -> dict[str, Any]:
    return {
        "code": code,
        "field": field_name,
        "message": message,
        "suggested_fix": fix,
        "retryable": True,
    }


def normalize_source_id(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = js_trim(raw).lower()
    return text if _UUID.fullmatch(text) else None


def _bad_timestamp(raw: str | None, reason: str, fix: str) -> dict[str, Any]:
    shown = "is missing" if raw is None else f"is invalid ({json_stringify(raw)})"
    return _row_error(
        "invalid_logged_at", "logged_at", f"logged_at {shown}: {reason}", fix
    )


@dataclass(frozen=True, slots=True)
class _Timestamp:
    iso: str
    from_bare_date: bool
    used_profile_timezone: bool


def resolve_logged_at(
    raw: str | None, tz: str, now_ms: float
) -> _Timestamp | dict[str, Any]:
    """``resolveLoggedAt``: an import row's ``logged_at`` placed in ``tz``, within
    20 years back and the last day a meal may be logged on (a year ahead, the same
    rule as a manual write); else the row's error."""
    parsed = profile.parse_logged_at(raw, tz)
    if isinstance(parsed, str):
        if parsed == "missing":
            return _bad_timestamp(
                raw,
                "a bulk import must date every row, or every undated row would land "
                "on today",
                profile.LOGGED_AT_FIX,
            )
        assert raw is not None  # noqa: S101
        reason = profile.logged_at_failure_reason(parsed, tz)
        return _bad_timestamp(js_trim(raw), reason, profile.LOGGED_AT_FIX)
    assert raw is not None  # noqa: S101
    t = parsed.instant
    if t < now_ms - _MAX_PAST_MS:
        return _bad_timestamp(
            js_trim(raw),
            "more than 20 years in the past",
            "Check for a two-digit or mis-parsed year.",
        )
    if profile.beyond_future_meal_limit(parsed, tz, now_ms):
        return _bad_timestamp(
            js_trim(raw),
            "more than 365 days in the future",
            "Check for a day/month swap or a mis-parsed year.",
        )
    return _Timestamp(
        profile.js_iso(t), parsed.from_bare_date, parsed.used_profile_timezone
    )


def normalize_meal_type(raw: str | None) -> str | None:
    if raw is None:
        return None
    v = js_trim(raw).lower()
    if v in _BLANK_TOKENS:
        return None
    if v in _MEAL_TYPES:
        return v
    if v == "snacks":
        return "snack"
    if v == "breakfasts":
        return "breakfast"
    return "snack"


def infer_meal_type(iso: str, tz: str) -> str:
    """By the local time of day: before 10:30 breakfast, 15:00 lunch, 21:30 dinner."""
    _, _, _, hour, minute, _ = ins.tz_names.wall_fields(ins.instant_ms(iso), tz)
    h = hour + minute / 60
    if h < 10.5:
        return "breakfast"
    if h < 15:
        return "lunch"
    if h < 21.5:
        return "dinner"
    return "snack"


def synthesize_description(
    meal_type: str, inferred: bool, source_app: str | None
) -> str | None:
    if inferred:
        return None
    slot = meal_type[:1].upper() + meal_type[1:]
    label = _SOURCE_APP_LABELS.get(js_trim(source_app or "").lower())
    return (
        f"{slot} (imported from {label})"
        if label
        else f"{slot} (imported, no food detail in source)"
    )


def _check_macro(
    name: str, value: float | None, most: float, unit: str
) -> dict[str, Any] | None:
    if value is None:
        return None
    if not math.isfinite(value):
        return _row_error(
            "value_not_finite",
            name,
            f"{name} is not a finite number; got {js(value)}",
            "Omit the field when the source cell is empty.",
        )
    if value < 0 or value > most:
        too_big = value > most
        return _row_error(
            "value_out_of_range" if too_big else "negative_value",
            name,
            f"{name} must be at most {js(most)} {unit}; got {js(value)}"
            if too_big
            else f"{name} must be at least 0; got {js(value)}",
            "Check for a unit mix-up or a stray digit in the source column."
            if too_big
            else "Omit the field rather than sending a negative value.",
        )
    return None


def _unstorable(text: str) -> bool:
    return "\0" in text or _SURROGATE_HALF.search(text) is not None


_CODEPOINT = re.compile(r"\\u\{([0-9a-fA-F]+)\}")
_UNIT = re.compile(r"\\u([0-9a-fA-F]{4})")
_HEX_BYTE = re.compile(r"\\x([0-9a-fA-F]{2})")


def _decode_keeping_surrogates(text: str) -> str:
    """``decodeEscapeSequences`` with a lone surrogate it leaves kept as one (the
    write path's ``weight.decode_escape_sequences`` replaces it), so a row that
    would store one is refused here, as TS refuses it."""
    if "\\" not in text:
        return text
    text = _CODEPOINT.sub(
        lambda m: (
            m.group(0) if int(m.group(1), 16) > 0x10FFFF else chr(int(m.group(1), 16))
        ),
        text,
    )
    text = _UNIT.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = _HEX_BYTE.sub(lambda m: chr(int(m.group(1), 16)), text)
    # Surrogate pairs the escapes spelled out become the one character they are.
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass")


@dataclass(slots=True)
class _Valid:
    index: int
    source_line: float
    client_row_id: str | None
    write: MealWrite
    source_id: str | None
    meal_type_inferred: bool
    description_synthesized: bool
    from_bare_date: bool
    used_profile_tz: bool
    used_row_timezone: bool


@dataclass(slots=True)
class _Invalid:
    index: int
    source_line: float
    client_row_id: str | None
    error: dict[str, Any]


def _is_integer(value: float) -> bool:
    return math.isfinite(value) and value == math.floor(value)


def validate_row(
    row: ImportRow, index: int, tz: str, now_ms: float, source_app: str | None
) -> _Valid | _Invalid:
    """``validateRow``: the row as a meal to write, or the first thing wrong with
    it."""

    def fail(error: dict[str, Any]) -> _Invalid:
        return _Invalid(index, row.source_line, row.client_row_id, error)

    if not _is_integer(row.source_line) or row.source_line < 1:
        return fail(
            _row_error(
                "invalid_source_line",
                "source_line",
                f"source_line must be an integer >= 1; got {js(row.source_line)}",
                "Send the 1-based line number of this row in the original file.",
            )
        )
    row_tz = js_trim(row.timezone) if row.timezone is not None else None
    effective_tz, used_row_timezone = tz, False
    if row_tz:
        if not ins.tz_names.validate_tz(row_tz):
            return fail(
                _row_error(
                    "invalid_timezone",
                    "timezone",
                    f"timezone {json_stringify(row_tz)} is not a recognized IANA "
                    "identifier",
                    'Use a value like "Europe/Kyiv", or remove the column so this row '
                    "falls back to the account's timezone.",
                )
            )
        effective_tz, used_row_timezone = row_tz, True
    ts = resolve_logged_at(row.logged_at, effective_tz, now_ms)
    if isinstance(ts, dict):
        return fail(ts)
    meal_type = normalize_meal_type(row.meal_type)
    inferred = meal_type is None
    if meal_type is None:
        meal_type = infer_meal_type(ts.iso, effective_tz)
    synthesized = False
    description = js_trim(row.description) if row.description is not None else None
    if not description:
        synthetic = synthesize_description(meal_type, inferred, source_app)
        if synthetic is None:
            return fail(
                _row_error(
                    "missing_description",
                    "description",
                    "description is required and could not be synthesized: this row "
                    "has neither a food name nor a meal type from the source file",
                    "Map a food-name column, or supply meal_type so the row can be "
                    "labelled by meal.",
                )
            )
        description, synthesized = synthetic, True
    decoded = _decode_keeping_surrogates(description)
    notes = None if row.notes is None else _decode_keeping_surrogates(row.notes)
    if js_length(decoded) > _MAX_DESCRIPTION_CHARS:
        return fail(
            _row_error(
                "text_too_long",
                "description",
                f"description must be at most {_MAX_DESCRIPTION_CHARS} characters; got "
                f"{js_length(decoded)}",
                "Move detail into notes.",
            )
        )
    if notes is not None and js_length(notes) > _MAX_NOTES_CHARS:
        return fail(
            _row_error(
                "text_too_long",
                "notes",
                f"notes must be at most {_MAX_NOTES_CHARS} characters; got "
                f"{js_length(notes)}",
                "Trim the source text.",
            )
        )
    if _unstorable(decoded) or (notes is not None and _unstorable(notes)):
        return fail(
            _row_error(
                "unstorable_text",
                "description" if _unstorable(decoded) else "notes",
                "text contains a null byte or an unpaired surrogate, which cannot be "
                "stored",
                "Strip control characters from the source before importing.",
            )
        )
    for name, most, unit in (
        ("calories", MAX_CALORIES, "kcal"),
        ("protein_g", MAX_MACRO_G, "g"),
        ("carbs_g", MAX_MACRO_G, "g"),
        ("fat_g", MAX_MACRO_G, "g"),
        ("fiber_g", MAX_MACRO_G, "g"),
        ("sugar_g", MAX_MACRO_G, "g"),
        ("alcohol_g", MAX_ALCOHOL_G, "g"),
        ("caffeine_mg", MAX_CAFFEINE_MG, "mg"),
    ):
        if (error := _check_macro(name, getattr(row, name), most, unit)) is not None:
            return fail(error)
    write = MealWrite(
        description=description,
        meal_type=meal_type,
        logged_at=ts.iso,
        calories=_stored_integer(row.calories),
        **{k: getattr(row, k) for k in NUTRIENTS[1:]},
        notes=row.notes,
    )
    return _Valid(
        index,
        row.source_line,
        row.client_row_id,
        write,
        normalize_source_id(row.source_id),
        inferred,
        synthesized,
        ts.from_bare_date,
        ts.used_profile_timezone,
        used_row_timezone and ts.used_profile_timezone,
    )


def _sha256_hex(parts: Sequence[str | float | None]) -> str:
    """``sha256Hex``: the parts NUL-joined (a missing one empty), as Bun hashes a
    JS string."""
    return water.derive_idempotency_key(list(parts)).removeprefix("auto:")


def row_content_digest(user_id: str, write: MealWrite) -> str:
    return _sha256_hex(
        [
            user_id,
            write.description,
            write.meal_type,
            _part(write.calories),
            _part(write.protein_g),
            _part(write.carbs_g),
            _part(write.fat_g),
            write.notes,
            write.logged_at,
        ]
    )


def assign_idempotency_keys(user_id: str, rows: Sequence[_Valid]) -> int:
    """``import:<basis>:<ordinal>`` on each row (the basis its source id, else its
    content); the count of rows that repeat an earlier one."""
    seen: dict[str, int] = {}
    duplicates = 0
    for row in rows:
        basis = (
            f"src:{row.source_id}"
            if row.source_id is not None
            else row_content_digest(user_id, row.write)
        )
        ordinal = seen.get(basis, 0)
        seen[basis] = ordinal + 1
        if ordinal > 0:
            duplicates += 1
        row.write.idempotency_key = f"import:{basis}:{ordinal}"
    return duplicates


def check_batch(args: BulkImport) -> tuple[list[dict[str, Any]], list[str]]:
    """``checkBatch``: the whole call's integrity (row count, line order, calorie
    control total): its errors and warnings."""
    rows = args.meals
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []
    if len(rows) != args.expected_row_count:
        errors.append(
            _row_error(
                "row_count_mismatch",
                "expected_row_count",
                f"expected_row_count is {js(args.expected_row_count)} but {len(rows)} "
                "rows were sent",
                "expected_row_count must count the rows in THIS call, not the whole "
                "file.",
            )
        )
    previous: float = 0
    gaps: float = 0
    for i, row in enumerate(rows):
        line = row.source_line
        if not _is_integer(line) or line < 1:
            continue
        if i > 0:
            if line == previous:
                errors.append(
                    _row_error(
                        "duplicate_source_line",
                        "source_line",
                        f"source_line {js(line)} appears more than once",
                        "Every row must carry its own line number from the source "
                        "file.",
                    )
                )
            elif line < previous:
                errors.append(
                    _row_error(
                        "source_line_out_of_order",
                        "source_line",
                        f"source_line {js(line)} follows {js(previous)}; rows must be "
                        "in file order",
                        "Send rows in the order they appear.",
                    )
                )
            elif line > previous + 1:
                gaps += line - previous - 1
        previous = line
    skipped = args.rows_skipped
    if gaps > skipped:
        warnings.append(
            f"{js(gaps)} source line(s) are missing between the rows sent, but "
            f"rows_skipped is {js(skipped)}. Some rows may have been dropped."
        )
    without = sum(1 for r in rows if r.calories is None)
    if args.expected_total_kcal is None:
        warnings.append(
            "No expected_total_kcal was supplied, so the calorie control total was "
            "not verified."
        )
    elif without > 0:
        warnings.append(
            f"Calorie control total not verified: {without} row(s) have no calories."
        )
    else:
        total: float = 0
        for r in rows:
            total += r.calories or 0
        tolerance = max(1, _KCAL_TOLERANCE_FRACTION * args.expected_total_kcal)
        if abs(total - args.expected_total_kcal) > tolerance:
            errors.append(
                _row_error(
                    "kcal_total_mismatch",
                    "expected_total_kcal",
                    f"expected_total_kcal is {js(args.expected_total_kcal)} but the "
                    f"rows sum to {js(total)}",
                    "Recompute the total from the source file rows in this call.",
                )
            )
    if args.unmapped_columns:
        warnings.append(
            "Unmapped source columns were reported and not imported: "
            f"{', '.join(args.unmapped_columns)}."
        )
    return errors, warnings


@dataclass(slots=True)
class ImportResult:
    status: Literal["success", "partial_success", "failed"]
    dry_run: bool
    summary: dict[str, float]
    warnings: list[str]
    results: list[dict[str, Any]]


def _empty_summary(total: int, skipped: float) -> dict[str, float]:
    return {
        "total": total,
        "created": 0,
        "deduplicated": 0,
        "would_create": 0,
        "failed": 0,
        "not_attempted": 0,
        "duplicate_rows_in_file": 0,
        "rows_without_calories": 0,
        "skipped_by_caller": skipped,
    }


def _result_row(
    v: _Valid | _Invalid, status: RowStatus, meal_id: str | None
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "index": v.index,
        "source_line": v.source_line,
        "client_row_id": v.client_row_id,
        "status": status,
        "meal_id": meal_id,
    }
    if isinstance(v, _Valid):
        return {
            **base,
            "description": v.write.description,
            "logged_at": v.write.logged_at,
            "meal_type": v.write.meal_type,
            "meal_type_inferred": v.meal_type_inferred,
            "description_synthesized": v.description_synthesized,
            "logged_at_from_bare_date": v.from_bare_date,
            "error": None,
        }
    return {
        **base,
        "description": None,
        "logged_at": None,
        "meal_type": None,
        "meal_type_inferred": False,
        "description_synthesized": False,
        "logged_at_from_bare_date": False,
        "error": v.error,
    }


type Insert = Callable[[MealWrite], Awaitable[Inserted]]


async def run_import(
    actor: Actor,
    user_id: str,
    args: BulkImport,
    tz: str,
    tz_configured: bool,
    now_ms: float,
    insert: Insert,
) -> ImportResult:
    """``runImport``: validate every row, then write the valid ones through
    ``insert`` (``insert_meal``), each keyed so a re-import is a no-op."""
    rows = args.meals
    dry_run = args.dry_run
    summary = _empty_summary(len(rows), args.rows_skipped)
    summary["rows_without_calories"] = sum(1 for r in rows if r.calories is None)
    if not rows or len(rows) > MAX_ROWS_PER_CALL:
        return ImportResult(
            "failed",
            dry_run,
            summary,
            [
                f"A single call must carry 1 to {MAX_ROWS_PER_CALL} rows; got "
                f"{len(rows)}. Split the file into chunks, keeping all rows for one "
                "calendar date together."
            ],
            [],
        )
    batch_errors, batch_warnings = check_batch(args)
    if batch_errors:
        return ImportResult(
            "failed",
            dry_run,
            summary,
            [*batch_warnings, *(e["message"] for e in batch_errors)],
            [],
        )
    validations = [
        validate_row(row, i, tz, now_ms, args.source_app) for i, row in enumerate(rows)
    ]
    ok_rows = [v for v in validations if isinstance(v, _Valid)]
    summary["failed"] = len(validations) - len(ok_rows)
    warnings = list(batch_warnings)
    if inferred := sum(1 for v in ok_rows if v.meal_type_inferred):
        warnings.append(
            f"{inferred} row(s) had no meal type in the source; it was inferred from "
            "the time of day."
        )
    if synthesized := sum(1 for v in ok_rows if v.description_synthesized):
        warnings.append(
            f"{synthesized} row(s) had no food name in the source; a placeholder "
            "description was used."
        )
    if bare := sum(1 for v in ok_rows if v.from_bare_date):
        warnings.append(
            f"{bare} row(s) had a date but no time; they were logged at local noon."
        )
    tz_dependent = sum(
        1 for v in ok_rows if v.used_profile_tz and not v.used_row_timezone
    )
    if not tz_configured and tz_dependent > 0:
        warnings.append(
            f"Your timezone is not set, so {tz_dependent} row(s) without an explicit "
            "UTC offset were placed using UTC. If you set a different timezone later, "
            "those meals will move — by the offset for times of day, and to an "
            "adjacent day for anything logged near midnight. Set your timezone first "
            "and re-import for accurate results."
        )
    if args.on_error == "abort" and summary["failed"] > 0:
        summary["not_attempted"] = len(ok_rows)
        return ImportResult(
            "failed",
            dry_run,
            summary,
            warnings,
            [
                _result_row(
                    v, "not_attempted" if isinstance(v, _Valid) else "failed", None
                )
                for v in validations
            ],
        )
    duplicates = assign_idempotency_keys(user_id, ok_rows)
    summary["duplicate_rows_in_file"] = duplicates
    if duplicates > 0:
        warnings.append(
            f"{duplicates} row(s) are exact duplicates of another row in this batch; "
            "each was imported as a separate meal."
        )
    keys = [v.write.idempotency_key or "" for v in ok_rows]
    source_ids = list(dict.fromkeys(v.source_id for v in ok_rows if v.source_id))
    async with run(actor) as tx:
        existing = await repository.existing_keys(tx, user_id, keys)
    uuids = [i for i in source_ids if _UUID.fullmatch(i)]
    async with run(actor) as tx:
        existing_ids = await repository.existing_ids(tx, user_id, uuids)

    def stored_id(v: _Valid) -> str | None:
        return (
            v.source_id
            if v.source_id is not None and v.source_id in existing_ids
            else None
        )

    matched = 0
    by_index: dict[int, dict[str, Any]] = {
        v.index: _result_row(v, "failed", None)
        for v in validations
        if isinstance(v, _Invalid)
    }
    if dry_run:
        for v in ok_rows:
            stored = stored_id(v)
            if stored is not None:
                matched += 1
            if stored is not None or v.write.idempotency_key in existing:
                summary["deduplicated"] += 1
                by_index[v.index] = _result_row(v, "would_deduplicate", stored)
            else:
                summary["would_create"] += 1
                by_index[v.index] = _result_row(v, "would_create", None)
    else:
        aborted = False
        for v in ok_rows:
            if aborted:
                summary["not_attempted"] += 1
                by_index[v.index] = _result_row(v, "not_attempted", None)
                continue
            stored = stored_id(v)
            if stored is not None:
                matched += 1
                summary["deduplicated"] += 1
                by_index[v.index] = _result_row(v, "deduplicated", stored)
                continue
            try:
                inserted = await insert(v.write)
            except Exception as error:
                summary["failed"] += 1
                by_index[v.index] = {
                    **_result_row(v, "failed", None),
                    "error": {
                        "code": "insert_failed",
                        "field": None,
                        "message": f"Database write failed: {_error_text(error)}",
                        "suggested_fix": "Re-call with this row; rows already "
                        "imported will be skipped.",
                        "retryable": True,
                    },
                }
                if args.on_error == "abort":
                    aborted = True
                continue
            summary["deduplicated" if inserted.deduplicated else "created"] += 1
            by_index[v.index] = _result_row(
                v,
                "deduplicated" if inserted.deduplicated else "created",
                str(inserted.meal["id"]),
            )
    if matched > 0:
        warnings.append(
            f"{matched} row(s) are meals you already have — they were matched by the "
            "id in the file and left untouched, not written again."
        )
    landed = summary["created"] + summary["deduplicated"] + summary["would_create"]
    status: Literal["success", "partial_success", "failed"] = (
        "failed"
        if landed == 0
        else "partial_success"
        if summary["failed"] > 0
        else "success"
    )
    return ImportResult(
        status,
        dry_run,
        summary,
        warnings,
        [
            by_index.get(i) or _result_row(validations[i], "failed", None)
            for i in range(len(rows))
        ],
    )


def _error_text(error: Exception) -> str:
    if isinstance(error, ApiError):
        return error.detail or ""
    return str(error)


def serialize_import_result(result: ImportResult) -> dict[str, Any]:
    return {
        "status": result.status,
        "dry_run": result.dry_run,
        "summary": dict(result.summary),
        "warnings": list(result.warnings),
        "results": [dict(r) for r in result.results],
    }


def build_summary_text(result: ImportResult) -> str:
    """``buildSummaryText``: the import's outcome in a few lines."""
    s = result.summary
    prefix = "Dry run: " if result.dry_run else ""
    if not result.results:
        return "\n".join(
            [
                f"{prefix}Nothing was imported: the batch failed its integrity check.",
                *(f"Note: {w}" for w in result.warnings),
            ]
        )
    lines: list[str] = []
    if result.dry_run:
        lines.append(
            f"{prefix}{js(s['would_create'])} of {js(s['total'])} row(s) would be "
            "imported"
            + (
                f", {js(s['deduplicated'])} already logged"
                if s["deduplicated"] > 0
                else ""
            )
            + (f", {js(s['failed'])} would fail" if s["failed"] > 0 else "")
            + ". Nothing was written."
        )
    else:
        lines.append(
            f"Imported {js(s['created'])} of {js(s['total'])} row(s)"
            + (
                f", {js(s['deduplicated'])} already logged (skipped)"
                if s["deduplicated"] > 0
                else ""
            )
            + (f", {js(s['failed'])} failed" if s["failed"] > 0 else "")
            + (
                f", {js(s['not_attempted'])} not attempted"
                if s["not_attempted"] > 0
                else ""
            )
            + "."
        )
    failures = [r for r in result.results if r["error"] is not None]
    if failures:
        for f in failures[:5]:
            fix = f["error"].get("suggested_fix")
            lines.append(
                f"  line {js(f['source_line'])}: {f['error']['message']}"
                + (f" {fix}" if fix else "")
            )
        if len(failures) > 5:
            lines.append(f"  ...and {len(failures) - 5} more.")
        lines.append(
            "Re-call with only the corrected rows; rows already imported will be "
            "skipped automatically."
        )
    lines.extend(f"Note: {w}" for w in result.warnings)
    return "\n".join(lines)


def import_meal_id_lines(result: ImportResult) -> str:
    rows = [r for r in result.results if r["meal_id"]]
    if not rows:
        return ""
    return "\n" + "\n".join(
        f"Line {js(r['source_line'])}: {r['status']}{foods.id_tag(r['meal_id'])}"
        for r in rows
    )


@dataclass(frozen=True, slots=True)
class OverLimit:
    """The import would take the person past ``MAX_MEALS_PER_USER``."""

    result: ImportResult


async def import_meals(
    actor: Actor, user_id: str, args: BulkImport
) -> ImportResult | OverLimit:
    """``bulk_import_meals`` and the import widget's commit: the growth bound, then
    ``run_import`` writing through ``insert_meal``."""
    found = await profile.get_profile(actor, user_id)
    tz = profile.timezone_of(found)
    existing = await count_meals(actor, user_id)
    if existing + len(args.meals) > MAX_MEALS_PER_USER:
        summary = _empty_summary(len(args.meals), args.rows_skipped)
        return OverLimit(
            ImportResult(
                "failed",
                args.dry_run,
                summary,
                [
                    f"This import would exceed the maximum of {MAX_MEALS_PER_USER} "
                    f"stored meals (you have {existing}). Delete some history first."
                ],
                [],
            )
        )

    async def insert(write: MealWrite) -> Inserted:
        return await insert_meal(actor, user_id, write)

    return await run_import(
        actor, user_id, args, tz or "UTC", tz is not None, clock.now_ms(), insert
    )


def start_import_payload(
    tz: str, tz_configured: bool, widgets: bool, alcohol: Alcohol, user_id: str
) -> dict[str, Any]:
    return {
        "tz": tz,
        "tz_configured": tz_configured,
        "today": profile.today_in_tz(tz),
        "max_rows_per_call": MAX_ROWS_PER_CALL,
        "import_tool_name": "bulk_import_meals",
        "known_source_apps": list(KNOWN_SOURCE_APPS),
        "widgets_enabled": widgets,
        "drink_unit": alcohol,
        "user_id": user_id,
    }


# ---------------------------------------------------------------------------
# The read tools' answers (``mcp/tools/nutrition-insights.ts``, ``goals.ts``)


async def _water_between(
    actor: Actor, user_id: str, start: str, end: str, tz: str
) -> list[Row]:
    return await water.entries_between(actor, user_id, start, end, tz)


def _meals_word(n: int) -> str:
    return f"{n} meal{'' if n == 1 else 's'}"


def _by_date(meals: Iterable[Row], tz: str) -> dict[str, list[Row]]:
    out: dict[str, list[Row]] = {}
    for meal in meals:
        out.setdefault(ins.date_in_tz(meal["logged_at"], tz), []).append(meal)
    return out


async def meals_text(
    actor: Actor,
    user_id: str,
    date: str | None,
    start: str | None,
    end: str | None,
    alcohol: Alcohol,
) -> str:
    """``get_meals``: a day's meals, or a range's by day."""
    tz = await profile.user_timezone(actor, user_id)
    first, last, single = profile.resolve_date_window(
        date, start, end, profile.today_in_tz(tz)
    )
    meals = await meals_between(actor, user_id, first, last, tz)
    if not meals:
        if single:
            return (
                "No meals logged today."
                if first == profile.today_in_tz(tz)
                else f"No meals logged on {first}."
            )
        return f"No meals found between {first} and {last}."
    if single:
        return "\n\n---\n\n".join(format_meal(m, alcohol) for m in meals)
    sections = [
        f"## {day} ({_meals_word(len(day_meals))})\n\n"
        + "\n\n---\n\n".join(format_meal(m, alcohol) for m in day_meals)
        for day, day_meals in sorted(_by_date(meals, tz).items())
    ]
    return "\n\n===\n\n".join(sections)


async def search_text(
    actor: Actor, user_id: str, queries: Sequence[str], days: int, limit: int
) -> str:
    tz = await profile.user_timezone(actor, user_id)
    since = profile.js_iso(clock.now_ms() - days * 24 * 60 * 60 * 1000)
    meals = await search_meals(actor, user_id, queries, limit, since, tz)
    if not meals:
        label = " / ".join(f'"{q}"' for q in queries)
        return (
            f"No past meals matching {label} in the last {days} days. If logging from "
            "a photo, proceed with your own portion assumptions — but with no past "
            "variations to draw on, you have MORE to ask about, not less. Interview "
            "the user one question per message about the amount eaten and about "
            "ingredients the photo cannot show (oil, butter, sugar, sauce, what a "
            "drink was made with) before calling log_meal."
        )
    return format_meal_search_results(meals, queries, tz)


@dataclass(frozen=True, slots=True)
class Progress:
    section: str
    structured: dict[str, Any]


async def meal_progress(
    actor: Actor,
    user_id: str,
    meal: Row | None,
    action: Literal["logged", "updated"],
    display: Display,
    *,
    logged_at_iso: str | None = None,
    status: Literal["ok", "similar_foods"] = "ok",
    similar: list[dict[str, Any]] | None = None,
) -> Progress:
    """``buildMealProgress``: the day's running totals against its goals, for the
    text and the meal-logged card."""
    tz = profile.timezone_of(await profile.get_profile(actor, user_id)) or "UTC"
    anchor = meal["logged_at"] if meal is not None else logged_at_iso
    assert anchor is not None  # noqa: S101
    date = ins.date_in_tz(anchor, tz)
    meals = await meals_between(actor, user_id, date, date, tz)
    water_entries = await _water_between(actor, user_id, date, date, tz)
    day_goals = await goals.goals_for_date(actor, user_id, date)
    totals = sum_meals(meals)
    totals["water_ml"] = sum_water(water_entries)
    present = nutrient_presence(meals)
    alcohol = display.alcohol
    section = (
        f"\n\nDaily progress ({date}):\n{format_progress(totals, day_goals, alcohol, present)}"
        if day_goals
        else "\n\nNo nutrition goals set — use the set_nutrition_goals tool to track "
        "progress against daily targets."
    )
    logged = (
        {
            "description": meal["description"],
            "meal_type": meal.get("meal_type"),
            **{k: meal.get(k) for k in NUTRIENTS},
            "alcohol_g": meal.get("alcohol_g") if alcohol else None,
        }
        if meal is not None
        else None
    )
    structured = {
        "action": action,
        "status": status,
        "similar_foods": similar or [],
        "date": date,
        "drink_unit": alcohol,
        "hidden_nutrients": list(display.hidden_nutrients),
        "logged_meal": logged,
        "has_goals": day_goals is not None,
        "goals": goals.goals_payload_of(day_goals, alcohol),
        "totals": totals_payload_of(totals, alcohol, present["caffeine_mg"]),
        "meals": meal_breakdown(meals, None, alcohol),
    }
    return Progress(section, structured)


def _empty_range_summary(
    start: str,
    end: str,
    days_in_range: float,
    display: Display,
    goals_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    """The summary card's data for a range with nothing in it."""
    alcohol = display.alcohol
    return {
        "start_date": start,
        "end_date": end,
        "logged_days": 0,
        "days_in_range": days_in_range,
        "drink_unit": alcohol,
        "hidden_nutrients": list(display.hidden_nutrients),
        "goals": goals_payload,
        "averages": totals_payload_of(empty_totals(), alcohol, False),
        "recorded_days": {
            "fiber_g": 0,
            "sugar_g": 0,
            "alcohol_g": 0 if alcohol else None,
            "caffeine_mg": 0,
        },
        "days": [],
        "meals": [],
    }


async def summary_result(
    actor: Actor, user_id: str, start: str, end: str, display: Display
) -> ToolResult:
    """``get_nutrition_summary``: per-day progress over the range, its averages, and
    the summary card's data."""
    alcohol = display.alcohol
    tz = await profile.user_timezone(actor, user_id)
    today = profile.today_in_tz(tz)
    if ins.is_calendar_date(start) and start > today:
        span = start if start == end else f"{start} to {end}"
        return _text(
            f"Nothing to summarise: {span} is after today ({today}), so those days "
            f"haven't happened yet. A summary covers days up to today, {today}.",
            _empty_range_summary(start, end, 0, display, None),
        )
    end = clamp_to_today(end, today)
    diff = _date_diff(start, end)
    days_in_range: float = max(1, diff + 1) if not math.isnan(diff) else math.nan
    meals = await meals_between(actor, user_id, start, end, tz)
    water_entries = await _water_between(actor, user_id, start, end, tz)
    _, for_date = await goals.goals_for_range(actor, user_id, start, end)
    goals_payload = goals.goals_payload_of(for_date(end), alcohol)
    if not meals and not water_entries:
        return _text(
            f"No meals or water logged between {start} and {end}.",
            _empty_range_summary(start, end, days_in_range, display, goals_payload),
        )
    by_date = _by_date(meals, tz)
    water_by_date: dict[str, int] = {}
    for entry in water_entries:
        day = ins.date_in_tz(entry["logged_at"], tz)
        water_by_date[day] = water_by_date.get(day, 0) + int(entry["amount_ml"])
        by_date.setdefault(day, [])
    sections: list[str] = []
    days: list[dict[str, Any]] = []
    per_day: list[tuple[Sequence[Row], Mapping[str, float]]] = []
    for day, day_meals in sorted(by_date.items()):
        totals = sum_meals(day_meals)
        totals["water_ml"] = water_by_date.get(day, 0)
        present = nutrient_presence(day_meals)
        sections.append(
            f"## {day} ({_meals_word(len(day_meals))})\n"
            f"{format_progress(totals, for_date(day), alcohol, present)}"
        )
        days.append(
            {
                "date": day,
                "meal_count": len(day_meals),
                **totals_payload_of(totals, alcohol, present["caffeine_mg"]),
            }
        )
        per_day.append((day_meals, totals))
    raw_averages, recorded = range_averages(per_day)
    averages = totals_payload_of(raw_averages, alcohol, recorded["caffeine_mg"] > 0)
    partial = [
        f"{label} {recorded[key]}"
        for key, label, shown in (
            ("fiber_g", "fiber", True),
            ("sugar_g", "sugar", True),
            ("alcohol_g", "alcohol", bool(alcohol)),
            ("caffeine_mg", "caffeine", True),
        )
        if shown and 0 < recorded[key] < len(days)
    ]
    coverage = (
        f"\n\n(Averaged over the days that record each figure, not all {len(days)}: "
        f"{', '.join(partial)}.)"
        if partial
        else ""
    )
    # ``Math.max(0, NaN)`` is NaN, and ``i <= NaN`` never holds: no days to check.
    span = range(0) if math.isnan(diff) else range(int(max(0, diff)) + 1)
    no_goals = all(for_date(shift_local_date(start, i)) is None for i in span)
    footer = (
        coverage
        + logged_day_average_note(len(days), days_in_range)
        + (
            "\n\n(Tip: set daily targets with set_nutrition_goals to see progress "
            "percentages.)"
            if no_goals
            else ""
        )
    )
    return _text(
        "\n\n".join(sections) + footer,
        {
            "start_date": start,
            "end_date": end,
            "logged_days": len(days),
            "days_in_range": days_in_range,
            "drink_unit": alcohol,
            "hidden_nutrients": list(display.hidden_nutrients),
            "goals": goals_payload,
            "averages": averages,
            "recorded_days": {
                "fiber_g": recorded["fiber_g"],
                "sugar_g": recorded["sugar_g"],
                "alcohol_g": recorded["alcohol_g"] if alcohol else None,
                "caffeine_mg": recorded["caffeine_mg"],
            },
            "days": days,
            "meals": meal_breakdown(meals, tz, alcohol),
        },
    )


def clamp_to_today(end: str, today: str) -> str:
    """A history read ends today at the latest: a pre-logged meal may sit ahead, but
    a trend, a pattern or a summary never averages over days that have not
    happened. A text that is not a calendar date is left for the reader to refuse."""
    return today if ins.is_calendar_date(end) and end > today else end


def shift_local_date(date: str, days: int) -> str:
    """``shiftLocalDate``: ``YYYY-MM-DD`` moved by whole days ("Invalid date string"
    for fewer than three parts, Bun's ``RangeError: Invalid Date`` for a date that
    is not one)."""
    parts = date.split("-")
    if len(parts) < 3:
        raise ApiError(Code.invalid_input, f"Invalid date string: {date}")
    y, m, d = (string_to_number(p) for p in parts[:3])
    ms = js_date.utc(y, m - 1, d) + days * 86_400_000
    if math.isnan(ms):
        raise ApiError(Code.invalid_input, str(js_date.InvalidDateError()))
    return js_date.iso_string(ms)[:10]


def _date_diff(start: str, end: str) -> float:
    """``dateDiffDays``, NaN for a date that is not one (as TS carries it on)."""
    ms = js_date.parse(f"{end}T00:00:00Z") - js_date.parse(f"{start}T00:00:00Z")
    return math_round(ms / 86_400_000)


def _default_range(window: int) -> int:
    return window if window in (7, 14, 30) else 30


async def trends_result(
    actor: Actor, user_id: str, days: int | None, end_date: str | None, display: Display
) -> ToolResult:
    alcohol = display.alcohol
    tz = profile.timezone_of(await profile.get_profile(actor, user_id)) or "UTC"
    today = profile.today_in_tz(tz)
    end = clamp_to_today(end_date, today) if end_date is not None else today
    window = days if days is not None else 30
    series = max(window, 30)
    start = shift_local_date(end, -(series - 1))
    meals = await meals_between(actor, user_id, start, end, tz)
    water_entries = await _water_between(actor, user_id, start, end, tz)
    _, for_date = await goals.goals_for_range(actor, user_id, start, end)
    buckets = ins.build_daily_buckets(meals, water_entries, start, end, tz)
    text = ins.compute_trends(ins.gate_alcohol(buckets[-window:], alcohol), for_date)
    return _text(
        text,
        {
            "end_date": end,
            "default_range": _default_range(window),
            "drink_unit": alcohol,
            "hidden_nutrients": list(display.hidden_nutrients),
            "goals": goals.goals_payload_of(for_date(end), alcohol),
            "days": [trends_day_payload_of(b, alcohol) for b in buckets[-30:]],
        },
    )


async def weekly_summary_text(actor: Actor, user_id: str, alcohol: Alcohol) -> str:
    """The ``nutrition://weekly-summary`` resource: the person's last seven local
    days as ``computeWeeklyDigest`` writes them."""
    tz = await profile.user_timezone(actor, user_id)
    end = profile.today_in_tz(tz)
    start = shift_local_date(end, -6)
    meals = await meals_between(actor, user_id, start, end, tz, items=False)
    water_entries = await _water_between(actor, user_id, start, end, tz)
    _, for_date = await goals.goals_for_range(actor, user_id, start, end)
    buckets = ins.build_daily_buckets(meals, water_entries, start, end, tz)
    return ins.compute_weekly_digest(ins.gate_alcohol(buckets, alcohol), for_date)


async def patterns_text(
    actor: Actor, user_id: str, days: int | None, end_date: str | None
) -> str:
    tz = await profile.user_timezone(actor, user_id)
    today = profile.today_in_tz(tz)
    end = clamp_to_today(end_date, today) if end_date is not None else today
    window = days if days is not None else 30
    start = shift_local_date(end, -(window - 1))
    meals = await meals_between(actor, user_id, start, end, tz)
    water_entries = await _water_between(actor, user_id, start, end, tz)
    return ins.compute_meal_patterns(
        ins.build_daily_buckets(meals, water_entries, start, end, tz), tz
    )


def _daily_weights(entries: Iterable[Row], tz: str) -> dict[str, tuple[float, int]]:
    sums: dict[str, tuple[float, int]] = {}
    for e in entries:
        day = ins.date_in_tz(e["logged_at"], tz)
        total, count = sums.get(day, (0.0, 0))
        sums[day] = (total + e["weight_g"], count + 1)
    return sums


def compute_weight_trend(
    entries: Sequence[Row],
    start: str,
    end: str,
    tz: str,
    target_g: float | None,
    unit: profile.WeightUnit,
) -> str:
    """``computeWeightTrend``: one average per day, its moving averages, range and
    the way to the target."""
    days = sorted(
        (
            (day, total / count)
            for day, (total, count) in _daily_weights(entries, tz).items()
        ),
        key=lambda d: d[0],
    )
    if not days:
        return f"No weight logged between {start} and {end}."

    def fmt(g: float) -> str:
        return weight.format_weight(g, unit)

    def fmt_delta(g: float) -> str:
        sign = "+" if g > 0 else "-" if g < 0 else ""
        return f"{sign}{js(weight.from_grams(abs(g), unit))} {unit}"

    def trailing(n: int) -> float | None:
        cutoff = ins.add_days(end, -(n - 1))
        vals = [avg for day, avg in days if day >= cutoff]
        return ins.mean(vals) if vals else None

    first, last = days[0], days[-1]
    min_day = days[0]
    for d in days[1:]:
        if not min_day[1] <= d[1]:
            min_day = d
    max_day = days[0]
    for d in days[1:]:
        if not max_day[1] >= d[1]:
            max_day = d
    word = "day" if len(days) == 1 else "days"
    sections = [
        f"Weight trend — {start} to {end} ({len(days)} logged {word})",
        f"Latest: {fmt(last[1])} (on {last[0]})\n"
        f"Change over range: {fmt_delta(last[1] - first[1])} (from {fmt(first[1])} on "
        f"{first[0]})",
    ]
    moving = ["Moving averages (smoothed):"]
    for n in (7, 14, 30):
        if (avg := trailing(n)) is not None:
            moving.append(f"  {n}-day: {fmt(avg)}")
    sections.append("\n".join(moving))
    sections.append(
        f"Range:\n  Min: {fmt(min_day[1])} (on {min_day[0]})\n"
        f"  Max: {fmt(max_day[1])} (on {max_day[0]})"
    )
    if target_g is not None and target_g > 0:
        delta = last[1] - target_g
        remaining = weight.from_grams(abs(delta), unit)
        if remaining == 0:
            line = f"At target ({fmt(target_g)})."
        else:
            direction = "to lose" if delta > 0 else "to gain"
            line = (
                f"{js(remaining)} {unit} {direction} to reach target of {fmt(target_g)}"
            )
        sections.append(f"Goal:\n  {line}")
    else:
        sections.append(
            "(Tip: set a target weight with set_nutrition_goals to track progress "
            "toward a goal.)"
        )
    return "\n\n".join(sections)


async def weight_trends_result(
    actor: Actor, user_id: str, days: int | None, end_date: str | None
) -> ToolResult:
    found = await profile.get_profile(actor, user_id)
    tz = profile.timezone_of(found) or "UTC"
    unit: profile.WeightUnit = profile.weight_unit_of(found) or "kg"
    end = end_date if end_date is not None else profile.today_in_tz(tz)
    window = days if days is not None else 30
    series = max(window, 30)
    fetch_start = shift_local_date(end, -(series - 1))
    requested_start = shift_local_date(end, -(window - 1))
    entries = await weight.entries_between(actor, user_id, fetch_start, end, tz)
    standing = await goals.get_goals(actor, user_id)
    target_g = standing.get("target_weight_g") if standing else None
    text_entries = (
        entries
        if window >= 30
        else [
            e for e in entries if ins.date_in_tz(e["logged_at"], tz) >= requested_start
        ]
    )
    cutoff = shift_local_date(end, -29)
    widget_days = sorted(
        (
            {"date": day, "weight": weight.from_grams(total / count, unit)}
            for day, (total, count) in _daily_weights(entries, tz).items()
            if day >= cutoff
        ),
        key=lambda d: d["date"],
    )
    return _text(
        compute_weight_trend(text_entries, requested_start, end, tz, target_g, unit),
        {
            "end_date": end,
            "unit": unit,
            "target": weight.from_grams(target_g, unit)
            if target_g is not None
            else None,
            "default_range": _default_range(window),
            "days": widget_days,
        },
    )


async def goal_progress_result(
    actor: Actor, user_id: str, date: str | None, display: Display
) -> ToolResult:
    """``get_goal_progress``: the day's totals against its goals, with the latest
    weight against the target."""
    alcohol = display.alcohol
    found = await profile.get_profile(actor, user_id)
    tz = profile.timezone_of(found) or "UTC"
    day = date if date is not None else profile.today_in_tz(tz)
    meals = await meals_between(actor, user_id, day, day, tz)
    water_entries = await _water_between(actor, user_id, day, day, tz)
    day_goals = await goals.goals_for_date(actor, user_id, day)
    latest = await goals.latest_weight(actor, user_id)
    unit: profile.WeightUnit = profile.weight_unit_of(found) or "kg"
    totals = sum_meals(meals)
    totals["water_ml"] = sum_water(water_entries)
    present = nutrient_presence(meals)
    entries_word = "y" if len(water_entries) == 1 else "ies"
    header = (
        f"Progress for {day} ({_meals_word(len(meals))}, {len(water_entries)} water "
        f"entr{entries_word})"
    )
    body = format_progress(totals, day_goals, alcohol, present)
    target = day_goals.get("target_weight_g") if day_goals else None
    weight_line = ""
    if latest:
        logged_on = ins.date_in_tz(latest["logged_at"], tz)
        current = weight.format_weight(latest["weight_g"], unit)
        if target is not None:
            delta = latest["weight_g"] - target
            remaining = weight.from_grams(abs(delta), unit)
            goal_str = (
                "at target"
                if remaining == 0
                else f"{js(remaining)} {unit} {'to lose' if delta > 0 else 'to gain'}"
            )
            weight_line = (
                f"\nWeight: {current} / {weight.format_weight(target, unit)} target "
                f"({goal_str}, last logged {logged_on})"
            )
        else:
            weight_line = f"\nWeight: {current} (last logged {logged_on})"
    elif target is not None:
        weight_line = (
            f"\nWeight: no entries yet (target {weight.format_weight(target, unit)}). "
            "Log one with log_weight."
        )
    footer = (
        ""
        if day_goals
        else "\n\n(Tip: set daily targets with set_nutrition_goals to see progress "
        "percentages.)"
    )
    weight_payload = (
        {
            "current": weight.from_grams(latest["weight_g"], unit) if latest else None,
            "target": weight.from_grams(target, unit) if target is not None else None,
            "unit": unit,
            "logged_on": ins.date_in_tz(latest["logged_at"], tz) if latest else None,
        }
        if latest or target is not None
        else None
    )
    return _text(
        f"{header}\n{body}{weight_line}{footer}",
        {
            "date": day,
            "drink_unit": alcohol,
            "hidden_nutrients": list(display.hidden_nutrients),
            "meal_count": len(meals),
            "water_entries": len(water_entries),
            "goals": goals.goals_payload_of(day_goals, alcohol),
            "totals": totals_payload_of(totals, alcohol, present["caffeine_mg"]),
            "weight": weight_payload,
            "meals": meal_breakdown(meals, None, alcohol),
        },
    )


# ---------------------------------------------------------------------------
# delete_meal behind the guard


async def delete_meal_as_agent(
    caller: ToolCaller, user_id: str, meal_id: str, scope: DeleteScope = "one"
) -> ToolResult | str:
    """``delete_meal``: refused when the household's or the person's switch is off;
    undoable for 24 hours (the meal or meals and their items). The guard's order:
    the meals are locked first, then recorded for undo, then deleted, in one
    transaction. ``following`` takes the later days of the meal's batch too."""
    tz = await viewer_timezone(caller.actor, user_id)

    async def write(
        rec: SnapshotRecorder, _household_id: str, _notify: Notify
    ) -> DestructiveWrite[list[Row]]:
        found = await _meals_to_delete(rec.tx, tz, user_id, meal_id, scope)
        ids = [str(m["id"]) for m in found]
        report = await rec.capture_cascade("meals", [{"id": i} for i in ids])
        await repository.delete_ids(rec.tx, user_id, ids)
        if len(found) == 1:
            first = found[0]
            name = f'"{first["description"]}"' if first.get("description") else meal_id
            summary = f"Deleted meal {name}"
        elif found:
            first = found[0]
            summary = (
                f'Deleted {len(found)} meals "{first["description"]}" from '
                f"{profile.date_in_tz(profile.parse_instant(first['logged_at']), tz)}"
            )
        else:
            summary = f"Deleted meal {meal_id}"
        return DestructiveWrite(
            value=found,
            summary=f"{summary}{uncaptured_note(report.uncaptured)}",
            changed=bool(found),
        )

    done = await run_destructive(caller, "delete_meal", write, target=user_id)
    if isinstance(done, Refused):
        return done.result
    ids = [str(m["id"]) for m in done.value]
    if scope == "one":
        text = (
            f"Meal {meal_id} deleted." if ids else f"No meal found with id {meal_id}."
        )
        return with_undo(text, done.undo)
    if not ids:
        return f"No meal found with id {meal_id}."
    tags = "".join(foods.id_tag(i) for i in ids)
    return text_result(
        with_undo(f"Deleted {_meals_word(len(ids))}.{tags}", done.undo),
        {"deleted": len(ids), "meal_ids": ids},
    )  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# The whole-account export
#
# The whole-account export (``domain/export.ts``, ``domain/export-link.ts``,
# ``src/zip.ts``): seven CSVs and a README in a store-only ZIP, kept one per person in
# ``export_archives`` and handed out behind a 60-minute ``e1.`` HMAC link.
#
# ``docs/agents/data-export.md`` holds the invariants: every CSV pairs each timestamp
# with a ``timezone`` column and emits its header with zero rows, ``meals.csv`` is the
# importer's columns exactly (the one file with a way back in), alcohol is not gated on
# the person's alcohol tracking, and the archive is byte-for-byte what TypeScript
# builds from the same rows at the same instant (sizes and offsets are UTF-8 byte
# lengths; the DOS date is read in UTC).
#
# The rows come from each domain's service; this module is pure apart from
# ``export_all_data``.

type ExportRow = Mapping[str, Any]

# Signed link lifetime; the sweep ages archives out on the same horizon.
EXPORT_TTL_SECONDS = 60 * 60

# ---------------------------------------------------------------------------
# The link (``export-link.ts``)

TOKEN_VERSION = "e1"  # noqa: S105 - the link format version, not a secret
EXPORT_KEY_INFO = "foodable export link v1"
# Matched whole (``fullmatch``): JS's ``$`` has no match before a trailing newline.
_USER_ID = re.compile(r"[0-9a-f-]{36}", re.IGNORECASE | re.ASCII)


def derive_export_signing_key(session_secret: str) -> str:
    """A purpose-specific signing key, never the raw session secret."""
    return hmac.new(
        session_secret.encode(), EXPORT_KEY_INFO.encode(), hashlib.sha256
    ).hexdigest()


def _sign(payload: str, session_secret: str) -> str:
    key = derive_export_signing_key(session_secret).encode()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def sign_export_token(user_id: str, expires_at_ms: float, session_secret: str) -> str:
    """A URL path segment valid until ``expires_at_ms``."""
    if not _USER_ID.fullmatch(user_id):
        raise ValueError("invalid user id")
    if not math.isfinite(expires_at_ms):
        raise ValueError("invalid expiry")
    exp = math.floor(expires_at_ms / 1000)
    payload = f"{TOKEN_VERSION}.{user_id}.{exp}"
    return f"{payload}.{_sign(payload, session_secret)}"


def verify_export_token(token: str, now_ms: float, session_secret: str) -> str | None:
    """The user id a valid token names, else None (expired, tampered, malformed)."""
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 4:
        return None
    version, user_id, exp_raw, mac = parts
    if version != TOKEN_VERSION or not user_id or not exp_raw or not mac:
        return None
    if not _USER_ID.fullmatch(user_id):
        return None
    # ``Number(expRaw)`` then ``Number.isInteger``, and the payload signs it back as
    # ``String(exp)``: " 4102444800", "+4102444800" and "4102444800e0" all verify.
    exp = string_to_number(exp_raw)
    if not is_integer(exp) or exp * 1000 <= now_ms:
        return None
    payload = f"{TOKEN_VERSION}.{user_id}.{number_to_string(exp)}"
    expected = _sign(payload, session_secret)
    if not hmac.compare_digest(mac.encode(), expected.encode()):
        return None
    return user_id


# ---------------------------------------------------------------------------
# The ZIP writer (``src/zip.ts``)

_LOCAL_HEADER_SIG = 0x04034B50
_CENTRAL_HEADER_SIG = 0x02014B50
_EOCD_SIG = 0x06054B50
_VERSION_NEEDED = 20
_FLAG_UTF8 = 0x0800


def _crc_table() -> list[int]:
    table: list[int] = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = 0xEDB88320 ^ (c >> 1) if c & 1 else c >> 1
        table.append(c)
    return table


_CRC = _crc_table()


def crc32(data: bytes) -> int:
    c = 0xFFFFFFFF
    for byte in data:
        c = _CRC[(c ^ byte) & 0xFF] ^ (c >> 8)
    return c ^ 0xFFFFFFFF


def _dos_date_time(at_ms: float) -> tuple[int, int]:
    """MS-DOS time and date, read in UTC (two-second units, years from 1980)."""
    year, month, day, hour, minute, second, _ = js_date.fields(at_ms)
    if year < 1980:
        return 0, (1 << 5) | 1
    time = (hour << 11) | (minute << 5) | (second >> 1)
    date = ((year - 1980) << 9) | (month << 5) | day
    return time, date


def _utf8(text: str) -> bytes:
    """``TextEncoder``: a lone surrogate becomes U+FFFD."""
    return text.encode("utf-8", "replace") if _has_surrogate(text) else text.encode()


def _has_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def build_zip(entries: Sequence[tuple[str, str]], modified_at_ms: float) -> bytes:
    """A store-only ZIP of ``(name, text)`` entries, in the order given."""
    time, date = _dos_date_time(modified_at_ms)
    prepared: list[tuple[bytes, bytes, int, int]] = []
    offset = 0
    for name, text in entries:
        raw_name, data = _utf8(name), _utf8(text)
        prepared.append((raw_name, data, crc32(data), offset))
        offset += 30 + len(raw_name) + len(data)
    central_offset = offset
    out = bytearray()
    for raw_name, data, crc, _ in prepared:
        out += struct.pack(
            "<IHHHHHIIIHH",
            _LOCAL_HEADER_SIG,
            _VERSION_NEEDED,
            _FLAG_UTF8,
            0,
            time,
            date,
            crc,
            len(data),
            len(data),
            len(raw_name),
            0,
        )
        out += raw_name
        out += data
    central_size = 0
    for raw_name, data, crc, entry_offset in prepared:
        out += struct.pack(
            "<IHHHHHHIIIHHHHHII",
            _CENTRAL_HEADER_SIG,
            _VERSION_NEEDED,
            _VERSION_NEEDED,
            _FLAG_UTF8,
            0,
            time,
            date,
            crc,
            len(data),
            len(data),
            len(raw_name),
            0,
            0,
            0,
            0,
            0,
            entry_offset,
        )
        out += raw_name
        central_size += 46 + len(raw_name)
    out += struct.pack(
        "<IHHHHIIH",
        _EOCD_SIG,
        0,
        0,
        len(prepared),
        len(prepared),
        central_size,
        central_offset,
        0,
    )
    return bytes(out)


# ---------------------------------------------------------------------------
# The CSVs

_NEEDS_QUOTES = re.compile(r"[\",\r\n]")


def csv_escape(value: object) -> str:
    """``csvEscape``: quoted only when it holds a delimiter, quote or newline; a
    boolean is its word, null is an empty cell."""
    if value is None:
        return ""
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, int | float):
        text = number_to_string(float(value))
    else:
        text = str(value)
    if _NEEDS_QUOTES.search(text):
        return '"' + text.replace('"', '""') + '"'
    return text


def local(at: object, tz: str) -> str:
    """``formatLocalDateTime`` of a stored instant (``new Date(value)``)."""
    if isinstance(at, datetime):
        return profile.format_local_date_time(at, tz)
    ms = js_date.parse(str(at))
    if math.isnan(ms):
        raise js_date.InvalidDateError
    return profile.format_local_date_time(ms, tz)


MEALS_CSV_COLUMNS = (
    "id",
    "logged_at",
    "timezone",
    "meal_type",
    "description",
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
    "notes",
)


def _lines(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    return "\n".join([",".join(header), *(",".join(r) for r in rows)])


def build_meals_csv(meals: Sequence[ExportRow], tz: str) -> str:
    """``buildMealsCsv``: the importer's columns, ``logged_at`` in ``tz``."""
    return _lines(
        MEALS_CSV_COLUMNS,
        [
            [
                csv_escape(m.get("id")),
                csv_escape(local(m["logged_at"], tz)),
                csv_escape(tz),
                *(
                    csv_escape(m.get(c))
                    for c in (
                        "meal_type",
                        "description",
                        "calories",
                        "protein_g",
                        "carbs_g",
                        "fat_g",
                        "fiber_g",
                        "sugar_g",
                        "alcohol_g",
                        "caffeine_mg",
                        "notes",
                    )
                ),
            ]
            for m in meals
        ],
    )


MEAL_ITEM_CSV_COLUMNS = (
    "meal_id",
    "id",
    "logged_at",
    "timezone",
    "food_id",
    "recipe_id",
    "label",
    "amount",
    "unit",
    "grams",
    "portions",
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
    "sort_order",
)


def meal_items_for_csv(
    items: Sequence[ExportRow], meals: Sequence[ExportRow]
) -> list[ExportRow]:
    """Each item with its meal's ``logged_at`` (its own ``created_at`` without one)."""
    logged_at = {m["id"]: m["logged_at"] for m in meals}
    return [
        {**i, "logged_at": logged_at.get(i["meal_id"], i.get("created_at"))}
        for i in items
    ]


def build_meal_items_csv(items: Sequence[ExportRow], tz: str) -> str:
    return _lines(
        MEAL_ITEM_CSV_COLUMNS,
        [
            [
                csv_escape(i.get("meal_id")),
                csv_escape(i.get("id")),
                csv_escape(local(i["logged_at"], tz)),
                csv_escape(tz),
                *(csv_escape(i.get(c)) for c in MEAL_ITEM_CSV_COLUMNS[4:]),
            ]
            for i in items
        ],
    )


WATER_CSV_COLUMNS = ("id", "logged_at", "timezone", "amount_ml", "notes")


def build_water_csv(entries: Sequence[ExportRow], tz: str) -> str:
    return _lines(
        WATER_CSV_COLUMNS,
        [
            [
                csv_escape(e.get("id")),
                csv_escape(local(e["logged_at"], tz)),
                csv_escape(tz),
                csv_escape(e.get("amount_ml")),
                csv_escape(e.get("notes")),
            ]
            for e in entries
        ],
    )


WEIGHT_CSV_COLUMNS = (
    "id",
    "logged_at",
    "timezone",
    "weight_g",
    "weight_display",
    "weight_unit",
    "notes",
)


def build_weight_csv(entries: Sequence[ExportRow], tz: str, unit: WeightUnit) -> str:
    return _lines(
        WEIGHT_CSV_COLUMNS,
        [
            [
                csv_escape(e.get("id")),
                csv_escape(local(e["logged_at"], tz)),
                csv_escape(tz),
                csv_escape(e.get("weight_g")),
                csv_escape(weight.from_grams(float(e["weight_g"]), unit)),
                csv_escape(unit),
                csv_escape(e.get("notes")),
            ]
            for e in entries
        ],
    )


GOALS_CSV_COLUMNS = (
    "daily_calories",
    "daily_protein_g",
    "daily_carbs_g",
    "daily_fat_g",
    "daily_fiber_g",
    "daily_sugar_g",
    "daily_alcohol_g",
    "daily_caffeine_mg",
    "daily_water_ml",
    "target_weight_g",
    "goal_name",
    "goal_note",
    "goals_set_on",
    "updated_at",
    "timezone",
)


def build_goals_csv(record: ExportRow | None, tz: str) -> str:
    """Header only when the person never set goals."""
    rows: list[list[str]] = []
    if record is not None:
        rows.append(
            [
                *(csv_escape(record.get(c)) for c in GOALS_CSV_COLUMNS[:13]),
                csv_escape(local(record["updated_at"], tz)),
                csv_escape(tz),
            ]
        )
    return _lines(GOALS_CSV_COLUMNS, rows)


GOAL_DAYS_CSV_COLUMNS = ("date", *GOAL_DAY_FIELDS, "timezone")


def build_goal_days_csv(rows: Sequence[ExportRow], tz: str) -> str:
    ordered = sorted(
        rows,
        key=cmp_to_key(lambda a, b: locale_compare(str(a["date"]), str(b["date"]))),
    )
    return _lines(
        GOAL_DAYS_CSV_COLUMNS,
        [
            [
                csv_escape(r.get("date")),
                *(csv_escape(r.get(f)) for f in GOAL_DAY_FIELDS),
                csv_escape(tz),
            ]
            for r in ordered
        ],
    )


PROFILE_CSV_COLUMNS = (
    "timezone",
    "preferred_weight_unit",
    "preferred_drink_unit",
    "alcohol_tracking_enabled",
    "widgets_enabled",
    "created_at",
    "updated_at",
)


def build_profile_csv(record: ExportRow | None, tz: str) -> str:
    """Header only with no profile row; ``timezone`` is the zone the timestamps are
    in."""
    rows: list[list[str]] = []
    if record is not None:
        rows.append(
            [
                csv_escape(tz),
                csv_escape(record.get("preferred_weight_unit")),
                csv_escape(record.get("preferred_drink_unit")),
                csv_escape(record.get("alcohol_tracking_enabled")),
                csv_escape(record.get("widgets_enabled")),
                csv_escape(local(record["created_at"], tz)),
                csv_escape(local(record["updated_at"], tz)),
            ]
        )
    return _lines(PROFILE_CSV_COLUMNS, rows)


EXPORT_ARCHIVE_FILES = (
    "meals.csv",
    "meal_items.csv",
    "water.csv",
    "weight.csv",
    "goals.csv",
    "goal_days.csv",
    "profile.csv",
    "README.txt",
)


@dataclass(frozen=True, slots=True)
class Counts:
    meals: int
    water: int
    weight: int
    meal_items: int
    goal_days: int


def build_export_readme(
    *,
    generated_at_ms: float,
    tz: str,
    tz_configured: bool,
    weight_unit: str,
    counts: Counts,
) -> str:
    """``buildExportReadme``: which zone the wall clocks are in, the units, and what
    can be read back in."""

    def rows(n: int) -> str:
        return f"{n} row{'' if n == 1 else 's'}"

    tz_note = (
        f"Every timestamp in this archive is a local wall clock in {tz}, the timezone "
        'set on your account. Each file repeats it in a "timezone" column so no file '
        "has to be read next to this one."
        if tz_configured
        else "No timezone has ever been set on this account, so every timestamp in "
        "this archive is expressed in UTC (that is also what the server assumes when "
        "it buckets your days). Set one with set_timezone and export again if you "
        'want your own wall clock. Each file repeats the zone in a "timezone" column.'
    )
    return "\n".join(
        [
            "Foodable — full data export",
            "================================",
            "",
            f"Generated {profile.format_local_date_time(generated_at_ms, tz)} ({tz}).",
            "",
            tz_note,
            "",
            "Files",
            "-----",
            f"meals.csv     {rows(counts.meals)} — every meal you have logged: time, "
            "description, calories and macros.",
            f"meal_items.csv {rows(counts.meal_items)} — foods and recipe portions "
            "that make up a meal, keyed by meal_id. Empty (header only) when meals were "
            "logged as free text. Not re-imported.",
            f"water.csv     {rows(counts.water)} — every water entry, in millilitres.",
            f"weight.csv    {rows(counts.weight)} — every weigh-in, as stored grams "
            f"and as {weight_unit}.",
            "goals.csv     your current daily targets — one row, or a header alone "
            "if you have never set goals.",
            f"goal_days.csv {rows(counts.goal_days)} — per-day goal overrides, one "
            "row per calendar day; header only when you have none.",
            "profile.csv   your settings: timezone, preferred units, and display toggles "
            "— one row, or a header alone if you have no profile yet.",
            "README.txt    this file.",
            "",
            "Units",
            "-----",
            "The unit is part of every column name, because these columns do not all "
            "agree:",
            "  * _g columns are grams; alcohol_g and daily_alcohol_g are grams of pure "
            "ethanol, not the volume of the drink.",
            "  * caffeine_mg and daily_caffeine_mg are MILLIGRAMS, unlike every gram "
            "column beside them. A cup of coffee is about 95 mg.",
            "  * amount_ml and daily_water_ml are millilitres.",
            "  * weight_g and target_weight_g are grams — the canonical form the "
            f"server stores. weight.csv also gives weight_display in {weight_unit}, with "
            "weight_unit naming it, so you do not have to divide anything by hand.",
            "  * calories are kcal.",
            "An empty cell means nothing was ever recorded there. It does not mean zero "
            "— a meal logged before caffeine tracking existed has an empty "
            "caffeine_mg, not a 0.",
            "",
            "Re-importing",
            "------------",
            "Only meals.csv can be read back in. Hand it to start_meal_import (which "
            "parses it in your browser) or to bulk_import_meals; its column names are "
            "exactly the ones the importer expects, and re-importing the same file twice "
            "is a no-op rather than a set of duplicates.",
            "water.csv, weight.csv, goals.csv, goal_days.csv, profile.csv and "
            "meal_items.csv are export-only for now — there is no import path for "
            "them, so keep this archive if you want that history back.",
            "",
        ]
    )


# ---------------------------------------------------------------------------
# The whole export (``exportAllData``)


@dataclass(frozen=True, slots=True)
class ExportRows:
    meals: Sequence[ExportRow]
    meal_items: Sequence[ExportRow]
    water: Sequence[ExportRow]
    weight: Sequence[ExportRow]
    goals: ExportRow | None
    goal_days: Sequence[ExportRow]
    profile: ExportRow | None


def build_archive(rows: ExportRows, generated_at_ms: float) -> tuple[Counts, bytes]:
    """The archive's bytes from the rows, as ``exportAllData`` builds them."""
    counts = Counts(
        meals=len(rows.meals),
        water=len(rows.water),
        weight=len(rows.weight),
        meal_items=len(rows.meal_items),
        goal_days=len(rows.goal_days),
    )
    configured = rows.profile.get("timezone") if rows.profile is not None else None
    tz = str(configured) if configured is not None else "UTC"
    stored_unit = rows.profile.get("preferred_weight_unit") if rows.profile else None
    weight_unit: WeightUnit = "lb" if stored_unit == "lb" else "kg"
    contents = {
        "meals.csv": build_meals_csv(rows.meals, tz),
        "meal_items.csv": build_meal_items_csv(
            meal_items_for_csv(rows.meal_items, rows.meals), tz
        ),
        "water.csv": build_water_csv(rows.water, tz),
        "weight.csv": build_weight_csv(rows.weight, tz, weight_unit),
        "goals.csv": build_goals_csv(rows.goals, tz),
        "goal_days.csv": build_goal_days_csv(rows.goal_days, tz),
        "profile.csv": build_profile_csv(rows.profile, tz),
        "README.txt": build_export_readme(
            generated_at_ms=generated_at_ms,
            tz=tz,
            tz_configured=configured is not None,
            weight_unit=weight_unit,
            counts=counts,
        ),
    }
    archive = build_zip(
        [(name, contents[name]) for name in EXPORT_ARCHIVE_FILES], generated_at_ms
    )
    return counts, archive


def is_empty(rows: ExportRows) -> bool:
    """Nothing logged, no goals and no profile row: no archive at all."""
    return (
        not rows.meals
        and not rows.water
        and not rows.weight
        and not rows.goal_days
        and rows.goals is None
        and rows.profile is None
    )


async def load_rows(actor: Actor, user_id: str) -> ExportRows:
    """Every row the archive holds, each domain read through its service, in one
    snapshot."""
    async with run(actor) as tx:
        meals = await repository.all_meals(tx, user_id)
        items = await repository.all_meal_items(tx, user_id)
        water_rows = await water.all_entries(tx, user_id)
        weight_rows = await weight.all_entries(tx, user_id)
        goal_row = await goals.goals_row(tx, user_id)
        day_rows = await goals.all_day_rows(tx, user_id)
        profile_row = await profile.profile_row(tx, user_id)
    return ExportRows(
        meals, items, water_rows, weight_rows, goal_row, day_rows, profile_row
    )


@dataclass(frozen=True, slots=True)
class ExportResult:
    counts: Counts
    goals: bool
    profile: bool
    # None only when the account has nothing at all to export.
    download_path: str | None


async def export_all_data(
    actor: Actor,
    user_id: str,
    session_secret: str,
    now_ms: Callable[[], float] = clock.now_ms,
) -> ExportResult:
    rows = await load_rows(actor, user_id)
    counts = Counts(
        len(rows.meals),
        len(rows.water),
        len(rows.weight),
        len(rows.meal_items),
        len(rows.goal_days),
    )
    if is_empty(rows):
        return ExportResult(counts, False, False, None)
    generated_at = now_ms()
    counts, archive = build_archive(rows, generated_at)
    await put_archive(actor, user_id, archive, EXPORT_TTL_SECONDS)
    token = sign_export_token(
        user_id, now_ms() + EXPORT_TTL_SECONDS * 1000, session_secret
    )
    return ExportResult(
        counts, rows.goals is not None, rows.profile is not None, f"/exports/{token}"
    )


async def put_archive(
    actor: Actor, user_id: str, archive: bytes, ttl_seconds: int
) -> None:
    """One row per person: each export overwrites the last. The household token
    exports a member's data, but the row belongs to its user and row level security
    lets only that user write it, so it is written as the system, for a member of the
    token's household only."""
    expires_at = js_date.iso_string(clock.now_ms() + ttl_seconds * 1000)
    if not isinstance(actor, HouseholdActor):
        async with run(actor) as tx:
            await repository.put_archive(tx, user_id, archive, expires_at)
        return
    async with run(SystemActor()) as tx:
        if not await repository.is_member(tx, actor.household_id, user_id):
            raise RuntimeError("not a household member")
        await repository.put_archive(tx, user_id, archive, expires_at)


async def read_archive(user_id: str) -> bytes | None:
    """The live archive a verified link names. No session here: the signed link is
    the only credential, so the read runs as the system."""
    async with run(SystemActor()) as tx:
        return await repository.read_archive(tx, user_id)


async def sweep_expired_archives() -> None:
    async with run(SystemActor()) as tx:
        await repository.sweep_archives(tx)


def summary_text(result: ExportResult, url: str) -> str:
    """The tool's answer: every file's row count, zeros included."""
    c = result.counts
    contents = ", ".join(
        [
            f"{c.meals} meal{'' if c.meals == 1 else 's'}",
            f"{c.water} water {'entry' if c.water == 1 else 'entries'}",
            f"{c.weight} weight {'entry' if c.weight == 1 else 'entries'}",
            "nutrition goals" if result.goals else "no nutrition goals set",
            f"{c.goal_days} per-day goal override{'' if c.goal_days == 1 else 's'}",
            "profile settings" if result.profile else "no profile settings",
        ]
    )
    return (
        f"Exported all data to a ZIP archive: {contents}.\n"
        f"Download (link valid for 60 minutes): {url}"
    )


# ---- the composite views' reads, in the caller's transaction


async def meals_in_window(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[dict[str, Any]]:
    """A person's meals with ``start <= logged_at < end``, oldest first."""
    return await repository.in_window(tx, user_id, start_iso, end_iso)


async def with_meal_items(
    tx: Tx, user_id: str, meals: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Each meal with its ``items`` (``attachMealItems``)."""
    return await repository.attach_items(tx, user_id, meals)


async def item_counts(tx: Tx, user_id: str, meal_ids: Sequence[str]) -> dict[str, int]:
    """How many items each of the person's meals holds (a meal with none is left out),
    for the views' ``locked`` on rows read without their items."""
    return await repository.item_counts(tx, user_id, meal_ids)


async def meal_times_between(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[str]:
    """When each of a person's meals in ``[start, end)`` was logged."""
    return await repository.logged_at_between(tx, user_id, start_iso, end_iso)


# ---- relog and the edit sheet
#
# The Today page's meal writes: Again (``relogMeal`` of ``domain/meals.ts`` with
# ``web/routes/log-relog.ts``) and the edit sheet (``domain/today-edit.ts`` with
# ``web/routes/today-meals.ts``).
#
# A re-log re-snapshots each food line from the catalog as it is now; a line whose
# food was archived or deleted, or whose recipe is gone, keeps the figures it was
# logged with. The edit sheet rebuilds only the lines whose amount changed and scales
# a quick meal by its servings. Both write through ``insert_meal`` / ``update_meal``.


MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")
_FIELDS = (
    "food_id",
    "recipe_id",
    "label",
    "amount",
    "unit",
    "grams",
    "portions",
    "recipe_version",
    "typed_totals",
)


def _unit_or_g(unit: Any) -> str:
    return (js_trim(unit) if isinstance(unit, str) else "") or "g"


def _num(value: Any) -> float | None:
    return None if value is None else float(value)


async def viewer_timezone(actor: Actor, user_id: str) -> str:
    """The person's zone when it is a real one, else UTC (``validateTz``)."""
    tz = profile.timezone_of(await profile.get_profile(actor, user_id))
    return tz if tz and validate_tz(tz) else "UTC"


# ---------------------------------------------------------------------------
# Re-logging (``relogMeal``)


def _relog_meal_type(raw: Any) -> str:
    return raw if raw in MEAL_TYPES else "snack"


def _nutrients_of(row: Mapping[str, Any]) -> dict[str, float | None]:
    return {k: _num(row.get(k)) for k in NUTRIENTS}


def _stored_snapshot(item: Mapping[str, Any], sort_order: int) -> dict[str, Any]:
    return {
        **{k: item.get(k) for k in _FIELDS},
        **_nutrients_of(item),
        "sort_order": sort_order,
    }


def _spec_from_stored(item: Mapping[str, Any]) -> MealItemSpec:
    amount = _num(item.get("amount"))
    if item.get("recipe_id"):
        portions = _num(item.get("portions"))
        return MealItemSpec(
            recipe_id=item["recipe_id"],
            name=item.get("label"),
            portions=1.0 if portions is None else portions,
        )
    if item.get("food_id"):
        return MealItemSpec(
            food_id=item["food_id"],
            name=item.get("label"),
            amount=1.0 if amount is None else amount,
            unit=_unit_or_g(item.get("unit")),
            logged=item,
        )
    return MealItemSpec(
        name=item.get("label"),
        amount=1.0 if amount is None else amount,
        unit=_unit_or_g(item.get("unit")),
    )


@dataclass(frozen=True, slots=True)
class Relogged:
    """``RelogMealOutput``: what a re-log writes."""

    meal_type: str
    description: str
    notes: str | None
    nutrients: dict[str, float | None]
    items: list[dict[str, Any]] | None
    item_digest: str | None


def item_version_owner(item: Mapping[str, Any], owner_id: str | None) -> str | None:
    """Whose recipe version a stored recipe line is recomputed at: none (the base)
    when it was logged on the base or no owner is known, else the owner's own."""
    if item.get("recipe_version") == "base" or not owner_id:
        return None
    return owner_id


async def _relive(
    actor: Actor,
    household_id: str,
    items: Sequence[Mapping[str, Any]],
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    """Each stored line as it would be logged now, or as it was logged when its
    food or recipe is gone (``itemCanRelive``). A recipe line keeps the version it
    was logged at: ``base`` stays on the base, the person's own (null) is ``owner_id``'s
    current version."""
    food_ids = [i["food_id"] for i in items if i.get("food_id")]
    async with run(actor) as tx:
        await take_recipe_shares(tx, household_id, (i.get("recipe_id") for i in items))
        effective = await foods.effective_foods_by_ids(
            foods.store_of(tx), household_id, food_ids
        )
        out: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            spec = _spec_from_stored(item)
            if spec.recipe_id:
                portions = parse_positive(spec.portions, "portion count")
                version_of = item_version_owner(item, owner_id)
                source = await recipe_portion(
                    tx, household_id, spec.recipe_id, portions or 1.0, version_of
                )
                if source is not None:
                    out.append(
                        snapshot_recipe_item(
                            spec,
                            source,
                            portions or 1.0,
                            index,
                            base=version_of is None,
                        )
                    )
                    continue
            elif spec.food_id:
                found = effective.get(spec.food_id)
                if found is not None and found.food.archived_at is None:
                    out.append(snapshot_food_item(spec, found.food, index))
                    continue
            out.append(_stored_snapshot(item, index))
    return out


async def relog_meal(
    actor: Actor,
    household_id: str,
    meal: Mapping[str, Any],
    owner_id: str | None = None,
) -> Relogged:
    """``relogMeal``: a new write from a prior log (free text copies its totals)."""
    items: list[Mapping[str, Any]] = list(meal.get("items") or [])
    notes = meal.get("notes") or None
    if not items:
        return Relogged(
            _relog_meal_type(meal.get("meal_type")),
            str(meal["description"]),
            notes,
            _nutrients_of(meal),
            None,
            None,
        )
    merged = await _relive(actor, household_id, items, owner_id)
    quick = is_quick_log(items)
    return Relogged(
        _relog_meal_type(meal.get("meal_type")),
        # A quick log's meal is its text and the numbers typed, not one item summed.
        str(meal["description"]) if quick else description_from_items(merged),
        notes,
        _nutrients_of(merged[0]) if quick else sum_item_nutrients(merged),
        [
            {"household_id": household_id, **{k: s[k] for k in ITEM_FIELDS}}
            for s in merged
        ],
        item_list_digest([_spec_from_stored(i) for i in items]),
    )


def _write_of(
    out: Relogged,
    logged_at: str,
    sources: Sequence[Mapping[str, Any]],
    idempotency_key: str | None,
) -> MealWrite:
    only = sources[0] if len(sources) == 1 else None
    servings = (
        _num(only.get("servings"))
        if only is not None and not (only.get("items") or [])
        else None
    )
    return MealWrite(
        description=out.description,
        meal_type=out.meal_type,
        **{k: v for k, v in out.nutrients.items() if v is not None},
        servings=servings,
        logged_at=logged_at,
        notes=out.notes,
        idempotency_key=idempotency_key,
        items=out.items,
        item_digest=out.item_digest,
    )


_SUBMIT_KEY_DROP = re.compile(r"[^A-Za-z0-9_-]")


async def log_again(
    actor: Actor,
    user_id: str,
    household_id: str,
    meal: Mapping[str, Any],
    raw_date: str | None,
    submit_key: str | None,
) -> Inserted:
    """Again (``today-again.ts``): the meal logged once more, now when the page
    showed today, else on the page's day. One rendered form's key logs once. While
    ``strict-macros`` is on (read once, here), a meal with no items is not logged
    again: the copy would have no items either."""
    if await foods.strict_macros_on(household_id) and is_locked_meal(
        len(meal.get("items") or [])
    ):
        raise ApiError(Code.meal_locked, MEAL_LOCKED_AGAIN)
    tz = await viewer_timezone(actor, user_id)
    now = clock.now()
    today = profile.date_in_tz(now, tz)
    day = today_date_param(raw_date or "", today)
    if day == today:
        logged_at = profile.js_iso(now)
    else:
        iso, _ = await profile.resolve_write_timestamp(
            actor, user_id, day, allow_future=True
        )
        if iso is None:  # pragma: no cover - a day always resolves
            raise MealItemsError("Could not resolve when to log this meal.")
        logged_at = iso
    key = _SUBMIT_KEY_DROP.sub("", js_trim(submit_key or ""))[:64]
    async with one_transaction_if_recipe(actor, stored_has_recipe(meal.get("items"))):
        out = await relog_meal(actor, household_id, meal, user_id)
        write = _write_of(
            out, logged_at, [meal], f"again:{meal['id']}:{key}" if key else None
        )
        return await insert_meal(actor, user_id, write)


# ---------------------------------------------------------------------------
# The edit sheet (``domain/today-edit.ts``)

MAX_SERVINGS = 999
MAX_SPEC_COMBOS = 256


def _edits_by_portions(item: Mapping[str, Any]) -> bool:
    return item.get("recipe_id") is not None or (
        item.get("food_id") is None and item.get("amount") is None
    )


def edit_item_quantity(item: Mapping[str, Any]) -> float:
    """``editItemQuantity``'s value: portions for a recipe line (or one whose food
    and amount are gone), else the amount."""
    if _edits_by_portions(item):
        portions = _num(item.get("portions"))
        return 1.0 if portions is None else portions
    amount = _num(item.get("amount"))
    return 1.0 if amount is None else amount


def meal_servings(meal: Mapping[str, Any]) -> float:
    s = _num(meal.get("servings"))
    return s if s is not None and math.isfinite(s) and s > 0 else 1.0


def scale_meal_totals(meal: Mapping[str, Any], servings: float) -> dict[str, Any]:
    """``scaleMealTotals``: a quick meal's totals at ``servings`` (stored totals
    are at the meal's own servings, so a second save at 2 does not double)."""
    if not math.isfinite(servings) or servings <= 0:
        raise MealItemsError("Enter servings greater than zero.")
    if servings > MAX_SERVINGS:
        raise MealItemsError(f"Enter {MAX_SERVINGS} servings or fewer.")
    factor = servings / meal_servings(meal)
    out: dict[str, Any] = {}
    for key in NUTRIENTS:
        value = _num(meal.get(key))
        if value is None or not math.isfinite(value):
            out[key] = None
        elif key == "calories":
            out[key] = math_round(value * factor)
        else:
            out[key] = math_round(value * factor * 100) / 100
    return out


def _item_macros_at(item: Mapping[str, Any], amount: float) -> dict[str, Any]:
    base = (
        (_num(item.get("portions")) or 1.0)
        if _edits_by_portions(item)
        else _num(item.get("amount"))
    )
    if base is None or not math.isfinite(base) or base <= 0:
        return _nutrients_of(item)
    factor = amount / base
    out: dict[str, Any] = {}
    for key in NUTRIENTS:
        value = _num(item.get(key))
        if value is None or not math.isfinite(value):
            out[key] = None
        else:
            out[key] = (
                math_round(value * factor) if key == "calories" else value * factor
            )
    return out


def _unique(specs: list[MealItemSpec]) -> list[MealItemSpec]:
    seen: set[str] = set()
    out: list[MealItemSpec] = []
    for spec in specs:
        key = item_list_digest([spec])
        if key not in seen:
            seen.add(key)
            out.append(spec)
    return out


def _candidates(item: Mapping[str, Any]) -> list[MealItemSpec]:
    """``itemSpecCandidatesFromStoredItem``: the specs a stored line may have been
    logged from (unit omitted or not, name passed or not)."""
    label = js_trim(item.get("label") or "")
    if item.get("recipe_id"):
        portions = _num(item.get("portions"))
        p = 1.0 if portions is None else portions
        variants = [MealItemSpec(recipe_id=item["recipe_id"], portions=p)]
        if label:
            variants.append(
                MealItemSpec(recipe_id=item["recipe_id"], portions=p, name=label)
            )
        return _unique(variants)
    raw_amount = _num(item.get("amount"))
    amount = 1.0 if raw_amount is None else raw_amount
    unit = _unit_or_g(item.get("unit"))
    if item.get("food_id"):
        fid = item["food_id"]
        variants = [
            MealItemSpec(food_id=fid, amount=amount, unit=unit),
            MealItemSpec(food_id=fid, amount=amount),
        ]
        if label:
            variants += [
                MealItemSpec(food_id=fid, name=label, amount=amount, unit=unit),
                MealItemSpec(food_id=fid, name=label, amount=amount),
            ]
        return _unique(variants)
    return _unique(
        [
            MealItemSpec(name=label, amount=amount, unit=unit),
            MealItemSpec(name=label, amount=amount),
        ]
    )


def _candidate_lists(lists: list[list[MealItemSpec]]) -> Iterator[list[MealItemSpec]]:
    """``candidateSpecLists``: the uniform picks first, then mixed ones up to
    ``MAX_SPEC_COMBOS``."""
    if not lists:
        return
    widest = max(len(c) for c in lists)
    seen: set[str] = set()
    tried = 0

    def fresh(combo: list[MealItemSpec]) -> bool:
        nonlocal tried
        key = item_list_digest(combo)
        if key in seen:
            return False
        seen.add(key)
        tried += 1
        return True

    for k in range(widest):
        combo = [c[min(k, len(c) - 1)] for c in lists]
        if fresh(combo):
            yield combo
    index = [0] * len(lists)
    while tried < MAX_SPEC_COMBOS:
        combo = [c[index[i]] for i, c in enumerate(lists)]
        if fresh(combo):
            yield combo
        pos = len(lists) - 1
        while pos >= 0:
            index[pos] += 1
            if index[pos] < len(lists[pos]):
                break
            index[pos] = 0
            pos -= 1
        if pos < 0:
            return


def recover_logging_specs(
    user_id: str, meal: Mapping[str, Any]
) -> list[MealItemSpec] | None:
    """``recoverLoggingSpecsFromMeal``: the specs a meal with a server-derived key
    was logged from, found by matching that key."""
    if not str(meal.get("idempotency_key") or "").startswith("auto:"):
        return None
    items = list(meal.get("items") or [])
    if not items:
        return None
    logged_at = profile.js_iso(profile.parse_instant(meal["logged_at"]))
    for specs in _candidate_lists([_candidates(i) for i in items]):
        write = MealWrite(
            description=meal["description"],
            meal_type=meal.get("meal_type"),
            calories=_num(meal.get("calories")),
            protein_g=_num(meal.get("protein_g")),
            carbs_g=_num(meal.get("carbs_g")),
            fat_g=_num(meal.get("fat_g")),
            notes=meal.get("notes"),
            item_digest=item_list_digest(specs),
        )
        key = meal_idempotency_key(user_id, write, logged_at)
        if key == meal["idempotency_key"]:
            return specs
    return None


def _specs_of_stored(items: Sequence[Mapping[str, Any]]) -> list[MealItemSpec]:
    """``itemSpecsFromStoredItems``."""
    out: list[MealItemSpec] = []
    for item in items:
        amount = _num(item.get("amount"))
        if item.get("recipe_id"):
            portions = _num(item.get("portions"))
            out.append(
                MealItemSpec(
                    recipe_id=item["recipe_id"],
                    portions=1.0 if portions is None else portions,
                )
            )
        elif item.get("food_id"):
            out.append(
                MealItemSpec(
                    food_id=item["food_id"],
                    name=item.get("label"),
                    amount=1.0 if amount is None else amount,
                    unit=_unit_or_g(item.get("unit")),
                )
            )
        else:
            out.append(
                MealItemSpec(
                    name=item.get("label"),
                    amount=1.0 if amount is None else amount,
                    unit=_unit_or_g(item.get("unit")),
                )
            )
    return out


def _spec_at(
    spec: MealItemSpec, item: Mapping[str, Any], amount: float
) -> MealItemSpec:
    """``loggingSpecAtAmount``."""
    if item.get("recipe_id"):
        return replace(spec, recipe_id=item["recipe_id"], portions=amount)
    if item.get("food_id"):
        return replace(spec, food_id=item["food_id"], amount=amount)
    return replace(spec, name=item.get("label"), amount=amount)


def _spec_for_changed(item: Mapping[str, Any], amount: float) -> MealItemSpec:
    if item.get("recipe_id"):
        return MealItemSpec(recipe_id=item["recipe_id"], portions=amount)
    if item.get("food_id"):
        return MealItemSpec(
            food_id=item["food_id"],
            name=item.get("label"),
            amount=amount,
            unit=_unit_or_g(item.get("unit")),
            logged=item,
        )
    return MealItemSpec(
        name=item.get("label"), amount=amount, unit=_unit_or_g(item.get("unit"))
    )


def _to_recompute(spec: MealItemSpec, item: Mapping[str, Any]) -> MealItemSpec:
    if not item.get("food_id"):
        return spec
    unit = (js_trim(spec.unit) if spec.unit else "") or _unit_or_g(item.get("unit"))
    return replace(spec, unit=unit, logged=item)


def _write_row(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "household_id": item.get("household_id"),
        **{k: item.get(k) for k in _FIELDS},
        **_nutrients_of(item),
        "sort_order": item.get("sort_order"),
    }


def _scaled_free_text(item: Mapping[str, Any], amount: float) -> dict[str, Any]:
    scaled = _item_macros_at(item, amount)
    if _edits_by_portions(item):
        return {**_write_row(item), "portions": amount, **scaled}
    base = _num(item.get("amount"))
    base = 1.0 if base is None else base
    grams = _num(item.get("grams"))
    if grams is not None and base > 0:
        grams = math_round(grams * amount / base * 10) / 10
    return {**_write_row(item), "amount": amount, "grams": grams, **scaled}


async def _patch_from_amounts(
    actor: Actor,
    household_id: str,
    items: Sequence[Mapping[str, Any]],
    amounts: Mapping[str, float],
    stored_description: str | None,
    logging_specs: Sequence[MealItemSpec] | None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """``mealEditPatchFromItemAmounts``: rebuild only the lines whose amount
    changed; untouched lines stay as logged. A recipe line keeps the version it was
    logged at (``item_version_owner``)."""
    before = description_from_items(items)
    keep_description = stored_description is not None and stored_description != before
    writes: list[dict[str, Any]] = []
    digest_specs: list[MealItemSpec] = []
    async with run(actor) as tx:
        await take_recipe_shares(
            tx,
            household_id,
            (
                i.get("recipe_id")
                for i in items
                if amounts[i["id"]] != edit_item_quantity(i)
            ),
        )
    for index, item in enumerate(items):
        amount = amounts[item["id"]]
        prior = edit_item_quantity(item)
        logging = logging_specs[index] if logging_specs else None
        if logging is not None:
            digest_specs.append(
                logging if amount == prior else _spec_at(logging, item, amount)
            )
        if amount == prior:
            writes.append(_write_row(item))
            continue
        if item.get("food_id") or item.get("recipe_id"):
            spec = _to_recompute(
                _spec_at(logging, item, amount)
                if logging is not None
                else _spec_for_changed(item, amount),
                item,
            )
            computed = await meal_write_from_items(
                actor,
                household_id,
                [spec],
                for_user_id=item_version_owner(item, owner_id),
            )
            if not computed.items:  # pragma: no cover - one spec makes one line
                raise MealItemsError("Could not recompute this meal item.")
            writes.append({**computed.items[0], "sort_order": item.get("sort_order")})
            continue
        writes.append(_scaled_free_text(item, amount))
    totals = sum_item_nutrients(writes)
    return {
        "description": stored_description
        if keep_description and stored_description is not None
        else description_from_items(writes),
        **totals,
        "items": writes,
        "item_digest": item_list_digest(digest_specs or _specs_of_stored(writes)),
    }


def _form_number(raw: str | float | None) -> float:
    """``Number(formText(...))``: a blank or missing field is 0, junk is NaN."""
    if raw is None:
        return 0.0
    if isinstance(raw, str):
        return string_to_number(raw)
    return float(raw)


_TIME = re.compile(r"^(\d{1,2}):(\d{2})$", re.ASCII)


def local_time_value(logged_at: str, tz: str) -> str:
    """``mealLocalTimeValue``: ``HH:MM`` of the meal in ``tz``."""
    ms = profile.to_ms(profile.parse_instant(logged_at))
    _, _, _, hour, minute, _ = wall_fields(ms, tz)
    return f"{hour:02d}:{minute:02d}"


def logged_at_from_local_time(day: str, time: str) -> str:
    """``mealLoggedAtFromLocalTime``: wall time on ``day``, for
    ``resolve_write_timestamp``."""
    m = _TIME.match(js_trim(time))
    if not m:
        raise MealItemsError("Enter a valid time.")
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        raise MealItemsError("Enter a valid time.")
    return f"{day}T{hour:02d}:{minute:02d}:00"


@dataclass(frozen=True, slots=True)
class SheetEdit:
    """The edit sheet's form, as typed (``today-meals.ts``)."""

    meal_type: str
    logged_time: str
    item_amounts: Mapping[str, str | float | None]
    servings: str | float | None


async def edit_from_sheet(
    actor: Actor,
    user_id: str,
    household_id: str,
    meal: Row,
    form: SheetEdit,
) -> Row:
    """Save the edit sheet: the slot, the time on the meal's own local day, each
    line's amount (only changed lines are rebuilt) or a quick meal's servings. A
    sheet saved as it opened writes nothing. It never moves a meal to another day.
    While ``strict-macros`` is on (read once, here) a meal with no items keeps its
    servings, and any other change to its totals is refused."""
    strict = await foods.strict_macros_on(household_id)
    tz = await viewer_timezone(actor, user_id)
    day = profile.date_in_tz(profile.parse_instant(meal["logged_at"]), tz)
    meal_type = js_trim(form.meal_type).lower()
    if meal_type not in MEAL_TYPES:
        raise MealItemsError("Choose a meal type.")
    time_unchanged = js_trim(form.logged_time) == local_time_value(
        meal["logged_at"], tz
    )
    patch: dict[str, Any] = {"meal_type": meal_type}
    if not time_unchanged:
        local = logged_at_from_local_time(day, form.logged_time)
        iso, _ = await profile.resolve_write_timestamp(
            actor, user_id, local, allow_future=True
        )
        patch["logged_at"] = iso
    items: list[Mapping[str, Any]] = list(meal.get("items") or [])
    if items:
        amounts: dict[str, float] = {}
        for item in items:
            amount = _form_number(form.item_amounts.get(item["id"]))
            if amount <= 0:
                raise MealItemsError("Enter an amount greater than zero.")
            amounts[item["id"]] = amount
        logging = recover_logging_specs(user_id, meal)
        digest_specs = logging if logging is not None else _specs_of_stored(items)
        unchanged = all(amounts[i["id"]] == edit_item_quantity(i) for i in items)
        if not unchanged:
            async with one_transaction_if_recipe(actor, stored_has_recipe(items)):
                patch.update(
                    await _patch_from_amounts(
                        actor,
                        household_id,
                        items,
                        amounts,
                        meal["description"],
                        logging,
                        user_id,
                    )
                )
                return await update_meal(
                    actor, user_id, meal["id"], MealPatch(**patch), strict=strict
                )
        elif time_unchanged and meal_type == meal.get("meal_type"):
            return meal
        else:
            patch["item_digest"] = item_list_digest(digest_specs)
    else:
        current = meal_servings(meal)
        servings = math_round(_form_number(form.servings) * 100) / 100
        if servings != current:
            scaled = scale_meal_totals(meal, servings)
            patch.update({k: v for k, v in scaled.items() if v is not None})
            patch["servings"] = servings
    return await update_meal(
        actor, user_id, meal["id"], MealPatch(**patch), strict=strict
    )


async def owned_meal(actor: Actor, user_id: str, meal_id: str) -> Row | None:
    """The person's meal with its items, or None (also for an id that is no uuid)."""
    async with run(actor) as tx:
        meal = await repository.by_id(tx, user_id, meal_id)
        if meal is None:
            return None
        return (await repository.attach_items(tx, user_id, [meal]))[0]
