"""kitchen/service.py: the fridge, the stock ledger, put-away and eat.

The ledger is data integrity: every change to ``fridge_items`` writes its
``stock_movements`` row, so a food's items add up to its movements
(``ledger_matches_stock``). These tests drive the api through its tools and its
service, on the real schema, and hold it to TypeScript's own writes on a twin
database.
"""

import asyncio
import contextvars
import random
import uuid
from pathlib import Path
from typing import Any, LiteralString, cast

import psycopg
import pytest
from fastmcp import FastMCP

from foodable_api.core.actor import UserActor
from foodable_api.core.db import run
from foodable_api.core.guard import (
    DestructiveWrite,
    Done,
    SnapshotRecorder,
    ToolCaller,
    UndoResult,
    run_destructive,
    undo_agent_action,
)
from foodable_api.core.mcp import RecordedTool, SentAsRecorded
from foodable_api.core.notify import Notify
from foodable_api.domains.foods import tools as foods_tools
from foodable_api.domains.foods.service import Food
from foodable_api.domains.kitchen import repository as repo
from foodable_api.domains.kitchen import service
from tests.core.conftest import HOUSEHOLD_ID, OWNER_ID, RealDb
from tests.domains.household.conftest import _as  # pyright: ignore[reportPrivateUsage]
from tests.domains.kitchen.conftest import (
    DAIRY,
    EGGS,
    FLOUR,
    FRIDGE,
    MILK,
    PANTRY,
    ROLL,
    SECOND_STORE,
    STORE,
    Twins,
    call_tool,
    kitchen_rows,
    ledger_holds,
    text,
    ts,
)
from tests.support.bun_eval import bun_eval
from tests.support.ts_server import run_ts, user_actor

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
FOODS = (EGGS, MILK, FLOUR)
UNITS = {EGGS: ("each", "g"), MILK: ("ml", "l", "g"), FLOUR: ("g", "kg")}


async def items_of(food_id: str) -> list[service.Item]:
    async with run(OWNER) as tx:
        return [
            i
            for i in await service.list_items(tx, HOUSEHOLD_ID)
            if i.food_id == food_id
        ]


async def ok(name: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await call_tool(OWNER, name, args)
    assert result.get("isError") is not True, f"{name} {args}: {text(result)}"
    return result


# ---- the property: generated sequences keep the ledger matching stock


async def _random_step(rng: random.Random) -> str:
    """One generated step through the api's tools; returns what it did."""
    food = rng.choice(FOODS)
    unit = rng.choice(UNITS[food])
    amount = rng.choice((1, 2, 3, 12, 50, 250, 0.5))
    have = await items_of(food)
    op = rng.choice(
        (
            "add",
            "add",
            "put_away",
            "edit",
            "eat",
            "discard",
            "move",
            "delete",
            "deletes",
        )
    )
    if op in ("edit", "eat", "discard", "move", "delete", "deletes") and not have:
        op = "add"
    item = rng.choice(have) if have else None
    match op:
        case "add":
            await ok(
                "add_fridge_item",
                {
                    "location_id": rng.choice((FRIDGE, PANTRY)),
                    "kind": "food",
                    "food_id": food,
                    "amount": amount,
                    "unit": unit,
                },
            )
        case "put_away":
            added = await ok(
                "add_grocery_line",
                {"kind": "food", "food_id": food, "amount": amount, "unit": unit},
            )
            line_id = added["structuredContent"]["id"]
            await ok("put_away_grocery_lines", {"line_ids": [line_id]})
        case "edit":
            assert item is not None
            await ok("update_fridge_item", {"id": item.id, "amount": amount})
        case "eat":
            assert item is not None
            await ok(
                "eat_fridge_item",
                {"id": item.id, "amount": min(amount, item.amount)},
            )
        case "discard":
            assert item is not None
            await ok("discard_fridge_item", {"id": item.id})
        case "move":
            assert item is not None
            await ok(
                "move_fridge_items",
                {"ids": [item.id], "location_id": rng.choice((FRIDGE, PANTRY))},
            )
        case "delete":
            assert item is not None
            await ok("delete_fridge_item", {"id": item.id})
        case _:
            await ok("delete_fridge_items", {"ids": [i.id for i in have[:2]]})
    return f"{op} {food[-1]} {amount} {unit}"


@pytest.mark.parametrize("seed", range(4))
async def test_generated_sequences_keep_the_ledger_matching_stock(
    kitchen: RealDb, seed: int
) -> None:
    kitchen.execute("update public.household_members set agents_can_delete = true")
    rng = random.Random(seed)  # noqa: S311 - a repeatable sequence, not a secret
    done: list[str] = []
    for _ in range(25):
        done.append(await _random_step(rng))
        assert await ledger_holds() == [], done
    # The sequence did change stock: something is in the fridge or was used up.
    assert kitchen.scalar("select count(*) from public.stock_movements") > 0


# ---- decrements: oldest expiry first, never below zero


async def _stock(amount: float, expires_on: str | None, location: str = FRIDGE) -> None:
    await service.apply_movement(
        OWNER,
        service.MovementInput(
            household_id=HOUSEHOLD_ID,
            food_id=MILK,
            delta=amount,
            unit="ml",
            reason="purchase",
            location_id=location,
            expires_on=expires_on,
        ),
    )


async def _take(amount: float) -> service.Applied:
    return await service.apply_movement(
        OWNER,
        service.MovementInput(
            household_id=HOUSEHOLD_ID,
            food_id=MILK,
            delta=-amount,
            unit="ml",
            reason="eat",
        ),
    )


async def test_a_decrement_takes_the_oldest_expiry_first(kitchen: RealDb) -> None:
    await _stock(500, "2026-12-09", PANTRY)
    await _stock(300, None)
    await _stock(200, "2026-12-03")
    await _take(350)
    left = sorted((i.expires_on or "", i.amount) for i in await items_of(MILK))
    # The 200 ml expiring first went, then 150 of the next one; the undated item
    # (never expires) is drawn last.
    assert left == [("", 300.0), ("2026-12-09", 350.0)]
    assert await ledger_holds() == []


async def test_a_decrement_never_goes_below_zero(kitchen: RealDb) -> None:
    await _stock(200, "2026-12-03")
    applied = await _take(450)
    assert await items_of(MILK) == []
    assert applied.shortfall is not None
    assert applied.shortfall.amount == 250
    total = kitchen.scalar(
        "select sum(delta)::float8 from public.stock_movements where food_id = %s",
        (MILK,),
    )
    assert total == 0
    assert await ledger_holds() == []


# ---- decrements: the plan is TypeScript's planDecrement, item for item

_UNITS = (
    *("g", "kg", "mg", "oz", "lb", "ml", "l", "tsp", "tbsp", "fl oz", "cup"),
    *("pint", "quart", "gallon", "each"),
)
_AMOUNTS = (
    *(0.1, 0.2, 0.3, 0.5, 1, 1.5, 2, 3, 6, 12, 33.3, 50, 100, 150, 250, 333),
    *(1000, 0.05, 2.25),
)
_EXPIRES = (None, None, "2026-12-03", "2026-12-05", "2026-12-03")


def _uuid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def _decrement_cases(seed: int, count: int) -> list[dict[str, Any]]:
    """Generated foods (a plain food, sometimes a product under it, factors present
    or missing), one to four items of them in list order, dated and undated, and a
    take of the food or of one pinned item."""
    rng = random.Random(seed)  # noqa: S311 - a repeatable sequence, not a secret
    cases: list[dict[str, Any]] = []
    for _ in range(count):
        plain: dict[str, Any] = {
            "id": _uuid(rng),
            "unit": rng.choice(("g", "ml", "each", "l", "kg", "oz", "cup")),
            "gpe": rng.choice((None, 50, 30.5, 1, 120)),
            "gpm": rng.choice((None, 1.03, 1, 0.92, 1.3)),
            "generic": None,
        }
        family = [plain]
        if rng.random() < 0.3:
            family.append(
                {
                    "id": _uuid(rng),
                    "unit": rng.choice(("g", "ml", "each")),
                    "gpe": rng.choice((None, 60)),
                    "gpm": rng.choice((None, 1.1)),
                    "generic": plain["id"],
                }
            )
        items = [
            {
                "id": _uuid(rng),
                "food": rng.choice(family)["id"],
                "amount": rng.choice(_AMOUNTS),
                "unit": rng.choice(_UNITS),
                "expires": rng.choice(_EXPIRES),
            }
            for _ in range(rng.randint(1, 4))
        ]
        pinned = rng.choice((None, None, items[0]["id"]))
        cases.append(
            {
                "foods": family,
                "items": items,
                "food": items[0]["food"] if pinned else plain["id"],
                "delta": -rng.choice(_AMOUNTS),
                "unit": rng.choice(_UNITS),
                "item": pinned,
            }
        )
    return cases


_TS_PLANS = """
const s = await import(server + "/src/domain/stock.ts");
return input.map((c) => {
    const fm = new Map(c.foods.map((f) => [f.id, { id: f.id, householdId: "h",
        kind: "food", name: "F", defaultUnit: f.unit, gramsPerEach: f.gpe,
        gramsPerMl: f.gpm, genericFoodId: f.generic }]));
    const items = c.items.map((i) => ({ id: i.id, householdId: "h", locationId: "l",
        kind: "food", displayName: "F", quantity: { amount: i.amount, unit: i.unit },
        foodId: i.food, purchasedOn: null, openedOn: null, expiresOn: i.expires }));
    const need = fm.get(c.food);
    try {
        const p = s.planDecrement(items, fm, need, need, { foodId: c.food,
            delta: c.delta, unit: c.unit, fridgeItemId: c.item });
        return { applied: p.applied, shortfall: p.shortfall,
            single: p.useSingleMovementForm,
            steps: p.steps.map((t) => [t.item.id, t.amountAfter, t.remove, t.counted]),
            moves: s.plannedDecrementMovements(p, need, c.item).map((m) =>
                [m.foodId, m.fridgeItemId, m.delta, m.unit]) };
    } catch (e) {
        return { error: String(e.message) };
    }
});
"""


def _api_plan(case: dict[str, Any]) -> dict[str, Any]:
    family = {
        f["id"]: Food(
            id=f["id"],
            household_id="h",
            kind="food",
            name="F",
            normalized_name="f",
            default_unit=f["unit"],
            grams_per_each=f["gpe"],
            grams_per_ml=f["gpm"],
            generic_food_id=f["generic"],
        )
        for f in case["foods"]
    }
    items = [
        service.Item(
            id=i["id"],
            household_id="h",
            location_id="l",
            kind="food",
            display_name="F",
            amount=i["amount"],
            unit=i["unit"],
            food_id=i["food"],
            expires_on=i["expires"],
        )
        for i in case["items"]
    ]
    need = family[case["food"]]
    try:
        plan = service.plan_decrement(
            items,
            family,
            need,
            need,
            need.id,
            case["delta"],
            case["unit"],
            case["item"],
        )
    except service.KitchenInputError as err:
        return {"error": str(err.detail)}
    moves = service.planned_movements(plan, need.id, case["item"])
    return {
        "applied": plan.applied,
        "shortfall": plan.shortfall,
        "single": plan.single_movement,
        "steps": [[s.item.id, s.amount_after, s.remove, s.counted] for s in plan.steps],
        "moves": [[m.food_id, m.fridge_item_id, m.delta, m.unit] for m in moves],
    }


def _undated_tie(case: dict[str, Any]) -> bool:
    undated = [i for i in case["items"] if i["expires"] is None]
    return case["item"] is None and len(undated) >= 2


@pytest.mark.parametrize("seed", [7, 11])
def test_a_decrement_plans_what_typescript_plans_dated_or_not(seed: int) -> None:
    """Bun-differential: TypeScript's comparator says two undated items are equal
    (Infinity - Infinity is NaN, which sort reads as 0), so they stay in the order
    the fridge lists them; the api must draw from them in that same order."""
    cases = _decrement_cases(seed, 1500)
    # The generated sets hold the shape that diverged: two or more undated items of
    # the food, listed so their ids do not sort in list order.
    assert sum(_undated_tie(c) for c in cases) > 100
    by_ts = bun_eval(_TS_PLANS, cases)
    differ = [
        (c, ts_plan, api_plan)
        for c, ts_plan in zip(cases, by_ts, strict=True)
        if (api_plan := _api_plan(c)) != ts_plan
    ]
    assert differ == [], differ[:3]


async def test_two_undated_milks_are_drawn_in_typescripts_order(
    twins: Twins, tmp_path: Path
) -> None:
    """Two undated cartons of milk: the older one (whose id sorts last) is drawn
    from first, on either server. The api locks both by id (the newer first), and
    plans after the locks, so the draw order is still TypeScript's."""
    older, newer = (
        "ffffffff-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-0000000000aa",
    )
    for url in (twins.mixed.owner_url, twins.ts_owner_url):
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(
                "insert into public.fridge_items (id, household_id, location_id, "
                "kind, display_name, amount, unit, food_id, created_at) values "
                "(%(older)s, %(h)s, %(f)s, 'food', 'Milk', 500, 'ml', %(m)s, "
                "now() - interval '2 days'), "
                "(%(newer)s, %(h)s, %(f)s, 'food', 'Milk', 500, 'ml', %(m)s, "
                "now() - interval '1 day')",
                {
                    "older": older,
                    "newer": newer,
                    "h": HOUSEHOLD_ID,
                    "f": FRIDGE,
                    "m": MILK,
                },
            )
            conn.execute(
                "insert into public.stock_movements (id, household_id, food_id, "
                "delta, unit, reason) values (gen_random_uuid(), %s, %s, 1000, 'ml', "
                "'adjust')",
                (HOUSEHOLD_ID, MILK),
            )
    step = {"op": "take", "food": MILK, "amount": 100, "unit": "ml"}
    assert _ts_steps((twins.ts_owner_url, twins.ts_app_url), tmp_path, [step]) == ["ok"]
    assert await _api_step(step) == "ok"
    for url in (twins.mixed.owner_url, twins.ts_owner_url):
        with psycopg.connect(url, autocommit=True) as conn:
            left = conn.execute(
                "select id::text, amount::float8 from public.fridge_items "
                "order by created_at"
            ).fetchall()
        assert left == [(older, 400.0), (newer, 500.0)], url
    assert kitchen_rows(twins.mixed.owner_url) == kitchen_rows(twins.ts_owner_url)
    assert await ledger_holds() == []


# ---- cross-server: the same sequence split between the servers


STEPS: list[dict[str, Any]] = [
    {"op": "add", "food": MILK, "amount": 1, "unit": "l", "expires_on": "2026-12-04"},
    {
        "op": "add",
        "food": MILK,
        "amount": 250,
        "unit": "ml",
        "expires_on": "2026-12-02",
    },
    {"op": "add", "food": EGGS, "amount": 12, "unit": "each"},
    {"op": "take", "food": MILK, "amount": 350, "unit": "ml"},
    {"op": "put_away", "food": EGGS, "amount": 6, "unit": "each"},
    {"op": "eat", "food": EGGS, "amount": 100, "unit": "g"},
    {"op": "add", "food": FLOUR, "amount": 1, "unit": "kg"},
    {"op": "take", "food": FLOUR, "amount": 1, "unit": "each"},
    {"op": "discard", "food": MILK},
    {"op": "put_away", "food": MILK, "amount": 2, "unit": "l"},
    {"op": "take", "food": EGGS, "amount": 20, "unit": "each"},
    {"op": "add", "food": ROLL, "amount": 4, "unit": "each"},
]

_TS_STEPS = """
const stockMod = await import(src + "/domain/stock.ts");
const { liveFridgeStore } = await import(src + "/db/fridge.ts");
const { liveStockStore } = await import(src + "/db/stock.ts");
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const { liveGroceryStore } = await import(src + "/db/grocery.ts");
const { newId } = await import(src + "/domain/ids.ts");
const fridge = liveFridgeStore();
const stock = liveStockStore();
const foods = liveFoodsStore();
const grocery = liveGroceryStore();
const h = input.householdId;
const pick = async (food) => {
    const items = (await fridge.listItems(h)).filter((i) => i.foodId === food);
    items.sort((a, b) =>
        (a.expiresOn ?? "9999-12-31").localeCompare(b.expiresOn ?? "9999-12-31") ||
        a.quantity.amount - b.quantity.amount);
    return items[0];
};
const out = [];
for (const s of input.steps) {
    try {
        if (s.op === "add") {
            await stockMod.applyMovement(fridge, stock, foods, {
                householdId: h, foodId: s.food, delta: s.amount, unit: s.unit,
                reason: "adjust", locationId: input.fridge,
                expiresOn: s.expires_on ?? null, actorUserId: input.userId,
            });
        } else if (s.op === "take") {
            await stockMod.applyMovement(fridge, stock, foods, {
                householdId: h, foodId: s.food, delta: -s.amount, unit: s.unit,
                reason: "eat", actorUserId: input.userId,
            });
        } else if (s.op === "eat") {
            const item = await pick(s.food);
            await stockMod.applyMovement(fridge, stock, foods, {
                householdId: h, foodId: s.food, delta: -s.amount, unit: s.unit,
                reason: "eat", fridgeItemId: item.id, actorUserId: input.userId,
            });
        } else if (s.op === "discard") {
            const item = await pick(s.food);
            await stockMod.discardFridgeItem(fridge, stock, foods, {
                householdId: h, itemId: item.id, actorUserId: input.userId,
            });
        } else if (s.op === "put_away") {
            const food = await foods.getFood(h, s.food);
            const line = {
                id: newId(), householdId: h, storeId: input.store,
                sectionId: input.section, kind: "food", displayName: food.name,
                quantity: { amount: s.amount, unit: s.unit }, foodId: s.food,
                checked: true, source: "manual", sourceFridgeItemId: null, note: null,
            };
            await grocery.insertLine(line);
            await stockMod.putAwayGroceryLines(grocery, fridge, stock, foods, {
                householdId: h, lineIds: [line.id], locationId: input.fridge,
                actorUserId: input.userId,
            });
        }
        out.push("ok");
    } catch (err) {
        out.push(String(err.message ?? err));
    }
}
return out;
"""


async def _api_step(step: dict[str, Any]) -> str:
    food = step["food"]
    try:
        match step["op"]:
            case "add":
                await service.apply_movement(
                    OWNER,
                    service.MovementInput(
                        household_id=HOUSEHOLD_ID,
                        food_id=food,
                        delta=step["amount"],
                        unit=step["unit"],
                        reason="adjust",
                        location_id=FRIDGE,
                        expires_on=step.get("expires_on"),
                        actor_user_id=OWNER_ID,
                    ),
                )
            case "take" | "eat":
                item = _pick(await items_of(food)) if step["op"] == "eat" else None
                await service.apply_movement(
                    OWNER,
                    service.MovementInput(
                        household_id=HOUSEHOLD_ID,
                        food_id=food,
                        delta=-step["amount"],
                        unit=step["unit"],
                        reason="eat",
                        fridge_item_id=item.id if item else None,
                        actor_user_id=OWNER_ID,
                    ),
                )
            case "discard":
                item = _pick(await items_of(food))
                assert item is not None
                await service.apply_movement(
                    OWNER,
                    service.MovementInput(
                        household_id=HOUSEHOLD_ID,
                        food_id=food,
                        delta=-item.amount,
                        unit=item.unit,
                        reason="discard",
                        fridge_item_id=item.id,
                        actor_user_id=OWNER_ID,
                    ),
                )
            case _:
                async with run(OWNER) as tx:
                    found = await service.foods.find_food_by_id(
                        service.FoodsStore(tx), HOUSEHOLD_ID, food
                    )
                    line = service.Line(
                        id=service.new_id(),
                        household_id=HOUSEHOLD_ID,
                        store_id=STORE,
                        section_id=DAIRY,
                        kind="food",
                        display_name=found.name,
                        amount=step["amount"],
                        unit=step["unit"],
                        food_id=food,
                        checked=True,
                        source="manual",
                        source_fridge_item_id=None,
                        note=None,
                    )
                    await repo.insert_line(tx, service.line_to_row(line))
                _, answer = await service.put_away(
                    OWNER,
                    HOUSEHOLD_ID,
                    [line.id],
                    location_id=FRIDGE,
                    product_food_ids=None,
                    amounts=[],
                )
                if answer.get("failed"):
                    return str(answer["failed"])
    except Exception as err:  # a refusal is part of the sequence
        return str(err)
    return "ok"


def _pick(items: list[service.Item]) -> service.Item | None:
    ordered = sorted(items, key=lambda i: (i.expires_on or "9999-12-31", i.amount))
    return ordered[0] if ordered else None


def _ts_steps(url: tuple[str, str], tmp_path: Path, steps: list[dict[str, Any]]) -> Any:
    return run_ts(
        url[0],
        url[1],
        tmp_path,
        _TS_STEPS,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        userId=OWNER_ID,
        fridge=FRIDGE,
        store=STORE,
        section=DAIRY,
        steps=steps,
    )


async def test_a_sequence_split_between_the_servers_leaves_typescripts_rows(
    twins: Twins, tmp_path: Path
) -> None:
    alone = _ts_steps((twins.ts_owner_url, twins.ts_app_url), tmp_path, STEPS)
    assert alone.count("ok") >= len(STEPS) - 1, alone
    mixed: list[str] = []
    for index, step in enumerate(STEPS):
        if index % 2:
            mixed.append(await _api_step(step))
        else:
            mixed += _ts_steps(
                (twins.mixed.owner_url, twins.mixed.app_url), tmp_path, [step]
            )
        # The ledger holds after every step, whichever server took it.
        assert await ledger_holds() == [], (index, step)
    assert mixed == alone
    assert kitchen_rows(twins.mixed.owner_url) == kitchen_rows(twins.ts_owner_url)


async def test_a_remainder_finer_than_a_tenth_drifts_alike_on_both_servers(
    twins: Twins, tmp_path: Path
) -> None:
    """A known drift, kept as TypeScript has it (reported, not fixed here): a
    decrement leaves the rest of an item in the item's own unit rounded to a tenth,
    so 1 l less 150 ml stays as 0.9 l while the movement says -400 ml in all. The
    api writes the same rows, so neither server's ledger disagrees with the other."""
    steps = [*STEPS[:2], {"op": "take", "food": MILK, "amount": 400, "unit": "ml"}]
    _ts_steps((twins.ts_owner_url, twins.ts_app_url), tmp_path, steps)
    _ts_steps((twins.mixed.owner_url, twins.mixed.app_url), tmp_path, steps[:2])
    assert await _api_step(steps[2]) == "ok"
    assert kitchen_rows(twins.mixed.owner_url) == kitchen_rows(twins.ts_owner_url)
    (milk,) = await items_of(MILK)
    assert (milk.amount, milk.unit) == (0.9, "l")
    assert await ledger_holds() == ["Milk"]


# ---- put-away and eat across the servers, units through to_grams


async def test_eggs_put_away_by_typescript_are_eaten_by_grams_in_the_api(
    kitchen: RealDb, tmp_path: Path
) -> None:
    _ts_steps(
        (kitchen.owner_url, kitchen.app_url),
        tmp_path,
        [{"op": "put_away", "food": EGGS, "amount": 6, "unit": "each"}],
    )
    (item,) = await items_of(EGGS)
    # 120 g of eggs at 50 g each is 2.4 eggs: 3.6 are left.
    await _api_step({"op": "eat", "food": EGGS, "amount": 120, "unit": "g"})
    (left,) = await items_of(EGGS)
    assert (left.id, left.amount, left.unit) == (item.id, 3.6, "each")
    assert await ledger_holds() == []


async def test_flour_without_factors_cannot_be_taken_by_the_each(
    kitchen: RealDb, tmp_path: Path
) -> None:
    await _api_step({"op": "put_away", "food": FLOUR, "amount": 1, "unit": "kg"})
    before = kitchen_rows(kitchen.owner_url)
    by_ts = _ts_steps(
        (kitchen.owner_url, kitchen.app_url),
        tmp_path,
        [{"op": "take", "food": FLOUR, "amount": 2, "unit": "each"}],
    )
    by_api = await _api_step({"op": "take", "food": FLOUR, "amount": 2, "unit": "each"})
    # No grams per each: the factor stays unknown, so neither server guesses one and
    # the flour is untouched (the take records a zero movement on both).
    after = kitchen_rows(kitchen.owner_url)
    assert after["items"] == before["items"]
    assert by_ts == [by_api]
    assert await ledger_holds() == []


async def test_milk_put_away_by_the_api_reads_back_the_same_in_typescript(
    kitchen: RealDb, tmp_path: Path
) -> None:
    await _api_step({"op": "put_away", "food": MILK, "amount": 1, "unit": "l"})
    read = ts(
        kitchen,
        tmp_path,
        """
const { liveFridgeStore } = await import(src + "/db/fridge.ts");
const { liveStockStore } = await import(src + "/db/stock.ts");
const items = await liveFridgeStore().listItems(input.householdId);
const moves = await liveStockStore().listMovements(input.householdId);
return { items: items.map((i) => [i.foodId, i.quantity.amount, i.quantity.unit,
    i.locationId]), moves: moves.map((m) => [m.foodId, m.delta, m.unit, m.reason,
    m.groceryLineId != null]) };
""",
    )
    assert read == {
        "items": [[MILK, 1, "l", FRIDGE]],
        "moves": [[MILK, 1, "l", "purchase", True]],
    }


# ---- concurrency: two writes on the same item at once
#
# The api takes FOR UPDATE row locks on the items before it reads their amounts, so
# an api write waits for any other api write, and for a TypeScript write that took
# the row first. TypeScript reads amounts without a lock and writes an absolute
# amount, so a TypeScript write that read before an api write committed overwrites
# it: a known limit (and a TS-vs-TS race in production today) until P19 makes the
# api the only writer.

_P19_RACE = (
    "Known limit until P19 (plan amendment 2026-12-03 P19, from QA P11 F2): "
    "TypeScript reads fridge amounts without a row lock and writes absolute amounts, "
    "so a TS decrement that read before an api decrement committed overwrites it"
)


def _take_milk(amount: float) -> service.MovementInput:
    return service.MovementInput(
        household_id=HOUSEHOLD_ID,
        food_id=MILK,
        delta=-amount,
        unit="ml",
        reason="eat",
        actor_user_id=OWNER_ID,
    )


async def _waiting_on_a_lock(real: RealDb, count: int) -> None:
    """Returns once ``count`` sessions on this database wait for a lock."""
    for _ in range(600):
        waiting = real.scalar(
            "select count(*) from pg_stat_activity where datname = current_database() "
            "and wait_event_type = 'Lock'"
        )
        if waiting >= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{count} session(s) never waited for a lock")


def _milk_after_two_takes_of_50(real: RealDb) -> tuple[Any, Any]:
    return (
        real.scalar(
            "select amount::float8 from public.fridge_items where food_id = %s", (MILK,)
        ),
        real.scalar("select count(*) from public.stock_movements where reason = 'eat'"),
    )


async def test_two_api_eats_at_once_lose_no_movement(kitchen: RealDb) -> None:
    await _api_step({"op": "add", "food": MILK, "amount": 1000, "unit": "ml"})
    outside = contextvars.copy_context()  # the second eat runs its own transaction
    async with run(OWNER) as tx:
        await service.apply_movement_in(tx, _take_milk(50))
        second = asyncio.create_task(
            service.apply_movement(OWNER, _take_milk(50)), context=outside
        )
        # The second eat is blocked on the first one's row lock, its amounts unread.
        await _waiting_on_a_lock(kitchen, 1)
    await asyncio.wait_for(second, 30)
    assert _milk_after_two_takes_of_50(kitchen) == (900, 2)
    assert await ledger_holds() == []


_HOLD = "select 1 from public.fridge_items where food_id = %s for update"


async def test_an_api_eat_waits_for_a_typescript_eat_that_took_the_row_first(
    kitchen: RealDb, tmp_path: Path
) -> None:
    await _api_step({"op": "add", "food": MILK, "amount": 1000, "unit": "ml"})
    step = {"op": "take", "food": MILK, "amount": 50, "unit": "ml"}
    with psycopg.connect(kitchen.owner_url) as blocker:
        # A third session holds the row, so both eats overlap: TypeScript reads,
        # then queues for the row first; the api's row lock queues behind it.
        blocker.execute(_HOLD, (MILK,))
        by_ts = asyncio.create_task(
            asyncio.to_thread(
                _ts_steps, (kitchen.owner_url, kitchen.app_url), tmp_path, [step]
            )
        )
        await _waiting_on_a_lock(kitchen, 1)
        by_api = asyncio.create_task(_api_step(step))
        await _waiting_on_a_lock(kitchen, 2)
        blocker.commit()
    assert await asyncio.wait_for(by_ts, 120) == ["ok"]
    assert await asyncio.wait_for(by_api, 30) == "ok"
    assert _milk_after_two_takes_of_50(kitchen) == (900, 2)
    assert await ledger_holds() == []


async def test_an_eat_and_a_bulk_delete_on_the_same_items_do_not_deadlock(
    kitchen: RealDb,
) -> None:
    """The eat draws from the older carton first and the delete lists the newer
    one first, but both lock in the one global order (by id), so neither holds
    one carton while it waits for the other. A third session holds the older
    carton until both writes queue, which forces the overlap every run."""
    older, newer = (
        "ffffffff-0000-4000-8000-0000000000a1",
        "00000000-0000-4000-8000-0000000000b2",
    )
    kitchen.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id, expires_on) values "
        "(%(older)s, %(h)s, %(f)s, 'food', 'Milk', 1000, 'ml', %(m)s, '2027-01-01'), "
        "(%(newer)s, %(h)s, %(f)s, 'food', 'Milk', 1000, 'ml', %(m)s, '2027-02-01')",
        {"older": older, "newer": newer, "h": HOUSEHOLD_ID, "f": FRIDGE, "m": MILK},
    )
    kitchen.execute(
        "insert into public.stock_movements (id, household_id, food_id, delta, unit, "
        "reason) values (gen_random_uuid(), %s, %s, 2000, 'ml', 'adjust')",
        (HOUSEHOLD_ID, MILK),
    )
    kitchen.execute("update public.household_members set agents_can_delete = true")
    with psycopg.connect(kitchen.owner_url) as blocker:
        blocker.execute(
            "select 1 from public.fridge_items where id = %s for update", (older,)
        )
        eat = asyncio.create_task(service.apply_movement(OWNER, _take_milk(10)))
        await _waiting_on_a_lock(kitchen, 1)
        delete = asyncio.create_task(
            call_tool(OWNER, "delete_fridge_items", {"ids": [newer, older]})
        )
        await _waiting_on_a_lock(kitchen, 2)
        blocker.commit()
    done = await asyncio.wait_for(
        asyncio.gather(eat, delete, return_exceptions=True), 30
    )
    assert not [r for r in done if isinstance(r, BaseException)], done
    deleted = done[1]
    assert isinstance(deleted, dict)
    assert deleted.get("isError") is not True, text(deleted)
    # The eat committed first (it held the newer carton's lock); the delete then
    # took out what was left of both.
    assert kitchen.rows(
        "select reason, delta::float8 from public.stock_movements "
        "order by created_at, delta"
    ) == [("adjust", 2000.0), ("eat", -10.0), ("adjust", -1000.0), ("adjust", -990.0)]
    assert kitchen.scalar("select count(*) from public.fridge_items") == 0
    assert await ledger_holds() == []


# ---- the one lock order: items, then place or store rows, then lines

_CARTON = "00000000-0000-4000-8000-0000000000c7"
_LINE = "00000000-0000-4000-8000-0d00000000e1"


def _carton_in(real: RealDb, location_id: str) -> None:
    real.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id) values (%s, %s, %s, 'food', 'Milk', "
        "1000, 'ml', %s)",
        (_CARTON, HOUSEHOLD_ID, location_id, MILK),
    )
    real.execute(
        "insert into public.stock_movements (id, household_id, food_id, delta, unit, "
        "reason, fridge_item_id) values (gen_random_uuid(), %s, %s, 1000, 'ml', "
        "'purchase', %s)",
        (HOUSEHOLD_ID, MILK, _CARTON),
    )
    real.execute("update public.household_members set agents_can_delete = true")


def _cartons(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select id::text, location_id::text, amount::float8 from public.fridge_items"
    )


def _movements(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select reason, delta::float8 from public.stock_movements order by created_at"
    )


async def test_a_place_deleted_while_an_item_moves_in_takes_it_out_through_the_ledger(
    kitchen: RealDb,
) -> None:
    """The api moves the carton into the Pantry and has not committed when the
    Pantry's delete starts. The delete locks the place row after the items it found
    there, and the move's foreign key holds that row, so it reads what is filed
    there again only after the move committed, and the carton leaves through the
    ledger, not the cascade."""
    _carton_in(kitchen, FRIDGE)
    outside = contextvars.copy_context()  # the delete runs its own transaction
    async with run(OWNER):
        await service.move_item(OWNER, HOUSEHOLD_ID, _CARTON, PANTRY)
        delete = asyncio.create_task(
            call_tool(OWNER, "delete_fridge_location", {"id": PANTRY}),
            context=outside,
        )
        await _waiting_on_a_lock(kitchen, 1)
    deleted = await asyncio.wait_for(delete, 30)
    assert deleted.get("isError") is not True, text(deleted)
    assert _cartons(kitchen) == []
    assert _movements(kitchen) == [("purchase", 1000.0), ("adjust", -1000.0)]
    assert await ledger_holds() == []


async def test_a_place_deleted_while_an_item_moves_out_keeps_that_item(
    kitchen: RealDb,
) -> None:
    """The api moves the carton out of the Pantry and has not committed when the
    Pantry's delete starts. The delete waits for the carton's row, reads it again
    and leaves it in the Fridge, where it now is."""
    _carton_in(kitchen, PANTRY)
    outside = contextvars.copy_context()
    async with run(OWNER):
        await service.move_item(OWNER, HOUSEHOLD_ID, _CARTON, FRIDGE)
        delete = asyncio.create_task(
            call_tool(OWNER, "delete_fridge_location", {"id": PANTRY}),
            context=outside,
        )
        await _waiting_on_a_lock(kitchen, 1)
    deleted = await asyncio.wait_for(delete, 30)
    assert deleted.get("isError") is not True, text(deleted)
    assert _cartons(kitchen) == [(_CARTON, FRIDGE, 1000.0)]
    assert _movements(kitchen) == [("purchase", 1000.0)]
    assert await ledger_holds() == []


def _milk_line(real: RealDb, *, checked: bool, source_item: str | None = None) -> None:
    real.execute(
        "insert into public.grocery_lines (id, household_id, store_id, section_id, "
        "kind, display_name, amount, unit, food_id, checked, source, "
        "source_fridge_item_id) values (%s, %s, %s, %s, 'food', 'Milk', 1, 'l', %s, "
        "%s, %s, %s)",
        (
            _LINE,
            HOUSEHOLD_ID,
            STORE,
            DAIRY,
            MILK,
            checked,
            "manual" if source_item is None else "notice",
            source_item,
        ),
    )
    real.execute("update public.household_members set agents_can_delete = true")


def _line_state(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select store_id::text, checked from public.grocery_lines where id = %s",
        (_LINE,),
    )


async def test_a_line_moved_while_it_is_ticked_keeps_the_tick(kitchen: RealDb) -> None:
    """The tick has not committed when the move starts: the move waits for the
    line's row and writes the line it reads after, so the tick stays."""
    _milk_line(kitchen, checked=False)
    outside = contextvars.copy_context()
    async with run(OWNER):
        await service.check_line(OWNER, HOUSEHOLD_ID, _LINE, True)
        move = asyncio.create_task(
            call_tool(
                OWNER,
                "move_grocery_lines",
                {"line_ids": [_LINE], "store_id": SECOND_STORE},
            ),
            context=outside,
        )
        await _waiting_on_a_lock(kitchen, 1)
    moved = await asyncio.wait_for(move, 30)
    assert moved.get("isError") is not True, text(moved)
    assert _line_state(kitchen) == [(SECOND_STORE, True)]


async def test_a_store_deleted_while_its_line_is_ticked_moves_the_ticked_line(
    kitchen: RealDb,
) -> None:
    """The same for a store's delete that moves its lines to another store."""
    _milk_line(kitchen, checked=False)
    outside = contextvars.copy_context()
    async with run(OWNER):
        await service.check_line(OWNER, HOUSEHOLD_ID, _LINE, True)
        delete = asyncio.create_task(
            call_tool(
                OWNER,
                "delete_store",
                {"id": STORE, "lines": "move", "move_to": SECOND_STORE},
            ),
            context=outside,
        )
        await _waiting_on_a_lock(kitchen, 1)
    deleted = await asyncio.wait_for(delete, 30)
    assert deleted.get("isError") is not True, text(deleted)
    assert _line_state(kitchen) == [(SECOND_STORE, True)]


async def test_a_put_away_and_eating_the_last_of_the_item_its_line_names_do_not_deadlock(
    kitchen: RealDb,
) -> None:
    """A notice line names the carton it came from. Eating the last of the carton
    deletes it, and the foreign key then clears the line's ``source_fridge_item_id``
    (a line lock after the item lock). Putting the line away locks the food's
    items before its lines, the same order, so the two queue instead of
    deadlocking. A third session holds the carton until both writes queue: the eat
    first, so it takes the carton before the put-away does."""
    _carton_in(kitchen, FRIDGE)
    _milk_line(kitchen, checked=True, source_item=_CARTON)
    with psycopg.connect(kitchen.owner_url) as blocker:
        blocker.execute(
            "select 1 from public.fridge_items where id = %s for update", (_CARTON,)
        )
        eat = asyncio.create_task(
            service.apply_movement(
                OWNER,
                service.MovementInput(
                    household_id=HOUSEHOLD_ID,
                    food_id=MILK,
                    delta=-1000,
                    unit="ml",
                    reason="eat",
                    fridge_item_id=_CARTON,
                    actor_user_id=OWNER_ID,
                ),
            )
        )
        await _waiting_on_a_lock(kitchen, 1)
        put = asyncio.create_task(
            call_tool(OWNER, "put_away_grocery_lines", {"line_ids": [_LINE]})
        )
        await _waiting_on_a_lock(kitchen, 2)
        blocker.commit()
    done = await asyncio.wait_for(asyncio.gather(eat, put, return_exceptions=True), 30)
    assert not [r for r in done if isinstance(r, BaseException)], done
    put_away = done[1]
    assert isinstance(put_away, dict)
    assert put_away.get("isError") is not True, text(put_away)
    assert _line_state(kitchen) == []
    assert kitchen.rows(
        "select location_id::text, amount::float8, unit from public.fridge_items"
    ) == [(FRIDGE, 1.0, "l")]
    assert await ledger_holds() == []


async def test_a_put_away_and_a_place_delete_do_not_deadlock(kitchen: RealDb) -> None:
    """The place's delete locks the carton filed there, then the place; a put-away
    locks the food's items, the carton among them, and takes the place's key-share
    lock only at its insert (TS's order). A third session holds the Pantry key-share
    until both writes queue, so the delete holds the carton and waits for the place
    while the put-away waits for the carton; neither holds what the other needs."""
    _carton_in(kitchen, PANTRY)
    _milk_line(kitchen, checked=True)
    with psycopg.connect(kitchen.owner_url) as blocker:
        blocker.execute(
            "select 1 from public.fridge_locations where id = %s for key share",
            (PANTRY,),
        )
        delete = asyncio.create_task(
            call_tool(OWNER, "delete_fridge_location", {"id": PANTRY})
        )
        await _waiting_on_a_lock(kitchen, 1)
        put = asyncio.create_task(
            call_tool(
                OWNER,
                "put_away_grocery_lines",
                {"line_ids": [_LINE], "location_id": FRIDGE},
            )
        )
        await _waiting_on_a_lock(kitchen, 2)
        blocker.commit()
    done = await asyncio.wait_for(
        asyncio.gather(delete, put, return_exceptions=True), 30
    )
    assert not [r for r in done if isinstance(r, BaseException)], done
    for answer in done:
        assert isinstance(answer, dict)
        assert answer.get("isError") is not True, text(answer)
    assert kitchen.rows(
        "select location_id::text, amount::float8, unit from public.fridge_items"
    ) == [(FRIDGE, 1.0, "l")]
    assert await ledger_holds() == []


async def test_a_line_move_takes_no_store_lock_before_its_lines(
    kitchen: RealDb,
) -> None:
    """A store reorder locks every store; a line move that key-shared stores before
    its line locks crossed it. The move waits for its line here, and every store can
    still be locked for update meanwhile: the store's key-share comes only with the
    line's update, as in TS."""
    _milk_line(kitchen, checked=False)
    with psycopg.connect(kitchen.owner_url) as blocker:
        blocker.execute(
            "select 1 from public.grocery_lines where id = %s for update", (_LINE,)
        )
        move = asyncio.create_task(
            call_tool(
                OWNER,
                "move_grocery_lines",
                {"line_ids": [_LINE], "store_id": SECOND_STORE},
            )
        )
        await _waiting_on_a_lock(kitchen, 1)
        with psycopg.connect(kitchen.owner_url) as reorder:
            reorder.execute("set lock_timeout = '1s'")
            reorder.execute("select 1 from public.grocery_stores for update")
            reorder.rollback()
        blocker.commit()
    moved = await asyncio.wait_for(move, 30)
    assert moved.get("isError") is not True, text(moved)
    assert _line_state(kitchen) == [(SECOND_STORE, False)]


async def test_a_store_reorder_locks_the_stores_in_id_order(kitchen: RealDb) -> None:
    """``write_store_order`` takes its locks in id order, the order every other store
    lock takes, whatever order a scan finds the rows in. The lowest id is rewritten
    and sorted last so a scan finds it last, and a third session holds it: the reorder
    then waits holding no store at all, so the highest id is still free."""
    ids = [
        r[0]
        for r in kitchen.rows(
            "select id::text from public.grocery_stores where household_id = %s",
            (HOUSEHOLD_ID,),
        )
    ]
    low, high = min(ids), max(ids)
    # Last for a table scan (the row rewritten) and for the (household, sort_order)
    # index alike.
    kitchen.execute(
        "update public.grocery_stores set sort_order = 0 where id = %s", (high,)
    )
    kitchen.execute(
        "update public.grocery_stores set sort_order = 1 where id = %s", (low,)
    )
    kitchen.execute("vacuum analyze public.grocery_stores")
    kitchen.execute("update public.household_members set agents_can_delete = true")
    with psycopg.connect(kitchen.owner_url) as blocker:
        blocker.execute(
            "select 1 from public.grocery_stores where id = %s for update", (low,)
        )
        reorder = asyncio.create_task(
            call_tool(OWNER, "reorder_stores", {"ordered_ids": sorted(ids)})
        )
        await _waiting_on_a_lock(kitchen, 1)
        with psycopg.connect(kitchen.owner_url) as other:
            other.execute(
                "select 1 from public.grocery_stores where id = %s for update nowait",
                (high,),
            )
            other.rollback()
        blocker.commit()
    reordered = await asyncio.wait_for(reorder, 30)
    assert reordered.get("isError") is not True, text(reordered)


async def test_clearing_ticked_lines_keeps_one_unticked_meanwhile(
    kitchen: RealDb,
) -> None:
    """The untick has not committed when the clear starts: the clear waits for the
    line's row, reads again and leaves the line, as it is no longer ticked."""
    _milk_line(kitchen, checked=True)
    outside = contextvars.copy_context()
    async with run(OWNER):
        await service.check_line(OWNER, HOUSEHOLD_ID, _LINE, False)
        clear = asyncio.create_task(
            call_tool(OWNER, "clear_checked_grocery_lines", {}), context=outside
        )
        await _waiting_on_a_lock(kitchen, 1)
    cleared = await asyncio.wait_for(clear, 30)
    assert cleared.get("isError") is not True, text(cleared)
    assert "Cleared 0 checked lines." in text(cleared)
    assert _line_state(kitchen) == [(STORE, False)]


async def test_the_rest_clear_keeps_a_line_unticked_meanwhile(kitchen: RealDb) -> None:
    _milk_line(kitchen, checked=True)
    outside = contextvars.copy_context()
    async with run(OWNER):
        await service.check_line(OWNER, HOUSEHOLD_ID, _LINE, False)
        clear = asyncio.create_task(
            service.clear_checked(OWNER, HOUSEHOLD_ID), context=outside
        )
        await _waiting_on_a_lock(kitchen, 1)
    assert await asyncio.wait_for(clear, 30) == 0
    assert _line_state(kitchen) == [(STORE, False)]


async def test_an_id_that_is_not_a_uuid_is_refused_as_typescript_refuses_it(
    kitchen: RealDb,
) -> None:
    """The tools take plain strings; an id Postgres would not take as a uuid names
    no row, so the lock skips it and the tool answers what TS answers, and the other
    lines of a put-away still go in."""
    _milk_line(kitchen, checked=True)
    put = await call_tool(OWNER, "put_away_grocery_lines", {"line_ids": [_LINE, "abc"]})
    assert put.get("isError") is not True, text(put)
    assert "Put away Milk." in text(put)
    assert "Unknown grocery line." in text(put)
    eat = await call_tool(OWNER, "eat_fridge_item", {"id": "abc"})
    assert eat.get("isError") is True
    assert text(eat) == "Error: Unknown fridge item."
    urn = await call_tool(
        OWNER,
        "add_fridge_item",
        {
            "location_id": f"urn:uuid:{FRIDGE}",
            "kind": "food",
            "name": "Milk",
            "food_id": MILK,
            "amount": 1,
            "unit": "ml",
        },
    )
    assert text(urn) == "Error: Unknown location."


@pytest.mark.xfail(strict=True, reason=_P19_RACE)
async def test_a_typescript_eat_racing_an_api_eat_loses_no_movement(
    kitchen: RealDb, tmp_path: Path
) -> None:
    await _api_step({"op": "add", "food": MILK, "amount": 1000, "unit": "ml"})
    step = {"op": "take", "food": MILK, "amount": 50, "unit": "ml"}
    async with run(OWNER) as tx:
        await service.apply_movement_in(tx, _take_milk(50))
        # TypeScript reads 1000 ml (the api has not committed), then waits for the
        # row the api holds, and writes its stale 950 ml after the api commits.
        by_ts = asyncio.create_task(
            asyncio.to_thread(
                _ts_steps, (kitchen.owner_url, kitchen.app_url), tmp_path, [step]
            )
        )
        await _waiting_on_a_lock(kitchen, 1)
    assert await asyncio.wait_for(by_ts, 120) == ["ok"]
    assert _milk_after_two_takes_of_50(kitchen) == (900, 2)
    assert await ledger_holds() == []


# ---- an add into a place or store deleted meanwhile


async def _add_while_deleted(
    kitchen: RealDb,
    deletes: list[tuple[LiteralString, str]],
    tool: str,
    args: dict[str, Any],
) -> tuple[str, str]:
    """``tool``'s answer while another session's uncommitted ``deletes`` hold the
    place or store it files into (committed once the add waits on them), then its
    answer to the same add made afterwards."""
    with psycopg.connect(kitchen.owner_url) as blocker:
        for query, row_id in deletes:
            blocker.execute(query, (row_id,))
        racing = asyncio.create_task(call_tool(OWNER, tool, args))
        await _waiting_on_a_lock(kitchen, 1)
        blocker.commit()
    during = await asyncio.wait_for(racing, 30)
    after = await call_tool(OWNER, tool, args)
    return text(during), text(after)


async def test_an_item_added_to_a_place_deleted_meanwhile_answers_as_after(
    kitchen: RealDb,
) -> None:
    """The add read the place before the delete committed; it waits for the place's
    row and is refused as an add to a place already gone is, not with the foreign
    key's error (a 500 on the web)."""
    during, after = await _add_while_deleted(
        kitchen,
        [("delete from public.fridge_locations where id = %s", PANTRY)],
        "add_fridge_item",
        {
            "location_id": PANTRY,
            "kind": "food",
            "food_id": MILK,
            "amount": 250,
            "unit": "ml",
        },
    )
    assert after == "Error: Unknown location."
    assert during == after
    assert kitchen.scalar("select count(*) from public.fridge_items") == 0
    assert kitchen.scalar("select count(*) from public.stock_movements") == 0
    assert await ledger_holds() == []


async def test_a_line_added_to_a_store_deleted_meanwhile_answers_as_after(
    kitchen: RealDb,
) -> None:
    during, after = await _add_while_deleted(
        kitchen,
        [
            ("delete from public.grocery_sections where store_id = %s", SECOND_STORE),
            ("delete from public.grocery_stores where id = %s", SECOND_STORE),
        ],
        "add_grocery_line",
        {
            "kind": "food",
            "food_id": MILK,
            "store_id": SECOND_STORE,
            "amount": 1,
            "unit": "l",
        },
    )
    assert after == "Error: Unknown store."
    assert during == after
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0


# ---- an undo and a food merge take the same lock order (2026-12-03 amendment)


async def _record_put_away_rows(kitchen: RealDb) -> str:
    """An agent action that added the carton and its checked line (as an agent's
    add would): undoing it removes both. Its undo replays the line before the
    carton (children first), so a lock taken on reaching each row would hold the
    line while it waits for the carton."""
    _carton_in(kitchen, FRIDGE)
    _milk_line(kitchen, checked=True)

    async def write(
        rec: SnapshotRecorder, _household_id: str, _notify: Notify
    ) -> DestructiveWrite[None]:
        rec.inserted("fridge_items", [_CARTON])
        rec.inserted("grocery_lines", [_LINE])
        return DestructiveWrite(value=None, summary="Added Milk")

    done = await run_destructive(ToolCaller(OWNER), "delete_grocery_line", write)
    assert isinstance(done, Done)
    return str(kitchen.scalar("select id::text from public.agent_actions"))


async def test_an_undo_and_a_put_away_of_the_same_rows_do_not_deadlock(
    kitchen: RealDb,
) -> None:
    """The put-away locks the milk's items, then its line; the undo locks every
    kitchen row it writes up front in the same order (items, places or stores,
    lines), so it never holds the line while it waits for the carton. A third
    session holds the carton until both queue: the put-away first."""
    action_id = await _record_put_away_rows(kitchen)
    outside = contextvars.copy_context()  # the undo runs its own transaction
    with psycopg.connect(kitchen.owner_url) as blocker:
        blocker.execute(
            "select 1 from public.fridge_items where id = %s for update", (_CARTON,)
        )
        put = asyncio.create_task(
            call_tool(OWNER, "put_away_grocery_lines", {"line_ids": [_LINE]})
        )
        await _waiting_on_a_lock(kitchen, 1)
        undo = asyncio.create_task(
            undo_agent_action(HOUSEHOLD_ID, OWNER_ID, action_id), context=outside
        )
        await _waiting_on_a_lock(kitchen, 2)
        blocker.commit()
    done = await asyncio.wait_for(asyncio.gather(put, undo, return_exceptions=True), 30)
    assert not [r for r in done if isinstance(r, BaseException)], done
    put_away, undone = done
    assert isinstance(put_away, dict)
    assert put_away.get("isError") is not True, text(put_away)
    # The put-away went first and changed the carton, so the undo refuses it whole.
    assert isinstance(undone, UndoResult)
    assert undone.status == "conflict", undone
    assert _line_state(kitchen) == []
    assert await ledger_holds() == []


async def _merge_foods(keep_id: str, drop_id: str) -> dict[str, Any]:
    mcp = FastMCP("foods")
    foods_tools.register(mcp)
    found = await mcp.get_tool("merge_foods")
    assert isinstance(found, RecordedTool)
    with _as(OWNER):
        answered = await found.run({"keep_id": keep_id, "drop_id": drop_id})
    return (
        cast("SentAsRecorded", answered)
        .to_mcp_result()
        .model_dump(mode="json", by_alias=True, exclude_none=True)
    )


async def test_a_food_merge_and_a_put_away_of_the_same_rows_do_not_deadlock(
    kitchen: RealDb,
) -> None:
    """Two cartons of milk: ``older`` is stored first and sorts last. The merge's
    repoint updates them in the order they are stored; the put-away locks them by
    id. A merge that locked in its own scan order would hold ``older`` and wait
    for ``newer`` while the put-away held ``newer`` and waited for ``older``. Two
    sessions hold one carton each until both writes queue, then let the put-away
    take ``newer`` before ``older`` comes free."""
    older, newer = (
        "ffffffff-0000-4000-8000-0000000000a1",
        "00000000-0000-4000-8000-0000000000b2",
    )
    for item_id in (older, newer):
        kitchen.execute(
            "insert into public.fridge_items (id, household_id, location_id, kind, "
            "display_name, amount, unit, food_id) values "
            "(%s, %s, %s, 'food', 'Milk', 1000, 'ml', %s)",
            (item_id, HOUSEHOLD_ID, FRIDGE, MILK),
        )
    kitchen.execute(
        "insert into public.stock_movements (id, household_id, food_id, delta, unit, "
        "reason) values (gen_random_uuid(), %s, %s, 2000, 'ml', 'adjust')",
        (HOUSEHOLD_ID, MILK),
    )
    _milk_line(kitchen, checked=True)
    hold = "select 1 from public.fridge_items where id = %s for update"
    with (
        psycopg.connect(kitchen.owner_url) as hold_older,
        psycopg.connect(kitchen.owner_url) as hold_newer,
    ):
        hold_older.execute(hold, (older,))
        hold_newer.execute(hold, (newer,))
        put = asyncio.create_task(
            call_tool(OWNER, "put_away_grocery_lines", {"line_ids": [_LINE]})
        )
        await _waiting_on_a_lock(kitchen, 1)
        merge = asyncio.create_task(_merge_foods(FLOUR, MILK))
        await _waiting_on_a_lock(kitchen, 2)
        hold_newer.commit()
        # The put-away now holds ``newer`` and waits for ``older``.
        await _blocked_by(kitchen, hold_older, 1)
        hold_older.commit()
    done = await asyncio.wait_for(
        asyncio.gather(put, merge, return_exceptions=True), 30
    )
    assert not [r for r in done if isinstance(r, BaseException)], done
    for answer in done:
        assert isinstance(answer, dict)
        assert answer.get("isError") is not True, text(answer)
    # Both ran: the put-away first, then the merge repointed every milk row.
    assert (
        kitchen.scalar(
            "select count(*) from public.fridge_items where food_id = %s", (MILK,)
        )
        == 0
    )
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0


async def _blocked_by(
    real: RealDb, holder: psycopg.Connection[Any], count: int
) -> None:
    """Returns once ``count`` sessions wait on a lock ``holder`` holds, and none
    waits on a session that has finished."""
    pid = holder.info.backend_pid
    for _ in range(600):
        waiting = real.scalar(
            "select count(*) from pg_stat_activity where datname = current_database() "
            "and wait_event_type = 'Lock' and %s = any(pg_blocking_pids(pid))",
            (pid,),
        )
        if waiting >= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"fewer than {count} sessions waited on {pid}")
