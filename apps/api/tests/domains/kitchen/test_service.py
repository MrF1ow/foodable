"""kitchen/service.py: the fridge, the stock ledger, put-away and eat.

The ledger is data integrity: every change to ``fridge_items`` writes its
``stock_movements`` row, so a food's items add up to its movements
(``ledger_matches_stock``). These tests drive the api through its tools and its
service, on the real schema, and hold it to TypeScript's own writes on a twin
database.
"""

import asyncio
import contextvars
import dataclasses
import random
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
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
from foodable_api.domains.foods.service import Food, effective_food
from foodable_api.domains.kitchen import repository as repo
from foodable_api.domains.kitchen import service
from tests.core.conftest import HOUSEHOLD_ID, OWNER_ID, RealDb
from tests.domains.household.conftest import _as  # pyright: ignore[reportPrivateUsage]
from tests.domains.kitchen.conftest import (
    DAIRY,
    EGGS,
    FLOUR,
    FOREIGN_FOOD,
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
    from first. The api locks both by id (the newer first), and plans after the
    locks, so the draw order is the one the Bun app had."""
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
# an api write waits for any other api write.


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


async def test_an_agent_s_note_edit_keeps_the_amount_raised_while_it_waited(
    kitchen: RealDb,
) -> None:
    """The agent's edit locks the line before it reads it, as a person's edit does.
    The line is held while the agent changes only its note; the amount is raised and
    committed meanwhile. The edit then reads the raised amount, so the note and the
    new amount are both there, not the old amount written back."""
    _milk_line(kitchen, checked=False)
    with psycopg.connect(kitchen.owner_url) as holder:
        holder.execute(
            "select 1 from public.grocery_lines where id = %s for update", (_LINE,)
        )
        edit = asyncio.create_task(
            call_tool(
                OWNER, "update_grocery_line", {"id": _LINE, "note": "from the agent"}
            )
        )
        await _waiting_on_a_lock(kitchen, 1)
        holder.execute(
            "update public.grocery_lines set amount = 3 where id = %s", (_LINE,)
        )
        holder.commit()
    done = await asyncio.wait_for(edit, 30)
    assert done.get("isError") is not True, text(done)
    assert kitchen.rows(
        "select amount::float8, note from public.grocery_lines where id = %s", (_LINE,)
    ) == [(3.0, "from the agent")]


async def test_an_agent_s_edit_of_a_line_that_is_gone_still_says_so(
    kitchen: RealDb,
) -> None:
    kitchen.execute("update public.household_members set agents_can_delete = true")
    done = await call_tool(
        OWNER, "update_grocery_line", {"id": _LINE, "note": "from the agent"}
    )
    assert "No grocery line found" in text(done)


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


# ---- an undo and a food merge take the same lock order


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


# ---- d3bb0311's ``domain/settings.test.ts``: a new store's sections, and a name
# taken in any case


async def test_creating_a_store_seeds_the_default_sections_with_other_last(
    kitchen: RealDb,
) -> None:
    store, sections = await service.create_store(OWNER, HOUSEHOLD_ID, "Safeway", None)
    assert store.name == "Safeway"
    assert [s.name for s in sections] == list(service.DEFAULT_STORE_SECTIONS)
    assert [s.name for s in sections if s.is_other] == ["Other"]


async def test_creating_a_store_refuses_a_name_another_store_has_in_any_case(
    kitchen: RealDb,
) -> None:
    await service.create_store(OWNER, HOUSEHOLD_ID, "Costco", None)
    for taken in ("Costco", "costco", "  COSTCO "):
        with pytest.raises(
            service.KitchenInputError, match=r"^That store already exists\.$"
        ):
            await service.create_store(OWNER, HOUSEHOLD_ID, taken, None)
    assert (
        kitchen.scalar(
            "select count(*) from public.grocery_stores where lower(name) = 'costco'"
        )
        == 1
    )


async def test_a_section_rename_is_stored_and_never_onto_another_section(
    kitchen: RealDb,
) -> None:
    store, sections = await service.create_store(OWNER, HOUSEHOLD_ID, "Safeway", None)
    produce = next(s for s in sections if s.name == "Produce")
    renamed = await service.edit_store_section(
        OWNER, HOUSEHOLD_ID, store.id, produce.id, name="Household goods", hidden=None
    )
    assert renamed.name == "Household goods"
    names = [
        r[0]
        for r in kitchen.rows(
            "select name from public.grocery_sections where store_id = %s", (store.id,)
        )
    ]
    assert "Household goods" in names
    assert "Household" in names
    with pytest.raises(service.KitchenInputError, match="already exists"):
        await service.edit_store_section(
            OWNER, HOUSEHOLD_ID, store.id, produce.id, name="Household", hidden=None
        )


# ---- d3bb0311's ``domain/row-mappers.test.ts``: rows name their food by food_id alone
# and a write sends back only the columns the table has

_FOOD_ID = "11111111-1111-4111-8111-111111111111"
_ROW_COLUMNS = {
    "id",
    "household_id",
    "kind",
    "display_name",
    "amount",
    "unit",
    "food_id",
}


def test_a_fridge_row_round_trips_through_food_id_alone() -> None:
    item = service.item_from_row(
        {
            "id": "i1",
            "household_id": "h1",
            "location_id": "l1",
            "kind": "supply",
            "display_name": "Foil",
            "amount": 2,
            "unit": "each",
            "food_id": _FOOD_ID,
        }
    )
    assert (item.food_id, item.kind) == (_FOOD_ID, "supply")
    row = service.item_to_row(item)
    assert row["food_id"] == _FOOD_ID
    assert set(row) == _ROW_COLUMNS | {
        "location_id",
        "purchased_on",
        "opened_on",
        "expires_on",
    }


def _grocery_row(**over: Any) -> dict[str, Any]:
    return {
        "id": "g1",
        "household_id": "h1",
        "store_id": "s1",
        "section_id": "sec1",
        "kind": "food",
        "display_name": "Lentils",
        "amount": 300,
        "unit": "g",
        "checked": False,
        "food_id": _FOOD_ID,
        **over,
    }


def test_a_grocery_row_round_trips_through_food_id_alone() -> None:
    line = service.line_from_row(
        _grocery_row(source="recipe", source_fridge_item_id="fridge-1", note=None)
    )
    assert (line.food_id, line.source, line.source_fridge_item_id, line.note) == (
        _FOOD_ID,
        "recipe",
        "fridge-1",
        None,
    )
    row = service.line_to_row(line)
    assert (row["food_id"], row["source"], row["source_fridge_item_id"]) == (
        _FOOD_ID,
        "recipe",
        "fridge-1",
    )
    assert set(row) == _ROW_COLUMNS | {
        "store_id",
        "section_id",
        "checked",
        "source",
        "source_fridge_item_id",
        "note",
    }


def test_a_grocery_row_with_no_source_is_manual() -> None:
    line = service.line_from_row(_grocery_row())
    assert (line.source, line.source_fridge_item_id) == ("manual", None)


@pytest.mark.parametrize("source", ["imported", ""])
def test_a_grocery_row_with_an_unknown_or_empty_source_is_refused(source: str) -> None:
    with pytest.raises(ValueError, match="Invalid grocery line source"):
        service.line_from_row(_grocery_row(source=source))


# ----------------------------------------------------------------------------
# d3bb0311's ``domain/grocery.test.ts`` (which ran on the memory stores): where
# a line goes (store, amount, section), its source, the tick, the clear, the add
# from the fridge and the restock reuse. ``shop`` is a household whose one store,
# Safeway, has the default aisles.
# ----------------------------------------------------------------------------


@dataclass
class Shop:
    real: RealDb
    store: service.Store
    sections: list[service.Section]

    def section(self, name: str) -> str:
        return next(s.id for s in self.sections if s.name == name)

    def other(self) -> str:
        return next(s.id for s in self.sections if s.is_other)

    def section_name(self, section_id: str) -> str:
        return next(s.name for s in self.sections if s.id == section_id)


@pytest.fixture
async def shop(real_db: RealDb) -> Shop:
    from tests.core.conftest import seed_household

    seed_household(real_db)
    store, sections = await service.create_store(OWNER, HOUSEHOLD_ID, "Safeway", None)
    return Shop(real_db, store, sections)


async def _food(name: str, kind: str = "food", **over: Any) -> Food:
    from foodable_api.domains.foods import service as foods
    from foodable_api.domains.foods.repository import FoodsStore

    async with run(OWNER) as tx:
        return await foods.insert_food(
            FoodsStore(tx), foods.new_food(HOUSEHOLD_ID, cast(Any, kind), name, **over)
        )


async def _set_food(food_id: str, **cols: Any) -> None:
    sets = ", ".join(f"{k} = %s" for k in cols)
    async with run(OWNER) as tx:
        await tx.execute(
            cast(LiteralString, f"update public.foods set {sets} where id = %s"),  # noqa: S608
            (*cols.values(), food_id),
        )


async def _add(**kw: Any) -> service.Added:
    kw.setdefault("kind", "food")
    return await service.add_line(OWNER, HOUSEHOLD_ID, **kw)


def _food_names(real: RealDb) -> list[str]:
    return [str(r[0]) for r in real.rows("select name from public.foods order by name")]


def _line_count(real: RealDb) -> int:
    return int(real.scalar("select count(*) from public.grocery_lines"))


def _pick_line(line_id: str, store_id: str, food_id: str) -> service.Line:
    return service.line_from_row(
        {
            "id": line_id,
            "household_id": HOUSEHOLD_ID,
            "store_id": store_id,
            "section_id": "s",
            "kind": "food",
            "display_name": "Milk",
            "amount": 1,
            "unit": "each",
            "food_id": food_id,
            "checked": False,
        }
    )


_AB = [
    service.Store("a", HOUSEHOLD_ID, "A", 0),
    service.Store("b", HOUSEHOLD_ID, "B", 1),
]


def _pick_store(**kw: Any) -> tuple[str, str]:
    args: dict[str, Any] = {
        "usual_store_id": None,
        "stores": _AB,
        "lines": [],
        "food_id": None,
        "family_by_id": {},
        "prefs": service.Prefs(),
        **kw,
    }
    return service.pick_store(**args)


def test_the_store_is_the_usual_then_one_listing_the_food_then_the_first() -> None:
    assert _pick_store(usual_store_id="b") == ("b", "usual")
    listed = [_pick_line("l1", "a", "food-plain")]
    assert _pick_store(usual_store_id="costco", lines=listed, food_id="food-plain") == (
        "a",
        "list",
    )
    assert _pick_store() == ("a", "default")
    # A usual store that is gone falls through.
    assert _pick_store(usual_store_id="gone") == ("a", "default")


async def test_a_chosen_store_beats_the_food_s_usual_store(shop: Shop) -> None:
    costco, _ = await service.create_store(OWNER, HOUSEHOLD_ID, "Costco", None)
    eggs = await _food("Eggs", usual_store_id=costco.id)
    added = await _add(food_id=eggs.id, store_id=shop.store.id)
    assert (added.line.store_id, added.store_reason) == (shop.store.id, "chosen")


def test_the_store_listing_a_product_is_picked_for_its_plain_food() -> None:
    family = {"food-kirkland": "food-eggs", "food-eggs": "food-eggs"}
    listed = [_pick_line("l1", "b", "food-kirkland")]
    assert _pick_store(lines=listed, food_id="food-eggs", family_by_id=family) == (
        "b",
        "list",
    )


def test_with_no_stores_the_pick_asks_for_a_store_first() -> None:
    with pytest.raises(service.KitchenInputError, match=r"^Add a store first\.$"):
        _pick_store(stores=[])


def _pick_amount(default_unit: str = "g", **kw: Any) -> tuple[float, str, str]:
    args: dict[str, Any] = {"amount": None, "unit": None, "usual": None, **kw}
    return service.pick_amount(default_unit=default_unit, **args)


def test_the_amount_is_the_chosen_one_then_the_usual_then_one() -> None:
    from foodable_api.domains.foods.service import UsualAmount

    twelve, six = UsualAmount(12, "each"), UsualAmount(6, "each")
    assert _pick_amount(amount=3, unit="lb", usual=twelve) == (3, "lb", "chosen")
    assert _pick_amount(usual=six) == (6, "each", "usual")
    assert _pick_amount(usual=six, unit="each") == (6, "each", "usual")
    assert _pick_amount(usual=six, unit="g") == (1, "g", "default")


@pytest.mark.parametrize(
    ("default_unit", "unit", "amount", "picked"),
    [
        ("g", None, None, (1, "each")),
        ("ml", None, None, (1, "each")),
        ("", None, None, (1, "each")),
        ("each", None, None, (1, "each")),
        ("lb", None, None, (1, "lb")),
        ("cup", None, None, (1, "cup")),
        ("each", "g", None, (1, "g")),
        ("g", None, 3, (3, "g")),
    ],
)
def test_an_amount_nobody_gave_is_never_1_g_or_1_ml(
    default_unit: str, unit: str | None, amount: float | None, picked: tuple[float, str]
) -> None:
    got = _pick_amount(default_unit, unit=unit, amount=amount)
    assert (got[0], got[1]) == picked


async def test_a_restock_add_for_a_food_with_no_usual_amount_lists_1_each(
    shop: Shop,
) -> None:
    spinach = await _food("Spinach")
    assert spinach.default_unit == "g"
    added = await _add(food_id=spinach.id, store_id=shop.store.id, source="restock")
    assert (added.line.amount, added.line.unit) == (1, "each")


async def test_an_add_by_id_picks_the_usual_store_and_amount_through_the_usual_product(
    shop: Shop,
) -> None:
    costco, costco_sections = await service.create_store(
        OWNER, HOUSEHOLD_ID, "Costco", None
    )
    plain = await _food("Eggs", usual_store_id=costco.id)
    await _set_food(plain.id, usual_amount=12, usual_unit="each")
    product = await _food("Kirkland Eggs", generic_food_id=plain.id)
    await _set_food(plain.id, usual_product_id=product.id)
    added = await _add(food_id=plain.id)
    assert added.line.store_id == costco.id
    assert (added.line.amount, added.line.unit) == (12, "each")
    assert (added.store_reason, added.amount_reason) == ("usual", "usual")
    assert added.line.section_id in {s.id for s in costco_sections}


async def test_lines_with_no_source_are_manual_with_no_fridge_item(shop: Shop) -> None:
    rye = await _food("Rye")
    by_id = await _add(
        food_id=rye.id, store_id=shop.store.id, section_id=shop.section("Dairy"),
        amount=1, unit="loaf",
    )  # fmt: skip
    manual = await _add(
        name="Quinoa", store_id=shop.store.id, section_id=shop.section("Dairy"),
        amount=500, unit="g",
    )  # fmt: skip
    for line in (by_id.line, manual.line):
        assert (line.source, line.source_fridge_item_id) == ("manual", None)


async def _shelf_item(real: RealDb, name: str, household_id: str = HOUSEHOLD_ID) -> str:
    place = str(uuid.uuid4())
    item = str(uuid.uuid4())
    food = await _food(name) if household_id == HOUSEHOLD_ID else None
    real.execute(
        "insert into public.fridge_locations (id, household_id, name, sort_order) "
        "values (%s, %s, %s, 0)",
        (place, household_id, f"Shelf {place[:4]}"),
    )
    food_id = food.id if food else FOREIGN_FOOD
    real.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id) values (%s, %s, %s, 'food', %s, 2, 'kg', %s)",
        (item, household_id, place, name, food_id),
    )
    return item


async def test_a_fridge_item_is_named_only_on_a_restock_or_notice_line_of_this_household(
    shop: Shop,
) -> None:
    item = await _shelf_item(shop.real, "Probe Food")
    dairy = shop.section("Dairy")
    for source in ("manual", "recipe"):
        with pytest.raises(service.KitchenInputError, match="restock or notice line"):
            await _add(
                name="Reject Name B", store_id=shop.store.id, section_id=dairy,
                source=source, source_fridge_item_id=item,
            )  # fmt: skip
    with pytest.raises(service.KitchenInputError, match=r"^Unknown fridge item\.$"):
        await _add(
            name="Reject Name A", store_id=shop.store.id, section_id=dairy,
            source="restock", source_fridge_item_id="00000000-0000-0000-0000-00000000dead",
        )  # fmt: skip
    assert "Reject Name A" not in _food_names(shop.real)
    assert "Reject Name B" not in _food_names(shop.real)
    ok = await _add(
        name="Probe Food", store_id=shop.store.id, section_id=dairy, amount=1,
        unit="kg", source="restock", source_fridge_item_id=item,
    )  # fmt: skip
    assert (ok.line.source, ok.line.source_fridge_item_id) == ("restock", item)


async def test_another_household_s_fridge_item_is_unknown(shop: Shop) -> None:
    from tests.core.conftest import OTHER_HOUSEHOLD_ID

    shop.real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "values (%s, %s, 'food', 'X', 'x')",
        (FOREIGN_FOOD, OTHER_HOUSEHOLD_ID),
    )
    theirs = await _shelf_item(shop.real, "Other", OTHER_HOUSEHOLD_ID)
    with pytest.raises(service.KitchenInputError, match=r"^Unknown fridge item\.$"):
        await _add(
            name="Reject Name C", store_id=shop.store.id, source="restock",
            source_fridge_item_id=theirs,
        )  # fmt: skip
    assert "Reject Name C" not in _food_names(shop.real)


async def test_restock_and_notice_lines_keep_their_fridge_item(shop: Shop) -> None:
    item = await _shelf_item(shop.real, "Stocked")
    stocked = next(
        str(r[0])
        for r in shop.real.rows("select id from public.foods where name = 'Stocked'")
    )
    dairy = shop.section("Dairy")
    restock = await _add(
        food_id=stocked, store_id=shop.store.id, section_id=dairy, amount=1,
        unit="kg", source="restock", source_fridge_item_id=item,
    )  # fmt: skip
    notice = await _add(
        name="Stocked", store_id=shop.store.id, section_id=dairy, amount=0.5,
        unit="kg", source="notice", source_fridge_item_id=item,
    )  # fmt: skip
    assert (restock.line.source, restock.line.source_fridge_item_id) == (
        "restock",
        item,
    )
    assert (notice.line.source, notice.line.source_fridge_item_id) == ("notice", item)


async def test_a_scanned_line_is_listed_unticked_under_the_chosen_section(
    shop: Shop,
) -> None:
    from foodable_api.domains.foods.repository import FoodsStore

    cheese = await _food("Good Culture Cottage Cheese", default_unit="g")
    async with run(OWNER) as tx:
        await FoodsStore(tx).set_barcode(HOUSEHOLD_ID, "070852010016", cheese.id)
    added = await _add(
        barcode="070852010016", store_id=shop.store.id, section_id=shop.section("Dairy"),
        amount=1360.8,
    )  # fmt: skip
    line = added.line
    assert (line.display_name, line.checked, line.food_id) == (
        "Good Culture Cottage Cheese",
        False,
        cheese.id,
    )
    assert (line.amount, line.unit) == (1360.8, "g")
    rows = shop.real.rows("select section_id::text from public.grocery_lines")
    assert rows == [(shop.section("Dairy"),)]


async def test_a_ticked_line_stays_on_the_list_and_nothing_goes_in_the_fridge(
    shop: Shop,
) -> None:
    foil = await _add(
        kind="supply", name="Foil", store_id=shop.store.id, amount=1, unit="roll"
    )
    ticked = await service.check_line(OWNER, HOUSEHOLD_ID, foil.line.id, True)
    assert ticked is not None
    assert ticked.checked
    assert shop.real.rows("select checked from public.grocery_lines") == [(True,)]
    assert shop.real.scalar("select count(*) from public.fridge_items") == 0


async def test_clearing_takes_off_only_the_ticked_lines(shop: Shop) -> None:
    keep = await _add(
        kind="supply", name="Wipes", store_id=shop.store.id, amount=1, unit="pack"
    )
    drop = await _add(
        kind="supply", name="Foil", store_id=shop.store.id, amount=1, unit="roll"
    )
    await service.check_line(OWNER, HOUSEHOLD_ID, drop.line.id, True)
    assert await service.clear_checked(OWNER, HOUSEHOLD_ID) == 1
    left = shop.real.rows("select id::text from public.grocery_lines")
    assert left == [(keep.line.id,)]


async def test_an_unknown_section_files_the_line_under_other(shop: Shop) -> None:
    async with run(OWNER) as tx:
        assert await service.resolve_section_id(tx, shop.store.id, "") == shop.other()
    added = await _add(name="Zorblax", store_id=shop.store.id, amount=1)
    assert added.line.section_id == shop.other()


@pytest.mark.parametrize(
    ("name", "aisle"),
    [
        ("Butter", "Dairy"),
        ("Eggs", "Dairy"),
        ("All-purpose flour", "Pantry"),
        ("Peanut butter", "Pantry"),
        ("Ripe bananas", "Produce"),
        ("Chicken broth", "Pantry"),
        ("Chicken thighs", "Meat & seafood"),
        ("Frozen peas", "Frozen"),
        ("Ice cream", "Frozen"),
    ],
)
async def test_a_line_with_no_section_lands_in_the_aisle_its_name_suggests(
    shop: Shop, name: str, aisle: str
) -> None:
    added = await _add(name=name, store_id=shop.store.id, amount=1)
    assert shop.section_name(added.line.section_id) == aisle


async def test_a_supply_with_no_section_lands_in_household(shop: Shop) -> None:
    added = await _add(
        kind="supply", name="Batteries", store_id=shop.store.id, amount=4, unit="each"
    )
    assert shop.section_name(added.line.section_id) == "Household"


async def test_a_food_already_listed_keeps_its_aisle_here_and_at_another_store(
    shop: Shop,
) -> None:
    bakery = shop.section("Bakery")
    first = await _add(
        name="Zorblax", store_id=shop.store.id, section_id=bakery, amount=1
    )
    assert first.line.section_id == bakery
    again = await _add(name="zorblax", store_id=shop.store.id, amount=2)
    assert again.line.section_id == bakery
    costco, sections = await service.create_store(OWNER, HOUSEHOLD_ID, "Costco", None)
    there = await _add(name="Zorblax", store_id=costco.id, amount=1)
    assert there.line.section_id == next(s.id for s in sections if s.name == "Bakery")


async def test_a_hidden_section_is_never_suggested(shop: Shop) -> None:
    shop.real.execute(
        "update public.grocery_sections set hidden = true where id = %s",
        (shop.section("Dairy"),),
    )
    added = await _add(name="Butter", store_id=shop.store.id, amount=1)
    assert added.line.section_id == shop.other()


def test_matching_fridge_stock_tags_the_line_already_have() -> None:
    from foodable_api.domains.recipes import service as recipes

    item = service.Item(
        id="i1",
        household_id=HOUSEHOLD_ID,
        location_id="l",
        kind="food",
        display_name="Good Culture Cottage Cheese",
        amount=1360.8,
        unit="g",
        food_id="cheese",
    )
    tag = recipes.already_have_tag(recipes.Quantity(1360.8, "g"), "cheese", [item], {})
    assert tag is not None
    assert tag.cover == "full"


def _peanut(name: str, user_id: str | None = None) -> service.AllergenMember:
    return service.AllergenMember(name, user_id, [("peanut", None)])


def test_the_allergen_warning_names_every_member_it_blocks_for() -> None:
    members = [_peanut("Bob", "bob"), _peanut("Ann", "ann")]
    assert service.allergen_warning("Peanut Snack", members, ["peanut"]) == (
        "Contains peanut — Bob, Ann."
    )


def test_the_allergen_warning_reads_the_catalog_s_allergens_before_the_name() -> None:
    bob = [_peanut("Bob")]
    by_name = service.allergen_warning("Peanut Butter", bob, None)
    assert by_name is not None
    assert "peanut" in by_name.lower()
    assert service.match_allergens("Skippy", bob, ["peanut"]) not in (None, "unknown")
    assert service.allergen_warning("Peanut Butter", bob, []) is None
    assert service.allergen_warning("Apples", bob, None) == "unknown allergen data"


async def test_an_add_by_id_with_a_store_and_amount_keeps_them(shop: Shop) -> None:
    eggs = await _food("Eggs", default_unit="each")
    dairy = shop.section("Dairy")
    added = await _add(
        food_id=eggs.id,
        store_id=shop.store.id,
        section_id=dairy,
        amount=12,
        unit="each",
    )
    line = added.line
    assert (line.store_id, line.section_id, line.amount, line.unit) == (
        shop.store.id,
        dairy,
        12,
        "each",
    )
    assert (line.food_id, line.display_name) == (eggs.id, "Eggs")


@pytest.mark.parametrize("amount", [0, float("nan")])
async def test_a_bad_amount_creates_no_food(shop: Shop, amount: float) -> None:
    before = _food_names(shop.real)
    with pytest.raises(
        service.KitchenInputError, match=r"^Enter an amount greater than zero\.$"
    ):
        await _add(name="Soap", store_id=shop.store.id, amount=amount)
    assert _food_names(shop.real) == before


async def test_a_blank_store_id_is_an_unknown_store(shop: Shop) -> None:
    with pytest.raises(service.KitchenInputError, match=r"^Unknown store\.$"):
        await _add(kind="supply", name="Foil", store_id="   ", amount=1, unit="roll")


async def test_a_supply_with_no_amount_or_unit_and_no_usual_asks_for_a_unit(
    shop: Shop,
) -> None:
    with pytest.raises(service.KitchenInputError, match=r"^Enter a unit\.$"):
        await _add(kind="supply", name="Sponges", store_id=shop.store.id)
    assert _food_names(shop.real) == []
    assert _line_count(shop.real) == 0


async def test_a_supply_with_no_amount_or_unit_takes_its_usual_pair(shop: Shop) -> None:
    foil = await _food("Foil", "supply")
    await _set_food(foil.id, usual_amount=2, usual_unit="each")
    added = await _add(kind="supply", name="foil", store_id=shop.store.id)
    assert added.line.food_id == foil.id
    assert (added.line.amount, added.line.unit) == (2, "each")
    assert _food_names(shop.real) == ["Foil"]


async def test_a_household_with_no_stores_creates_no_food_for_a_line(
    real_db: RealDb,
) -> None:
    from tests.core.conftest import seed_household

    seed_household(real_db)
    with pytest.raises(service.KitchenInputError, match=r"^Add a store first\.$"):
        await _add(name="Sourdough", amount=1)
    with pytest.raises(service.KitchenInputError, match=r"^Add a store first\.$"):
        await _add(kind="supply", name="Sponges", amount=1, unit="each")
    assert _food_names(real_db) == []


async def test_an_add_by_id_with_nothing_else_takes_the_usual_store_and_the_name_s_aisle(
    shop: Shop,
) -> None:
    eggs = await _food("Eggs", usual_store_id=shop.store.id)
    await _set_food(eggs.id, usual_amount=12, usual_unit="each")
    added = await _add(food_id=eggs.id)
    line = added.line
    assert (line.store_id, line.section_id, line.amount, line.unit) == (
        shop.store.id,
        shop.section("Dairy"),
        12,
        "each",
    )


def test_on_the_list_means_an_unticked_line_of_the_food_s_family() -> None:
    by_id = {
        "eggs": service.FoodRef("eggs", None),
        "kirkland": service.FoodRef("kirkland", "eggs"),
        "milk": service.FoodRef("milk", None),
    }
    assert service.on_grocery_list("kirkland", [("eggs", False)], by_id)
    assert not service.on_grocery_list("kirkland", [("eggs", True)], by_id)
    assert not service.on_grocery_list("kirkland", [("milk", False)], by_id)
    assert not service.on_grocery_list("eggs", [(None, False)], by_id)
    assert service.on_grocery_list("ghost", [("ghost", False)], {})
    assert not service.on_grocery_list("ghost", [("other-ghost", False)], {})


async def _in_fridge(food: Food, amount: float, unit: str, kind: str = "food") -> str:
    item = str(uuid.uuid4())
    async with run(OWNER) as tx:
        place = str(uuid.uuid4())
        await tx.execute(
            "insert into public.fridge_locations (id, household_id, name, sort_order) "
            "values (%s, %s, %s, 0)",
            (place, HOUSEHOLD_ID, f"Fridge {place[:4]}"),
        )
        await tx.execute(
            "insert into public.fridge_items (id, household_id, location_id, kind, "
            "display_name, amount, unit, food_id) values (%s, %s, %s, %s, %s, %s, %s, %s)",
            (item, HOUSEHOLD_ID, place, kind, food.name, amount, unit, food.id),
        )
    return item


async def test_an_item_goes_on_the_list_at_its_own_amount_with_no_usual_amount(
    shop: Shop,
) -> None:
    bananas = await _food("Bananas")
    done = await service.add_item_to_grocery(
        OWNER, HOUSEHOLD_ID, await _in_fridge(bananas, 6, "each")
    )
    assert (done.line.amount, done.line.unit) == (6, "each")


async def test_an_item_of_the_usual_product_takes_the_product_s_usual_store_and_amount(
    shop: Shop,
) -> None:
    costco, _ = await service.create_store(OWNER, HOUSEHOLD_ID, "Costco", None)
    plain = await _food("Eggs")
    kirkland = await _food(
        "Kirkland Eggs", generic_food_id=plain.id, usual_store_id=costco.id
    )
    await _set_food(kirkland.id, usual_amount=24, usual_unit="each")
    await _set_food(plain.id, usual_product_id=kirkland.id)
    done = await service.add_item_to_grocery(
        OWNER, HOUSEHOLD_ID, await _in_fridge(kirkland, 6, "each")
    )
    line = done.line
    assert (line.food_id, line.store_id, line.amount, line.unit) == (
        plain.id,
        costco.id,
        24,
        "each",
    )


async def test_an_item_of_a_standalone_food_takes_its_usual_store_and_amount(
    shop: Shop,
) -> None:
    market, _ = await service.create_store(OWNER, HOUSEHOLD_ID, "Market", None)
    butter = await _food("Butter", usual_store_id=market.id)
    await _set_food(butter.id, usual_amount=2, usual_unit="each")
    done = await service.add_item_to_grocery(
        OWNER, HOUSEHOLD_ID, await _in_fridge(butter, 1, "each")
    )
    assert (done.line.store_id, done.line.amount, done.line.unit) == (
        market.id,
        2,
        "each",
    )


async def test_an_item_in_a_unit_that_is_no_food_quantity_goes_on_as_one(
    shop: Shop,
) -> None:
    wraps = await _food("Wraps", default_unit="each")
    done = await service.add_item_to_grocery(
        OWNER, HOUSEHOLD_ID, await _in_fridge(wraps, 3, "roll")
    )
    assert (done.line.amount, done.line.unit) == (1, "each")


async def test_an_item_goes_on_once_as_a_notice_line_at_the_usual_store_and_amount(
    shop: Shop,
) -> None:
    costco, _ = await service.create_store(OWNER, HOUSEHOLD_ID, "Costco", None)
    plain = await _food("Eggs", usual_store_id=costco.id)
    await _set_food(plain.id, usual_amount=12, usual_unit="each")
    product = await _food("Kirkland Eggs", generic_food_id=plain.id)
    await _set_food(plain.id, usual_product_id=product.id)
    item = await _in_fridge(product, 6, "each")
    first = await service.add_item_to_grocery(OWNER, HOUSEHOLD_ID, item)
    assert first.added is True
    line = first.line
    assert (line.food_id, line.store_id, line.amount, line.unit) == (
        plain.id,
        costco.id,
        12,
        "each",
    )
    assert (line.source, line.source_fridge_item_id) == ("notice", item)
    second = await service.add_item_to_grocery(OWNER, HOUSEHOLD_ID, item)
    assert second.added is False
    assert _line_count(shop.real) == 1


async def test_another_household_s_item_or_a_supply_is_not_added_from_the_fridge(
    shop: Shop,
) -> None:
    from tests.core.conftest import OTHER_HOUSEHOLD_ID

    shop.real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "values (%s, %s, 'food', 'X', 'x')",
        (FOREIGN_FOOD, OTHER_HOUSEHOLD_ID),
    )
    theirs = await _shelf_item(shop.real, "X", OTHER_HOUSEHOLD_ID)
    with pytest.raises(service.KitchenInputError, match="no longer in the fridge"):
        await service.add_item_to_grocery(OWNER, HOUSEHOLD_ID, theirs)
    foil = await _food("Foil", "supply")
    supply = await _in_fridge(foil, 1, "roll", "supply")
    with pytest.raises(service.KitchenInputError, match="Only food can be added"):
        await service.add_item_to_grocery(OWNER, HOUSEHOLD_ID, supply)


async def test_a_line_s_note_round_trips_the_row_and_the_table(shop: Shop) -> None:
    row = {
        "id": "g1",
        "household_id": HOUSEHOLD_ID,
        "store_id": "s1",
        "section_id": "sec1",
        "kind": "food",
        "display_name": "Salt",
        "amount": 1,
        "unit": "g",
        "checked": False,
        "food_id": "food-salt",
        "note": "to taste",
    }
    line = service.line_from_row(row)
    assert line.note == "to taste"
    assert service.line_to_row(line)["note"] == "to taste"
    salt = await _food("Salt")
    async with run(OWNER) as tx:
        saved = await service.insert_line(
            tx,
            dataclasses.replace(
                line,
                id=str(uuid.uuid4()),
                store_id=shop.store.id,
                section_id=shop.other(),
                food_id=salt.id,
            ),
        )
        listed = await service.list_lines(tx, HOUSEHOLD_ID)
    assert [x.note for x in listed] == [saved.note] == ["to taste"]


async def _tick_on(
    monkeypatch: pytest.MonkeyPatch, line_id: str, day: str, checked: bool = True
) -> None:
    from foodable_api.core.clock import PARITY_NOW_ENV

    monkeypatch.setenv(PARITY_NOW_ENV, f"{day}T12:00:00.000Z")
    await service.check_line(OWNER, HOUSEHOLD_ID, line_id, checked)
    monkeypatch.delenv(PARITY_NOW_ENV)


def _restocked(real: RealDb, food_id: str) -> object:
    return real.scalar(
        "select last_restocked_on::text from public.foods where id = %s", (food_id,)
    )


async def test_a_tick_stamps_the_usual_s_last_restocked_day_never_backwards(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = await _food("Milk")
    product = await _food("Oatly Milk", generic_food_id=plain.id)
    dairy = shop.section("Dairy")
    line = await _add(
        name="Milk", store_id=shop.store.id, section_id=dairy, amount=1, unit="l"
    )
    await _tick_on(monkeypatch, line.line.id, "2026-06-06", checked=False)
    assert _restocked(shop.real, plain.id) is None
    await _tick_on(monkeypatch, line.line.id, "2026-06-06")
    assert _restocked(shop.real, plain.id) == "2026-06-06"
    await _tick_on(monkeypatch, line.line.id, "2026-06-01")
    assert _restocked(shop.real, plain.id) == "2026-06-06"
    # A line naming a product stamps its plain food, not the product.
    product_line = await _add(
        food_id=product.id, store_id=shop.store.id, section_id=dairy, amount=1, unit="l"
    )
    await _tick_on(monkeypatch, product_line.line.id, "2026-06-13")
    assert _restocked(shop.real, plain.id) == "2026-06-13"
    assert _restocked(shop.real, product.id) is None


async def test_a_failing_stamp_does_not_fail_a_tick_that_already_saved(
    shop: Shop, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from foodable_api.domains.foods import service as foods

    await _food("Milk")
    line = await _add(
        name="Milk", store_id=shop.store.id, section_id=shop.section("Dairy"),
        amount=1, unit="l",
    )  # fmt: skip

    async def down(*_args: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(foods, "mark_usual_restocked", down)
    with caplog.at_level("ERROR"):
        ticked = await service.check_line(OWNER, HOUSEHOLD_ID, line.line.id, True)
    assert ticked is not None
    assert ticked.checked
    assert shop.real.rows("select checked from public.grocery_lines") == [(True,)]
    assert len([r for r in caplog.records if "stamp failed" in r.getMessage()]) == 1


async def test_a_restock_add_folds_into_the_unticked_line_the_store_has(
    shop: Shop,
) -> None:
    milk = await _food("Milk")
    first = await _add(food_id=milk.id, store_id=shop.store.id, source="restock")
    second = await _add(food_id=milk.id, store_id=shop.store.id, source="restock")
    assert second.line.id == first.line.id
    assert (first.already_on_list, second.already_on_list) == (False, True)
    assert _line_count(shop.real) == 1


async def test_reuse_finds_a_line_of_the_food_s_family_not_only_the_food(
    shop: Shop,
) -> None:
    oats = await _food("Oats")
    quaker = await _food("Quaker Oats", generic_food_id=oats.id)
    product = await _add(food_id=quaker.id, store_id=shop.store.id)
    via_plain = await _add(food_id=oats.id, store_id=shop.store.id, reuse_listed=True)
    assert via_plain.line.id == product.line.id
    assert _line_count(shop.real) == 1


async def test_a_ticked_line_another_store_or_no_reuse_flag_adds_a_new_line(
    shop: Shop,
) -> None:
    costco, _ = await service.create_store(OWNER, HOUSEHOLD_ID, "Costco", None)
    milk = await _food("Milk")
    first = await _add(food_id=milk.id, store_id=shop.store.id)
    plain = await _add(food_id=milk.id, store_id=shop.store.id)
    assert plain.line.id != first.line.id
    elsewhere = await _add(food_id=milk.id, store_id=costco.id, reuse_listed=True)
    assert elsewhere.line.store_id == costco.id
    await service.check_line(OWNER, HOUSEHOLD_ID, first.line.id, True)
    await service.check_line(OWNER, HOUSEHOLD_ID, plain.line.id, True)
    again = await _add(food_id=milk.id, store_id=shop.store.id, reuse_listed=True)
    assert again.line.id not in (first.line.id, plain.line.id)
    assert _line_count(shop.real) == 4


async def test_a_supply_restock_add_folds_into_the_line_already_listed(
    shop: Shop,
) -> None:
    args = {
        "kind": "supply",
        "name": "Paper towels",
        "store_id": shop.store.id,
        "amount": 2,
        "unit": "roll",
        "source": "restock",
    }
    first = await _add(**args)
    second = await _add(**args)
    assert second.line.id == first.line.id
    assert _line_count(shop.real) == 1


async def test_two_restock_adds_started_together_leave_one_line(shop: Shop) -> None:
    milk = await _food("Milk")
    lines = await asyncio.gather(
        *(
            _add(food_id=milk.id, store_id=shop.store.id, source="restock")
            for _ in range(2)
        )
    )
    assert lines[0].line.id == lines[1].line.id
    assert _line_count(shop.real) == 1


# ============================================================================
# When each food was last bought
#
# When each food was last bought: the newest ``purchase`` movement of the stock
# ledger, which a put-away writes. A fallback picks the product bought last by it.
# ============================================================================

ME = UserActor(OWNER_ID, HOUSEHOLD_ID)


def _move(
    real: RealDb, food: str, reason: str, at: str, household: str = HOUSEHOLD_ID
) -> None:
    real.execute(
        "insert into public.stock_movements "
        "(household_id, food_id, delta, unit, reason, created_at) "
        "values (%s, %s, 1, 'each', %s, %s)",
        (household, food, reason, at),
    )


async def _newest(ids: list[str]) -> dict[str, datetime]:
    async with run(ME) as tx:
        return await service.newest_purchases(tx, HOUSEHOLD_ID, ids)


async def test_the_newest_purchase_of_each_food_is_the_latest_purchase_movement(
    kitchen: RealDb,
) -> None:
    _move(kitchen, EGGS, "purchase", "2026-12-01T10:00:00Z")
    _move(kitchen, EGGS, "purchase", "2026-12-05T08:30:00Z")
    _move(kitchen, EGGS, "purchase", "2026-12-03T09:00:00Z")
    _move(kitchen, MILK, "purchase", "2026-11-20T00:00:00Z")
    assert await _newest([EGGS, MILK]) == {
        EGGS: datetime(2026, 12, 5, 8, 30, tzinfo=UTC),
        MILK: datetime(2026, 11, 20, tzinfo=UTC),
    }


async def test_only_a_purchase_counts_and_a_food_never_bought_is_left_out(
    kitchen: RealDb,
) -> None:
    _move(kitchen, EGGS, "eat", "2026-12-09T10:00:00Z")
    _move(kitchen, EGGS, "adjust", "2026-12-10T10:00:00Z")
    _move(kitchen, EGGS, "purchase", "2026-12-02T10:00:00Z")
    _move(kitchen, MILK, "cook", "2026-12-09T10:00:00Z")
    assert await _newest([EGGS, MILK, FLOUR]) == {
        EGGS: datetime(2026, 12, 2, 10, tzinfo=UTC)
    }


async def test_another_household_s_purchase_and_text_that_is_no_uuid_are_not_read(
    kitchen: RealDb,
) -> None:
    _move(
        kitchen,
        FOREIGN_FOOD,
        "purchase",
        "2026-12-02T10:00:00Z",
        "00000000-0000-4000-8000-020000000002",
    )
    _move(kitchen, EGGS, "purchase", "2026-12-02T10:00:00Z")
    assert await _newest([FOREIGN_FOOD, "not a uuid", ""]) == {}
    assert await _newest([]) == {}
    assert await _newest([EGGS, EGGS]) == {EGGS: datetime(2026, 12, 2, 10, tzinfo=UTC)}


# ---- a quick log in the fridge: no weight to a piece while its own numbers stand


def _serving_food(
    gpe: float | None, *, quick_logged: bool = True, unit: str = "each"
) -> Food:
    return Food(
        id="burrito",
        household_id="h",
        kind="food",
        name="Burrito",
        normalized_name="burrito",
        default_unit=unit,
        grams_per_each=gpe,
        quick_logged=quick_logged,
    )


def _two_each_in_the_fridge() -> list[service.Item]:
    return [
        service.Item(
            id="i1",
            household_id="h",
            location_id="l",
            kind="food",
            display_name="Burrito",
            amount=2,
            unit="each",
            food_id="burrito",
        )
    ]


@pytest.mark.parametrize("weight", [None, 340.0, 100.0])
def test_a_quick_log_in_the_fridge_cannot_be_eaten_by_the_gram_whatever_weight_it_holds(
    weight: float | None,
) -> None:
    food = _serving_food(weight)
    plan = service.plan_decrement(
        _two_each_in_the_fridge(),
        {food.id: food},
        food,
        food,
        food.id,
        340,
        "g",
        None,
    )
    assert (plan.applied, plan.shortfall, plan.skipped_for_units) == (0, 340, True)
    assert [(s.amount_after, s.remove) for s in plan.steps] == []


def test_a_quick_log_under_a_usual_with_numbers_is_eaten_by_the_usual_s_weight() -> (
    None
):
    usual = dataclasses.replace(
        _serving_food(50, quick_logged=False),
        id="usual",
        name="Usual burrito",
        normalized_name="usual burrito",
        generic_food_id="burrito",
        calories=700,
        protein_g=25,
        carbs_g=80,
        fat_g=30,
    )
    plain = dataclasses.replace(_serving_food(None), usual_product_id="usual")
    # What ``effective_food`` makes of it: the usual's numbers and weight, so the
    # mark of "per serving" is off in the copy that is read.
    effective = effective_food(plain, {usual.id: usual}).food
    assert (effective.quick_logged, effective.grams_per_each) == (False, 50)
    plan = service.plan_decrement(
        _two_each_in_the_fridge(),
        {plain.id: plain},
        plain,
        effective,
        plain.id,
        50,
        "g",
        None,
    )
    assert (plan.applied, plan.shortfall) == (50, 0)
    assert [(s.amount_after, s.remove) for s in plan.steps] == [(1, False)]


def test_a_quick_log_s_each_does_not_merge_into_stock_counted_by_weight() -> None:
    food = _serving_food(340)
    assert service.merge_factors(food, food).per_serving is True
    marked = service.factors_of(food, per_serving=True)
    assert service.convert_stock_amount(2, "each", "g", marked) is None
    assert service.convert_stock_amount(340, "g", "each", marked) is None
    # The same food read as any other, as under a usual with numbers: its weight
    # converts, whatever the row's own mark says.
    plain = service.factors_of(food, per_serving=False)
    assert service.convert_stock_amount(2, "each", "g", plain) == 680
    assert service.convert_stock_amount(340, "g", "each", plain) == 1


async def test_a_quick_log_put_away_by_weight_does_not_join_its_stock_by_the_each(
    kitchen: RealDb,
) -> None:
    kitchen.execute(
        "update public.foods set quick_logged = true, grams_per_each = 340 "
        "where id = %s",
        (EGGS,),
    )
    await _api_step({"op": "add", "food": EGGS, "amount": 2, "unit": "each"})
    await _api_step({"op": "add", "food": EGGS, "amount": 340, "unit": "g"})
    held = sorted((i.amount, i.unit) for i in await items_of(EGGS))
    assert held == [(2, "each"), (340, "g")]
    assert await ledger_holds() == []


async def test_a_quick_log_eaten_by_weight_leaves_its_stock_by_the_each_alone(
    kitchen: RealDb,
) -> None:
    kitchen.execute(
        "update public.foods set quick_logged = true, grams_per_each = 340 "
        "where id = %s",
        (EGGS,),
    )
    await _api_step({"op": "add", "food": EGGS, "amount": 2, "unit": "each"})
    await _api_step({"op": "take", "food": EGGS, "amount": 340, "unit": "g"})
    assert [(i.amount, i.unit) for i in await items_of(EGGS)] == [(2, "each")]
    await _api_step({"op": "take", "food": EGGS, "amount": 1, "unit": "each"})
    assert [(i.amount, i.unit) for i in await items_of(EGGS)] == [(1, "each")]
    assert await ledger_holds() == []


# ---- a quick log under a usual with numbers: one answer for every way into stock


def _under_a_usual_with_numbers(weight: float | None = 340) -> tuple[Food, Food, Food]:
    """The burrito (a quick log with ``weight`` typed on it), the usual product filed
    under it, and the food as it is read: its own numbers are not in use."""
    usual = dataclasses.replace(
        _serving_food(None, quick_logged=False),
        id="usual",
        name="Usual burrito",
        normalized_name="usual burrito",
        generic_food_id="burrito",
        calories=700,
        protein_g=25,
        carbs_g=80,
        fat_g=30,
    )
    plain = dataclasses.replace(_serving_food(weight), usual_product_id="usual")
    return plain, usual, effective_food(plain, {usual.id: usual}).food


def _items_of_burrito(*held: tuple[float, str]) -> list[service.Item]:
    return [
        dataclasses.replace(
            _two_each_in_the_fridge()[0], id=f"i{n}", amount=amount, unit=unit
        )
        for n, (amount, unit) in enumerate(held)
    ]


def _eaten(
    plain: Food,
    read: Food,
    held: list[service.Item],
    amount: float,
    unit: str,
) -> service.DecrementPlan:
    return service.plan_decrement(
        held, {plain.id: plain}, plain, read, plain.id, amount, unit, None
    )


@pytest.mark.parametrize("held", [(2, "each"), (680, "g")])
def test_eating_a_quick_log_under_a_usual_with_numbers_is_one_movement_as_for_any_food(
    held: tuple[float, str],
) -> None:
    plain, _, read = _under_a_usual_with_numbers()
    ordinary = dataclasses.replace(plain, quick_logged=False)
    marked = _eaten(plain, read, _items_of_burrito(held), 340, "g")
    unmarked = _eaten(ordinary, read, _items_of_burrito(held), 340, "g")
    assert (marked.single_movement, marked.applied) == (True, 340)
    assert (unmarked.single_movement, unmarked.applied) == (True, 340)


def test_a_quick_log_under_a_usual_writes_its_ledger_line_in_its_unit_by_its_weight() -> (
    None
):
    plain, _, read = _under_a_usual_with_numbers()
    ordinary = dataclasses.replace(plain, quick_logged=False)
    marked = _eaten(plain, read, _items_of_burrito((680, "g")), 340, "g")
    unmarked = _eaten(ordinary, read, _items_of_burrito((680, "g")), 340, "g")
    lines = [
        [(s.amount_after, s.ledger.delta, s.ledger.unit) for s in p.steps if s.ledger]
        for p in (marked, unmarked)
    ]
    # 680 g is two burritos and 340 g one: the line is minus one "each", as for any
    # food, not minus 340 "g" because the weight was refused.
    assert lines[0] == lines[1] == [(340, -1, "each")]


@pytest.mark.parametrize(
    ("quick_logged", "usual_live", "held"),
    [
        (True, True, [(3, "each")]),
        (False, True, [(3, "each")]),
        (True, False, [(2, "each"), (340, "g")]),
    ],
    ids=[
        "a quick log under a usual",
        "not a quick log",
        "a quick log whose usual is gone",
    ],
)
async def test_a_fridge_add_by_weight_joins_stock_by_the_each_unless_the_food_s_own_numbers_are_in_use(
    kitchen: RealDb,
    quick_logged: bool,
    usual_live: bool,
    held: list[tuple[float, str]],
) -> None:
    _eggs_with_a_usual(kitchen, quick_logged=quick_logged)
    if not usual_live:
        kitchen.execute(
            "update public.foods set archived_at = now() where generic_food_id = %s",
            (EGGS,),
        )
    await _api_step({"op": "add", "food": EGGS, "amount": 2, "unit": "each"})
    await _api_step({"op": "add", "food": EGGS, "amount": 340, "unit": "g"})
    # 340 g is one of the 340 g it weighs, while the usual's numbers are in use; on the
    # quick log's own numbers (one serving's) it is no amount of "each" at all.
    assert sorted((i.amount, i.unit) for i in await items_of(EGGS)) == sorted(held)
    assert await ledger_holds() == []


async def test_a_stock_row_its_ledger_line_and_the_later_eat_of_a_quick_log_under_a_usual_agree(
    kitchen: RealDb,
) -> None:
    _eggs_with_a_usual(kitchen, quick_logged=True)
    await _api_step({"op": "add", "food": EGGS, "amount": 680, "unit": "g"})
    assert [(i.amount, i.unit) for i in await items_of(EGGS)] == [(680, "g")]
    assert await ledger_holds() == []
    await _api_step({"op": "take", "food": EGGS, "amount": 1, "unit": "each"})
    assert [(i.amount, i.unit) for i in await items_of(EGGS)] == [(340, "g")]
    assert await ledger_holds() == []
    movements = kitchen.rows(
        "select delta::float8, unit from public.stock_movements "
        "where food_id = %s order by created_at, delta",
        (EGGS,),
    )
    assert movements == [(680, "g"), (-1, "each")]
    # And with the usual gone, the food's own numbers are in use again: 340 g is no
    # amount of "each" any more, in the stock or the ledger.
    kitchen.execute(
        "update public.foods set archived_at = now() where generic_food_id = %s",
        (EGGS,),
    )
    await _api_step({"op": "add", "food": EGGS, "amount": 340, "unit": "g"})
    assert sorted((i.amount, i.unit) for i in await items_of(EGGS)) == [(680, "g")]


@pytest.mark.parametrize(
    ("usual_numbers_in_use", "said"),
    [(False, None), (True, "already have")],
    ids=["its own numbers in use", "a usual's numbers in use"],
)
def test_already_have_counts_a_quick_log_s_pieces_in_grams_only_under_a_usual_with_numbers(
    usual_numbers_in_use: bool, said: str | None
) -> None:
    """340 g wanted of a burrito that weighs 340 g, 2 each in the fridge: the pieces
    are 680 g where its usual's numbers are in use, and no amount of grams where its
    own, one serving's, are."""
    plain, usual, _ = _under_a_usual_with_numbers()
    catalog = {usual.id: usual} if usual_numbers_in_use else {}
    by_id = {plain.id: effective_food(plain, catalog)}
    stock = _items_of_burrito((2, "each"))
    assert service.already_have_text(340, "g", plain.id, stock, by_id) == said


@pytest.mark.parametrize(
    ("usual_live", "held"),
    [(True, (1, "each")), (False, None)],
    ids=["a usual's numbers in use", "its own numbers in use"],
)
async def test_setting_a_quick_log_s_stock_to_a_new_unit_converts_it_only_under_a_usual_with_numbers(
    kitchen: RealDb, usual_live: bool, held: tuple[float, str] | None
) -> None:
    """340 g of a burrito that weighs 340 g is one each where its usual's numbers are
    in use, and cannot be counted in each where its own, one serving's, are."""
    _eggs_with_a_usual(kitchen, quick_logged=True)
    if not usual_live:
        kitchen.execute(
            "update public.foods set archived_at = now() where generic_food_id = %s",
            (EGGS,),
        )
    await _api_step({"op": "add", "food": EGGS, "amount": 340, "unit": "g"})
    [item] = await items_of(EGGS)
    if held is None:
        with pytest.raises(service.StockInputError, match="cannot be merged"):
            await service.update_quantity(OWNER, HOUSEHOLD_ID, item.id, 1, "each")
        assert [(i.amount, i.unit) for i in await items_of(EGGS)] == [(340, "g")]
    else:
        moved = await service.update_quantity(OWNER, HOUSEHOLD_ID, item.id, 1, "each")
        assert moved is not None
        assert (moved.amount, moved.unit) == held
    assert await ledger_holds() == []


async def test_eating_a_quick_log_by_weight_beside_a_product_of_it_writes_the_ledger_line_in_that_weight(
    kitchen: RealDb,
) -> None:
    """The eat plans one line per row (a product's stock beside it is another food's
    row), and a quick log's own numbers are in use: its 340 g is no amount of its each,
    so the line stays in grams, as the stock does."""
    deli = "00000000-0000-4000-8000-0f0000000002"
    kitchen.execute(
        "update public.foods set quick_logged = true, grams_per_each = 340, "
        "default_unit = 'each', calories = 850, protein_g = 30, carbs_g = 90, "
        "fat_g = 35, nutrition_source = 'manual' where id = %s",
        (EGGS,),
    )
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, generic_food_id, calories, protein_g, carbs_g, fat_g, "
        "nutrition_source, grams_per_each) values (%s, %s, 'food', 'Deli eggs', "
        "'deli eggs', 'each', %s, 200, 8, 20, 9, 'manual', 50)",
        (deli, HOUSEHOLD_ID, EGGS),
    )
    await _api_step(
        {
            "op": "add",
            "food": deli,
            "amount": 2,
            "unit": "each",
            "expires_on": "2026-01-01",
        }
    )
    await _api_step(
        {
            "op": "add",
            "food": EGGS,
            "amount": 340,
            "unit": "g",
            "expires_on": "2027-01-01",
        }
    )
    await _api_step({"op": "take", "food": EGGS, "amount": 440, "unit": "g"})
    assert kitchen.rows(
        "select delta::float8, unit from public.stock_movements "
        "where food_id = %s order by created_at, delta",
        (EGGS,),
    ) == [(340, "g"), (-340, "g")]
    assert await ledger_holds() == []


def _eggs_with_a_usual(real: RealDb, *, quick_logged: bool) -> None:
    """The kitchen's eggs, 340 g to the item, with a usual product that has numbers; a
    quick log (its own numbers one serving's, so not in use under the usual) or not."""
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "brand, generic_food_id, calories, protein_g, carbs_g, fat_g, "
        "nutrition_source) values (%s, %s, 'food', 'Deli eggs', 'deli eggs', 'Deli', "
        "%s, 200, 8, 20, 9, 'manual')",
        ("00000000-0000-4000-8000-0f0000000001", HOUSEHOLD_ID, EGGS),
    )
    real.execute(
        "update public.foods set usual_product_id = %s, grams_per_each = 340, "
        "calories = 850, protein_g = 30, carbs_g = 90, fat_g = 35, "
        "nutrition_source = 'manual', quick_logged = %s where id = %s",
        ("00000000-0000-4000-8000-0f0000000001", quick_logged, EGGS),
    )


@pytest.mark.parametrize(
    ("own_numbers_in_use", "expected"),
    [(True, (2, "each")), (False, (3, "each"))],
    ids=["its own numbers in use", "a usual's numbers in use"],
)
def test_the_expiring_stock_of_a_quick_log_sums_a_weight_only_when_its_own_numbers_are_not_in_use(
    own_numbers_in_use: bool, expected: tuple[float, str]
) -> None:
    """2 each and 340 g of a burrito that weighs 340 g expire together: the restock
    line is for the 3 each they make, unless the numbers are one serving's, when the
    340 g is no amount of each and the soonest item's own amount stands."""
    plain, usual, _ = _under_a_usual_with_numbers()
    catalog = {} if own_numbers_in_use else {usual.id: usual}
    read = effective_food(plain, catalog)
    assert read.food.quick_logged is own_numbers_in_use
    amount = service._expiring_amount(  # pyright: ignore[reportPrivateUsage]
        plain, _items_of_burrito((2, "each"), (340, "g")), {plain.id: read}
    )
    assert amount == expected
