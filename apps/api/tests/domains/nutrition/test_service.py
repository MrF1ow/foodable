"""The meal write path against real Postgres, and the TypeScript server reading
what it writes (and the other way round); meal import's ``logged_at`` resolved as
TypeScript resolves it over a generated corpus, and ``meals.csv`` exported,
re-imported through either server and exported again, byte for byte."""

import asyncio
import contextlib
import inspect
import io
import itertools
import json
import time
import zipfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, LiteralString, cast
from urllib.parse import quote

import psycopg
import pytest
from fastmcp import FastMCP

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.guard import undo_agent_action
from foodable_api.core.ids import new_id
from foodable_api.core.js_text import js_length
from foodable_api.core.mcp import RecordedTool, SentAsRecorded
from foodable_api.domains.foods import service as foods
from foodable_api.domains.foods import tools as foods_tools
from foodable_api.domains.nutrition import repository, service
from foodable_api.domains.nutrition import tools as nutrition_tools
from foodable_api.domains.recipes import service as recipes_service
from foodable_api.domains.recipes import tools as recipe_tools
from foodable_api.domains.water import tools as water_tools
from foodable_api.registry import DOMAINS
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    SECRET,
    RealDb,
    auth_app,
    served,
)
from tests.domains.foods.conftest import set_strict_macros, table_state
from tests.domains.household.conftest import _as  # pyright: ignore[reportPrivateUsage]
from tests.domains.nutrition.conftest import EGGS, MILK, MYSTERY, ts
from tests.domains.nutrition.test_tools import call_tool, text
from tests.support.bun_eval import bun_eval, bun_live

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)

# Each kind of meal both servers write: free text with its own figures, items
# from a per-100 g food, a per-100 ml food, and a known food with an unknown one.
CASES: list[dict[str, Any]] = [
    {
        "name": "free text",
        "description": "Toast and jam",
        "totals": {"calories": 388.54, "protein_g": 9.25, "carbs_g": 61.1},
        "items": None,
    },
    {
        "name": "food-backed",
        "description": "Eggs",
        "totals": {},
        "items": [{"foodId": EGGS, "amount": 3, "unit": "each"}],
    },
    {
        "name": "per 100 ml",
        "description": "Milk",
        "totals": {},
        "items": [{"foodId": MILK, "amount": 1, "unit": "cup"}],
    },
    {
        "name": "mixed unknown",
        "description": "Eggs and stew",
        "totals": {"calories": 900},
        "items": [
            {"foodId": EGGS, "amount": 120, "unit": "g"},
            {"foodId": MYSTERY, "amount": 1, "unit": "each"},
        ],
    },
]

_FIELDS = (*service.NUTRIENTS, "description", "meal_type", "servings")
_ITEM_FIELDS = (
    "food_id",
    "recipe_id",
    "label",
    "amount",
    "unit",
    "grams",
    "portions",
    *service.NUTRIENTS,
    "sort_order",
)

_TS_WRITE = """
const { mealWriteFromItems } = await import(src + "/meal-write.ts");
const { insertMeal } = await import(src + "/db/nutrition.ts");
const ids = {};
for (const c of input.cases) {
    const base = {
        description: c.description,
        meal_type: "lunch",
        logged_at: c.logged_at,
    };
    let write = { ...base, ...c.totals };
    if (c.items) {
        const built = await mealWriteFromItems(
            input.householdId, c.items, "create", input.userId,
        );
        write = { ...base, ...built.totals, items: built.items,
                  item_digest: built.item_digest };
    }
    ids[c.name] = (await insertMeal(input.userId, write)).meal.id;
}
return ids;
"""

_TS_READ = """
const { getMealById } = await import(src + "/db/nutrition.ts");
const out = {};
for (const [name, id] of Object.entries(input.ids)) {
    out[name] = await getMealById(input.userId, id);
}
return out;
"""


def _spec(item: dict[str, Any]) -> service.MealItemSpec:
    return service.MealItemSpec(
        food_id=item["foodId"], amount=item["amount"], unit=item["unit"]
    )


async def _api_write(case: dict[str, Any], logged_at: str) -> str:
    async def household_id() -> str:
        return HOUSEHOLD_ID

    logged = await service.log_meal(
        OWNER,
        OWNER_ID,
        service.MealWrite(
            description=case["description"],
            meal_type="lunch",
            logged_at=logged_at,
            **case["totals"],
        ),
        [_spec(i) for i in case["items"]] if case["items"] else None,
        household_id,
        "create",
    )
    return str(logged.meal["id"])


def _content(meal: dict[str, Any]) -> dict[str, Any]:
    """What a meal says, without its ids and stamps; numbers as JSON gives them."""
    items: list[dict[str, Any]] = meal.get("items") or []
    return {
        **{f: meal.get(f) for f in _FIELDS},
        "items": [{f: item.get(f) for f in _ITEM_FIELDS} for item in items],
    }


async def test_each_kind_of_meal_has_the_same_totals_written_by_either_server(
    seeded: RealDb, tmp_path: Path
) -> None:
    cases = [{**c, "logged_at": f"2026-11-30T0{i}:00:00.000Z"} for i, c in
             enumerate(CASES, start=1)]  # fmt: skip
    api_ids = {c["name"]: await _api_write(c, c["logged_at"]) for c in cases}
    later = [{**c, "logged_at": c["logged_at"].replace("-30T", "-29T")} for c in cases]
    ts_ids = ts(seeded, tmp_path, _TS_WRITE, cases=later)

    # Each server reads both servers' meals: the api's through TS's adapter and
    # TS's through the api's, and the four kinds say the same either way.
    ts_reads = ts(seeded, tmp_path, _TS_READ, ids={**{f"api {k}": v for k, v in
                  api_ids.items()}, **{f"ts {k}": v for k, v in ts_ids.items()}})  # fmt: skip
    for case in CASES:
        name = case["name"]
        api_meal = await service.get_meal(OWNER, OWNER_ID, api_ids[name])
        ts_meal = await service.get_meal(OWNER, OWNER_ID, ts_ids[name])
        assert api_meal is not None
        assert ts_meal is not None
        assert _content(api_meal) == _content(ts_meal), name
        assert _content(ts_reads[f"api {name}"]) == _content(api_meal), name
        assert _content(ts_reads[f"ts {name}"]) == _content(ts_meal), name

    by_name = {
        c["name"]: await service.get_meal(OWNER, OWNER_ID, api_ids[c["name"]])
        for c in CASES
    }
    free = by_name["free text"]
    assert free is not None
    assert (free["calories"], free["protein_g"], free["fiber_g"]) == (389, 9.25, None)
    eggs = by_name["food-backed"]
    assert eggs is not None
    # 3 eggs of 50 g, per 100 g: 1.5 x the label; fiber is not on it, so unknown.
    assert (eggs["calories"], eggs["protein_g"], eggs["fiber_g"]) == (215, 18.9, None)
    milk = by_name["per 100 ml"]
    assert milk is not None
    # A cup is 240 ml: counted by millilitres against the per-100 ml label.
    assert (milk["calories"], milk["protein_g"], milk["fiber_g"]) == (154, 8.2, 0)
    mixed = by_name["mixed unknown"]
    assert mixed is not None
    assert [i["calories"] for i in mixed["items"]][1] is None


_TS_MEAL_SUM = """
const { getMealsByDate } = await import(src + "/db/nutrition.ts");
const { sumMeals } = await import(src + "/mcp/shared.ts");
return sumMeals(await getMealsByDate(input.userId, "2026-11-30", "UTC")).protein_g;
"""


async def test_a_day_s_meals_are_summed_in_logged_order_as_typescript_sums_them(
    seeded: RealDb, tmp_path: Path
) -> None:
    # Floats summed in another order differ in the last bit: logged first to last,
    # 0.1 + 0.2 + 0.3 is 0.6000000000000001; stored last to first, 0.6.
    for hour, protein in ((12, 0.3), (10, 0.2), (8, 0.1)):
        seeded.execute(
            "insert into public.meals (user_id, description, logged_at, protein_g) "
            "values (%s, 'Snack', %s, %s)",
            (OWNER_ID, f"2026-11-30T{hour:02d}:00:00Z", protein),
        )
    async with run(OWNER) as tx:
        # Whatever plan Postgres picks: a heap scan reads the rows as stored.
        await tx.execute("set local enable_indexscan = off")
        await tx.execute("set local enable_bitmapscan = off")
        totals = await service.day_totals(OWNER, OWNER_ID, "2026-11-30", "UTC")
    assert (
        totals["protein_g"]
        == ts(seeded, tmp_path, _TS_MEAL_SUM)
        == (0.6000000000000001)
    )


async def test_the_same_meal_twice_is_one_meal_found_the_second_time(
    seeded: RealDb,
) -> None:
    write = service.MealWrite(
        description="Porridge", meal_type="breakfast", calories=300,
        logged_at="2026-11-30T07:00:00.000Z",
    )  # fmt: skip
    first = await service.insert_meal(OWNER, OWNER_ID, write)
    again = await service.insert_meal(OWNER, OWNER_ID, write)
    assert (first.deduplicated, again.deduplicated) == (False, True)
    assert again.meal["id"] == first.meal["id"]
    assert await service.count_meals(OWNER, OWNER_ID) == 1


@pytest.mark.parametrize("bad", ["", "   "])
async def test_an_item_without_a_food_or_name_is_refused(
    seeded: RealDb, bad: str
) -> None:
    async def household_id() -> str:
        return HOUSEHOLD_ID

    with pytest.raises(service.MealItemsError):
        await service.log_meal(
            OWNER, OWNER_ID, service.MealWrite(description="?"),
            [service.MealItemSpec(name=bad, amount=1, unit="each")], household_id,
        )  # fmt: skip


# ---- logged_at: parseLoggedAt and resolveLoggedAt, against Bun

ZONES = [
    "UTC",
    "Europe/Kyiv",
    "America/New_York",
    "Pacific/Apia",  # skipped 2011-12-30 entirely
    "Australia/Lord_Howe",  # a half-hour DST shift
    "Asia/Kathmandu",  # +05:45
    "America/St_Johns",  # -03:30
    "Pacific/Kiritimati",  # +14
]

# Day and DST boundaries, a never-existed day, impossible dates, every accepted
# shape (bare date, local time with and without seconds or fractions, offsets,
# Z) and the refusals around them.
STAMPS = [
    "",
    "   ",
    "2026-11-30",
    " 2026-11-30 ",
    "2026-02-29",
    "2024-02-29",
    "2026-13-01",
    "2026-11-31",
    "2011-12-30",
    "2011-12-30T12:00",
    "2026-03-08T02:30",  # New York's spring gap
    "2026-11-01T01:30",  # New York's fall overlap
    "2026-03-29T03:30:00",  # Kyiv's spring gap
    "2026-10-25T03:30:00",  # Kyiv's fall overlap
    "2026-11-30T00:00",
    "2026-11-30T23:59:59",
    "2026-11-30T23:59:59.999",
    "2026-11-30T24:00",
    "2026-11-30T12:00:60",
    "2026-11-30 08:15",
    "2026-11-30T08:15:00Z",
    "2026-11-30T08:15:00.5+05:45",
    "2026-11-30T08:15-03:30",
    "2026-11-30T08:15:00+14:00",
    "2026-11-30T08:15:00+25:00",
    "2026-11-30t08:15:00z",
    "2006-11-30T12:00:00Z",
    "2006-12-31T12:00:00Z",
    "2026-12-02T09:00:00Z",
    "2026-12-03T09:00:00Z",
    "30/11/2026",
    "Nov 30 2026",
    "1764460800000",
    "2026-11-30T08:15:00.123456789Z",
]

NOW_MS = 1_796_202_000_000  # 2026-12-01T09:00:00Z

_TS_RESOLVE = """
const src = server + "/src";
const { parseLoggedAt } = await import(src + "/domain/tz.ts");
const { resolveLoggedAt } = await import(src + "/domain/import.ts");
return input.cases.map(([raw, tz]) => {
    const parsed = parseLoggedAt(raw, tz);
    const resolved = resolveLoggedAt(raw, tz, input.now);
    return {
        parsed: parsed.ok
            ? { instant: parsed.value.instant.toISOString(),
                fromBareDate: parsed.value.fromBareDate }
            : parsed.reason,
        resolved: resolved.ok
            ? { iso: resolved.value.iso, fromBareDate: resolved.value.fromBareDate }
            : resolved.error,
    };
});
"""


def _api_resolve(raw: str, tz: str) -> dict[str, Any]:
    from foodable_api.domains.profile import service as profile

    parsed = profile.parse_logged_at(raw, tz)
    resolved = service.resolve_logged_at(raw, tz, NOW_MS)
    return {
        "parsed": parsed
        if isinstance(parsed, str)
        else {
            "instant": profile.js_iso(parsed.instant),
            "fromBareDate": parsed.from_bare_date,
        },
        "resolved": resolved
        if isinstance(resolved, dict)
        else {"iso": resolved.iso, "fromBareDate": resolved.from_bare_date},
    }


def test_every_timestamp_resolves_in_every_zone_as_typescript_resolves_it() -> None:
    cases = list(itertools.product(STAMPS, ZONES))
    want = bun_eval(_TS_RESOLVE, {"cases": cases, "now": NOW_MS})
    got = [_api_resolve(raw, tz) for raw, tz in cases]
    assert [(c, g) for c, g, w in zip(cases, got, want, strict=True) if g != w] == []


# ---- meals.csv: export, re-import through either server, export again

_TS_EXPORT = """
const { getAllMeals } = await import(src + "/db/nutrition.ts");
const { buildMealsCsv } = await import(src + "/domain/export.ts");
return buildMealsCsv(await getAllMeals(input.userId), "Europe/Kyiv");
"""

# The widget's own mapping (csv.test.ts's reimport), every column the export has.
_TS_ROWS = """
const src = server + "/src";
const csv = await import(src + "/domain/csv.ts");
const { parseCsv, findColumn, isBlankCell, parseNumber } = csv;
const t = parseCsv(input.csv);
const col = (name) => findColumn(t.headers, [name]);
const str = (row, i) => (i < 0 || isBlankCell(row[i]) ? undefined : row[i].trim());
const num = (row, i) => {
    if (i < 0) return undefined;
    const v = parseNumber(row[i], t.decimalSeparator);
    return v === null ? undefined : v;
};
const texts = ["logged_at", "timezone", "meal_type", "description", "notes"];
const numbers = ["calories", "protein_g", "carbs_g", "fat_g", "fiber_g",
                 "sugar_g", "alcohol_g", "caffeine_mg"];
return t.rows.map((row, i) => {
    const out = { source_line: t.sourceLines[i] };
    for (const k of texts) { const v = str(row, col(k)); if (v !== undefined) out[k] = v; }
    for (const k of numbers) { const v = num(row, col(k)); if (v !== undefined) out[k] = v; }
    return out;
});
"""

_TS_IMPORT = """
const { handleMcp } = await import(src + "/mcp/server.ts");
const body = JSON.stringify({
    jsonrpc: "2.0", id: 1, method: "tools/call",
    params: { name: "bulk_import_meals", arguments: input.args },
});
const headers = {
    accept: "application/json, text/event-stream",
    "content-type": "application/json",
    "mcp-protocol-version": "2025-11-25",
};
const values = { authContext: { kind: "user", userId: input.userId } };
const c = {
    req: { method: "POST", raw: new Request("http://x/mcp", { method: "POST", headers, body }) },
    get: (k) => values[k],
    set: (k, v) => { values[k] = v; },
};
return await (await handleMcp(c)).text();
"""

# Near midnight in Kyiv, a DST day, quotes, commas and a newline in the text,
# unknown nutrients, decimals, caffeine and alcohol.
MEALS = [
    ("2026-03-29T00:30:00Z", "breakfast", "Oats, \"steel cut\"", 300, 10.5, None,
     "first\nline", None),
    ("2026-11-29T21:59:59Z", "snack", "Tea — чай", 2, 0, 0.3, None, 45.5),
    ("2026-11-29T22:00:00Z", "dinner", "Wine", 120, None, None, "a glass", None),
    ("2026-11-30T09:15:30Z", "lunch", "Soup", 389, 12.25, 3, None, None),
]  # fmt: skip


def _seed(real: RealDb) -> None:
    for user in (OWNER_ID, MEMBER_ID, ADMIN_ID):
        real.execute(
            "insert into public.profiles (user_id, timezone) values (%s, "
            "'Europe/Kyiv')",
            (user,),
        )
    for at, kind, desc, kcal, protein, fiber, notes, caffeine in MEALS:
        real.execute(
            "insert into public.meals (user_id, logged_at, meal_type, description, "
            "calories, protein_g, fiber_g, alcohol_g, caffeine_mg, notes) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (OWNER_ID, at, kind, desc, kcal, protein, fiber,
             14 if desc == "Wine" else None, caffeine, notes),
        )  # fmt: skip


def _without_ids(csv: str) -> list[str]:
    """Each line from its second field on: a re-imported meal is a new row (a
    note's own line break has no id to drop and is kept whole)."""
    return [line.split(",", 1)[1] if "," in line else line for line in csv.split("\n")]


async def test_meals_csv_round_trips_byte_for_byte_through_either_server(
    seeded: RealDb, tmp_path: Path
) -> None:
    _seed(seeded)
    exported = ts(seeded, tmp_path, _TS_EXPORT)
    rows = bun_eval(_TS_ROWS, {"csv": exported})
    args = {
        "meals": rows,
        "expected_row_count": len(rows),
        "expected_total_kcal": sum(r.get("calories", 0) for r in rows),
    }
    # The api imports into the member's account, TypeScript into the admin's.
    by_api = await call_tool(
        UserActor(MEMBER_ID, HOUSEHOLD_ID), "bulk_import_meals", args
    )
    assert by_api.get("isError") is not True, text(by_api)
    by_ts = ts(seeded, tmp_path, _TS_IMPORT, user_id=ADMIN_ID, args=args)
    assert '"isError":true' not in by_ts
    via_api = ts(seeded, tmp_path, _TS_EXPORT, user_id=MEMBER_ID)
    via_ts = ts(seeded, tmp_path, _TS_EXPORT, user_id=ADMIN_ID)
    assert _without_ids(via_api) == _without_ids(exported)
    assert _without_ids(via_api) == _without_ids(via_ts)
    assert len(rows) == len(MEALS)


_TS_VALIDATE = """
const src = server + "/src";
const { validateRow } = await import(src + "/domain/import.ts");
return input.cases.map(([description, notes]) => {
    const row = { source_line: 1, description, notes,
                  logged_at: "2026-11-01T08:15:30Z", meal_type: "breakfast" };
    if (notes === null) delete row.notes;
    const checked = validateRow(row, 0, { tz: "UTC", nowMs: input.now }, undefined);
    return checked.ok ? null : checked.error;
});
"""

# Text as an import might carry it: plain and accented BMP, astral characters
# (emoji, maths letters), lone surrogate halves, NUL, and each spelled as escapes.
TEXTS = ["Oats", "caf\u00e9 cr\u00e8me", "\u65e5\u672c\u306e\u671d", "a\u2028b",
         "\ufffd", "\U0001f600", "a\U0001f600b", "\U0001d518nicode",
         "\U0001f1fa\U0001f1e6 borscht", "\ud83d", "x\ude00", "\ude00\ud83d",
         "a\u0000b", "\\u{1F600}", "\\ud83d\\ude00", "\\ud83d", "\\u0000", "\\x00",
         "\\u{110000}", "\\u00e9", "\\u{FFFF}"]  # fmt: skip


def test_import_text_is_storable_exactly_when_typescript_says_so() -> None:
    """``validateRow``'s storable-text rule as TS has it, ``/[\\uD800-\\uDFFF]/``
    without the ``u`` flag: any UTF-16 surrogate half fails the row, so an astral
    character (an emoji) does as well as a lone surrogate, in either field."""
    cases = [(t, None) for t in TEXTS] + [("Oats", t) for t in TEXTS]
    want = bun_eval(_TS_VALIDATE, {"cases": cases, "now": NOW_MS})
    got: list[Any] = []
    for description, notes in cases:
        row = service.ImportRow(
            source_line=1, description=description, notes=notes,
            logged_at="2026-11-01T08:15:30Z", meal_type="breakfast",
        )  # fmt: skip
        checked = service.validate_row(row, 0, "UTC", NOW_MS, None)
        got.append(getattr(checked, "error", None))  # a valid row carries none
    assert [(c, g, w) for c, g, w in zip(cases, got, want, strict=True) if g != w] == []
    assert sum(w is not None for w in want) > len(cases) // 3  # the rule is exercised


# ---------------------------------------------------------------------------
# The whole-account export
#
# The whole-account export against real Postgres and against TypeScript.
#
# The same rows give the same archive, byte for byte, from ``exportAllData`` and from
# ``export.export_all_data`` at the same instant; a link TS signed downloads from the
# api's ``GET /exports/{token}`` (same HMAC, same 60-minute expiry), and an expired,
# tampered or never-exported link answers the same bare 404. Every CSV keeps the
# shape ``docs/agents/data-export.md`` sets, and ``meals.csv`` re-imports as no-op.

NOW = "2026-11-30T14:05:07.123Z"
LIVE_UNTIL_MS = 4_102_444_800_000  # 2100-01-01
MEAL_1 = "00000000-0000-4000-8000-0e0000000101"
MEAL_2 = "00000000-0000-4000-8000-0e0000000102"


def seed_history(real: RealDb, user: str = OWNER_ID) -> None:
    """A little of everything, with text that needs quoting and a non-ASCII name."""
    real.execute(
        "insert into public.profiles (user_id, timezone, preferred_weight_unit, "
        "alcohol_tracking_enabled, widgets_enabled, created_at, updated_at) values "
        "(%s, 'America/New_York', 'lb', true, false, '2026-01-02T03:04:05Z', "
        "'2026-11-01T12:00:00Z')",
        (user,),
    )
    real.execute(
        "insert into public.meals (id, user_id, description, meal_type, logged_at, "
        "calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, alcohol_g, "
        "caffeine_mg, notes) values "
        "(%s, %s, 'Eggs, \"scrambled\"', 'breakfast', '2026-11-29T12:30:00Z', "
        "286, 25.2, 1.4, 19, null, 0.8, 0, null, 'line one\nline two'), "
        "(%s, %s, 'Crème brûlée', null, '2026-11-29T23:59:59.5Z', 310.5, 4, 30.25, "
        "18, 0, 28, 14, 95, null)",
        (MEAL_1, user, MEAL_2, user),
    )
    real.execute(
        "insert into public.meal_items (id, meal_id, user_id, household_id, food_id, "
        "label, amount, unit, grams, calories, protein_g, sort_order) values "
        "('00000000-0000-4000-8000-0e0000000201', %s, %s, %s, %s, 'Eggs', 2, "
        "'each', 100, 143, 12.6, 0), "
        "('00000000-0000-4000-8000-0e0000000202', %s, %s, %s, %s, 'Eggs', 2, "
        "'each', 100, 143, 12.6, 1)",
        (MEAL_1, user, HOUSEHOLD_ID, EGGS, MEAL_1, user, HOUSEHOLD_ID, EGGS),
    )
    real.execute(
        "insert into public.water_log (id, user_id, amount_ml, logged_at, notes) "
        "values ('00000000-0000-4000-8000-0e0000000301', %s, 500, "
        "'2026-11-29T15:00:00Z', 'after a run')",
        (user,),
    )
    real.execute(
        "insert into public.weight_log (id, user_id, weight_g, logged_at) values "
        "('00000000-0000-4000-8000-0e0000000401', %s, 81647, '2026-11-28T11:00:00Z')",
        (user,),
    )
    real.execute(
        "insert into public.nutrition_goals (user_id, daily_calories, "
        "daily_protein_g, daily_caffeine_mg, goal_name, goals_set_on) values "
        "(%s, 2100, 140, 300, 'Cut, slowly', '2026-11-01')",
        (user,),
    )
    real.execute(
        "insert into public.nutrition_goal_days (id, household_id, user_id, date, "
        "daily_calories) values "
        "('00000000-0000-4000-8000-0e0000000502', %s, %s, '2026-12-25', 3000), "
        "('00000000-0000-4000-8000-0e0000000501', %s, %s, '2026-11-27', 2600)",
        (HOUSEHOLD_ID, user, HOUSEHOLD_ID, user),
    )


TS_EXPORT = """
process.env.BUN_ENV = "test";
process.env.FOODABLE_PARITY_NOW = input.now;
process.env.SESSION_SECRET = input.secret;
const { exportAllData } = await import(src + "/domain/export.ts");
const out = await exportAllData(input.userId, undefined, "https://foodable.test");
return { url: out.url ?? null, counts: out.counts };
"""


def archive_of(real: RealDb, user: str) -> bytes:
    return bytes(
        real.scalar(
            "select archive from public.export_archives where user_id = %s", (user,)
        )
    )


def files_of(archive: bytes) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        assert z.testzip() is None
        return {n: z.read(n).decode() for n in z.namelist()}


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, NOW)


async def test_the_same_rows_give_the_same_archive_and_link_as_typescript(
    seeded: RealDb, tmp_path: Path, frozen: None
) -> None:
    seed_history(seeded)
    # The goals' own clock stamp, fixed: TS's archive is recorded (``ts_recorded``).
    seeded.execute("update public.nutrition_goals set updated_at = %s", (NOW,))
    from_ts = ts(seeded, tmp_path, TS_EXPORT, now=NOW, secret=SECRET)
    ts_archive = archive_of(seeded, OWNER_ID)
    seeded.execute("delete from public.export_archives")

    result = await service.export_all_data(
        UserActor(OWNER_ID, HOUSEHOLD_ID), OWNER_ID, SECRET
    )

    assert archive_of(seeded, OWNER_ID) == ts_archive
    assert from_ts["url"] == f"https://foodable.test{result.download_path}"
    assert from_ts["counts"] == {
        "meals": 2,
        "water": 1,
        "weight": 1,
        "meal_items": 2,
        "goal_days": 2,
    }


async def test_the_csvs_keep_their_shapes(seeded: RealDb, frozen: None) -> None:
    """Each file pairs its timestamps with the zone; booleans are words, unknown is
    empty, text with a delimiter is quoted; goal days come oldest first."""
    seed_history(seeded)
    await service.export_all_data(UserActor(OWNER_ID, HOUSEHOLD_ID), OWNER_ID, SECRET)
    files = files_of(archive_of(seeded, OWNER_ID))
    assert list(files) == list(service.EXPORT_ARCHIVE_FILES)
    assert files["meals.csv"].splitlines()[0] == ",".join(service.MEALS_CSV_COLUMNS)
    assert files["meals.csv"].split("\n")[1:] == [
        f"{MEAL_1},2026-11-29 07:30:00,America/New_York,breakfast,"
        '"Eggs, ""scrambled""",286,25.2,1.4,19,,0.8,0,,"line one',
        'line two"',
        f"{MEAL_2},2026-11-29 18:59:59,America/New_York,,Crème brûlée,311,4,"
        "30.25,18,0,28,14,95,",
    ]
    assert files["weight.csv"].split("\n")[1] == (
        "00000000-0000-4000-8000-0e0000000401,2026-11-28 06:00:00,America/New_York,"
        "81647,180,lb,"
    )
    assert files["goal_days.csv"].split("\n")[1].startswith("2026-11-27,2600,")
    assert files["goal_days.csv"].split("\n")[2].startswith("2026-12-25,3000,")
    assert files["profile.csv"].split("\n")[1] == (
        "America/New_York,lb,,true,false,2026-01-01 22:04:05,2026-11-01 07:00:00"
    )
    assert (
        files["goals.csv"]
        .split("\n")[1]
        .startswith('2100,140,,,,,,300,,,"Cut, slowly",,2026-11-01,')
    )


async def test_an_empty_account_gets_no_archive(seeded: RealDb, frozen: None) -> None:
    result = await service.export_all_data(
        UserActor(MEMBER_ID, HOUSEHOLD_ID), MEMBER_ID, SECRET
    )
    assert result.download_path is None
    assert seeded.scalar("select count(*) from public.export_archives") == 0


async def test_a_lone_profile_row_still_ships_every_file(
    seeded: RealDb, frozen: None
) -> None:
    seeded.execute("insert into public.profiles (user_id) values (%s)", (MEMBER_ID,))
    result = await service.export_all_data(
        UserActor(MEMBER_ID, HOUSEHOLD_ID), MEMBER_ID, SECRET
    )
    assert result.download_path is not None
    files = files_of(archive_of(seeded, MEMBER_ID))
    assert files["meals.csv"] == ",".join(service.MEALS_CSV_COLUMNS)
    assert "expressed in UTC" in files["README.txt"]


# The parser the import widget inlines (packages/widgets import-meals.html), as the
# web ships it now, and the widget's column mapping.
WIDGET_PARSE = """
const { parseCsv, findColumn, parseNumber, isBlankCell } = await import(
    web + "/src/view/lib/csv.ts"
);
const t = parseCsv(input.csv);
const col = (name) => findColumn(t.headers, [name]);
const text = ["id", "logged_at", "timezone", "meal_type", "description", "notes"];
const numbers = ["calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g",
    "alcohol_g", "caffeine_mg"];
return t.rows.map((row, i) => {
    const out = { source_line: t.sourceLines[i] };
    for (const name of text) {
        const at = col(name);
        if (at >= 0 && !isBlankCell(row[at])) {
            out[name === "id" ? "source_id" : name] = row[at].trim();
        }
    }
    for (const name of numbers) {
        const v = parseNumber(row[col(name)], t.decimalSeparator);
        if (v !== null) out[name] = v;
    }
    return out;
});
"""


async def test_meals_csv_re_imports_as_a_no_op(seeded: RealDb, frozen: None) -> None:
    """The widget's parse of the api's meals.csv, imported back by the api, finds
    every meal already there by its id and writes nothing."""
    seed_history(seeded)
    await service.export_all_data(UserActor(OWNER_ID, HOUSEHOLD_ID), OWNER_ID, SECRET)
    meals_csv = files_of(archive_of(seeded, OWNER_ID))["meals.csv"]
    rows = bun_live(WIDGET_PARSE, {"csv": meals_csv})
    assert [r["source_id"] for r in rows] == [MEAL_1, MEAL_2]
    assert rows[0]["notes"] == "line one\nline two"
    before = seeded.rows("select * from public.meals order by id")
    result = await service.import_meals(
        UserActor(OWNER_ID, HOUSEHOLD_ID),
        OWNER_ID,
        service.BulkImport(
            meals=[service.ImportRow(**r) for r in rows],
            expected_row_count=len(rows),
        ),
    )
    assert isinstance(result, service.ImportResult)
    assert result.summary["created"] == 0
    assert result.summary["deduplicated"] == 2
    assert seeded.rows("select * from public.meals order by id") == before


async def test_a_meal_pre_logged_a_month_ahead_exports_and_re_imports(
    seeded: RealDb, frozen: None
) -> None:
    """The export holds a meal 30 days ahead and the importer, whose future
    limit is a year, takes it back once it is gone."""
    seed_history(seeded)
    ahead = await service.insert_meal(
        UserActor(OWNER_ID, HOUSEHOLD_ID),
        OWNER_ID,
        service.MealWrite(
            description="Stew",
            meal_type="dinner",
            calories=500,
            logged_at="2026-12-30T18:00:00.000Z",
        ),
    )
    await service.export_all_data(UserActor(OWNER_ID, HOUSEHOLD_ID), OWNER_ID, SECRET)
    meals_csv = files_of(archive_of(seeded, OWNER_ID))["meals.csv"]
    rows = bun_live(WIDGET_PARSE, {"csv": meals_csv})
    assert [r["source_id"] for r in rows] == [MEAL_1, MEAL_2, ahead.meal["id"]]
    seeded.execute("delete from public.meals where id = %s", (ahead.meal["id"],))
    result = await service.import_meals(
        UserActor(OWNER_ID, HOUSEHOLD_ID),
        OWNER_ID,
        service.BulkImport(
            meals=[service.ImportRow(**r) for r in rows],
            expected_row_count=len(rows),
        ),
    )
    assert isinstance(result, service.ImportResult)
    assert (result.summary["created"], result.summary["deduplicated"]) == (1, 2)
    assert seeded.rows(
        "select to_char(logged_at at time zone 'UTC', 'YYYY-MM-DD\"T\"HH24:MI'), "
        "description from public.meals where id <> all(%s) order by logged_at",
        ([MEAL_1, MEAL_2],),
    ) == [("2026-12-30T18:00", "Stew")]


async def test_an_import_row_a_year_ahead_is_taken_and_one_further_out_is_refused(
    seeded: RealDb, frozen: None
) -> None:
    """The importer's future limit is 365 days, not 48 hours."""
    actor = UserActor(OWNER_ID, HOUSEHOLD_ID)
    rows = [
        service.ImportRow(
            description="Near", meal_type="dinner", calories=400,
            logged_at="2027-11-20T18:00:00Z", source_line=1,
        ),
        service.ImportRow(
            description="Far", meal_type="dinner", calories=400,
            logged_at="2028-02-01T18:00:00Z", source_line=2,
        ),
    ]  # fmt: skip
    result = await service.import_meals(
        actor, OWNER_ID, service.BulkImport(meals=rows, expected_row_count=2)
    )
    assert isinstance(result, service.ImportResult)
    assert result.summary["created"] == 1
    assert [r["status"] for r in result.results] == ["created", "failed"]
    assert result.results[1]["error"]["message"] == (
        'logged_at is invalid ("2028-02-01T18:00:00Z"): '
        "more than 365 days in the future"
    )


@pytest.mark.usefixtures("prelog_clock")
async def test_an_import_row_on_the_last_day_a_meal_may_be_logged_is_taken_at_any_hour(
    seeded: RealDb,
) -> None:
    """F9: import's future limit is the manual write's, by local calendar day,
    so a meal logged at 20:00 on the last allowed day (2027-12-12 in New York,
    after 365 x 24 h from now) re-imports; the next day is refused."""
    seeded.execute(
        "insert into public.profiles (user_id, timezone) values (%s, %s) "
        "on conflict (user_id) do update set timezone = excluded.timezone",
        (OWNER_ID, "America/New_York"),
    )
    rows = [
        service.ImportRow(
            description="Last day", meal_type="dinner", calories=400,
            logged_at="2027-12-12T20:00:00", source_line=1,
        ),
        service.ImportRow(
            description="Day after", meal_type="dinner", calories=400,
            logged_at="2027-12-13T08:00:00", source_line=2,
        ),
    ]  # fmt: skip
    result = await service.import_meals(
        PRELOG_ACTOR, OWNER_ID, service.BulkImport(meals=rows, expected_row_count=2)
    )
    assert isinstance(result, service.ImportResult)
    assert [r["status"] for r in result.results] == ["created", "failed"]
    assert result.results[1]["error"]["message"] == (
        'logged_at is invalid ("2027-12-13T08:00:00"): more than 365 days in the future'
    )
    assert seeded.scalar("select count(*) from public.meals") == 1


async def test_a_bare_carriage_return_is_quoted_and_re_imports_whole(
    seeded: RealDb, frozen: None
) -> None:
    """TS's ``csvEscape`` quoted a field holding ``/[",\\r\\n]/``, so a note with
    a bare CR stays one field: the widget's parse reads it back whole and the
    re-import finds the meal already there."""
    seed_history(seeded)
    seeded.execute(
        "update public.meals set notes = %s where id = %s", ("one\rtwo", MEAL_1)
    )
    await service.export_all_data(UserActor(OWNER_ID, HOUSEHOLD_ID), OWNER_ID, SECRET)
    meals_csv = files_of(archive_of(seeded, OWNER_ID))["meals.csv"]
    assert ',"one\rtwo"' in meals_csv
    assert service.csv_escape("a\rb") == '"a\rb"'
    rows = bun_live(WIDGET_PARSE, {"csv": meals_csv})
    assert [r["source_id"] for r in rows] == [MEAL_1, MEAL_2]
    assert rows[0]["notes"] == "one\rtwo"
    before = seeded.rows("select * from public.meals order by id")
    result = await service.import_meals(
        UserActor(OWNER_ID, HOUSEHOLD_ID),
        OWNER_ID,
        service.BulkImport(
            meals=[service.ImportRow(**r) for r in rows],
            expected_row_count=len(rows),
        ),
    )
    assert isinstance(result, service.ImportResult)
    assert result.summary["created"] == 0
    assert seeded.rows("select * from public.meals order by id") == before


async def test_the_household_token_exports_a_member_but_not_a_stranger(
    seeded: RealDb, frozen: None
) -> None:
    seed_history(seeded, MEMBER_ID)
    seeded.execute(
        "insert into public.profiles (user_id) values (%s)", (OTHER_OWNER_ID,)
    )
    household = HouseholdActor(HOUSEHOLD_ID)
    done = await service.export_all_data(household, MEMBER_ID, SECRET)
    assert done.download_path is not None
    assert archive_of(seeded, MEMBER_ID)[:4] == b"PK\x03\x04"
    # Row level security hides a stranger's rows from the token: nothing to export.
    stranger = await service.export_all_data(household, OTHER_OWNER_ID, SECRET)
    assert stranger.download_path is None
    # And the archive write itself refuses anyone outside the token's household.
    with pytest.raises(RuntimeError, match="not a household member"):
        await service.put_archive(household, OTHER_OWNER_ID, b"PK", 3600)
    assert (
        seeded.scalar(
            "select count(*) from public.export_archives where user_id = %s",
            (OTHER_OWNER_ID,),
        )
        == 0
    )


TS_SIGN = """
process.env.SESSION_SECRET = input.secret;
const { signExportToken } = await import(src + "/domain/export-link.ts");
const { resolveSessionSigningSecret } = await import(src + "/site-session.ts");
return input.users.map((u) => signExportToken(u.id, u.expires, resolveSessionSigningSecret()));
"""


async def test_a_link_typescript_signed_downloads_from_the_api(
    seeded: RealDb, tmp_path: Path
) -> None:
    """Same HMAC and expiry: TS's live link serves the archive; its expired one, a
    tampered one, a link for someone with no archive and a link for another
    household's person all answer the same bare 404."""
    seed_history(seeded)
    seeded.execute(
        "insert into public.profiles (user_id) values (%s)", (OTHER_OWNER_ID,)
    )
    for user in (OWNER_ID, OTHER_OWNER_ID):
        await service.export_all_data(UserActor(user, None), user, SECRET)
    owner_archive = archive_of(seeded, OWNER_ID)
    # Fixed expiries, so TS's recorded links (``ts_recorded``) stay live and dead.
    live, expired, nobody = ts(
        seeded,
        tmp_path,
        TS_SIGN,
        secret=SECRET,
        users=[
            {"id": OWNER_ID, "expires": LIVE_UNTIL_MS},
            {"id": OWNER_ID, "expires": 1_700_000_000_000},
            {"id": MEMBER_ID, "expires": LIVE_UNTIL_MS},
        ],
    )
    tampered = live.replace(OWNER_ID, OTHER_OWNER_ID)
    async with served(auth_app(seeded), seeded) as client:
        ok = await client.get(f"/exports/{live}")
        assert ok.status_code == 200
        assert ok.content == owner_archive
        assert ok.headers["content-type"] == "application/zip"
        assert ok.headers["content-disposition"] == (
            'attachment; filename="foodable-export.zip"'
        )
        assert ok.headers["cache-control"] == "no-store"
        assert ok.headers["referrer-policy"] == "no-referrer"
        assert ok.headers["x-robots-tag"] == "noindex"
        refusals: list[Any] = []
        for token in (expired, tampered, nobody, "not-valid"):
            res = await client.get(f"/exports/{token}")
            refusals.append((res.status_code, res.text, res.headers["content-type"]))
        assert set(refusals) == {(404, "Not found", "text/plain; charset=utf-8")}
        # HEAD answers as GET does, as Hono's does: status and headers, no body.
        head = await client.head(f"/exports/{live}")
        assert (head.status_code, head.headers["content-type"], head.content) == (
            200,
            "application/zip",
            b"",
        )
        gone = await client.head(f"/exports/{expired}")
        assert (gone.status_code, gone.content) == (404, b"")


async def test_the_sweep_deletes_only_expired_archives(seeded: RealDb) -> None:
    seeded.execute(
        "insert into public.export_archives (user_id, archive, expires_at) values "
        "(%s, '\\x01'::bytea, now() - interval '1 minute'), "
        "(%s, '\\x02'::bytea, now() + interval '1 minute')",
        (OWNER_ID, MEMBER_ID),
    )
    await service.sweep_expired_archives()
    left = seeded.rows("select user_id::text from public.export_archives")
    assert left == [(MEMBER_ID,)]
    assert await service.read_archive(MEMBER_ID) == b"\x02"
    assert await service.read_archive(OWNER_ID) is None


def test_the_export_sweep_runs_every_ten_minutes_with_no_first_run() -> None:
    nutrition_domain = next(d for d in DOMAINS if d.name == "nutrition")
    (job,) = nutrition_domain.jobs
    assert job.name == "export-sweep"
    assert job.every.total_seconds() == 600
    assert job.first_after.total_seconds() == 600


def test_the_link_signs_as_the_recorded_fixtures() -> None:
    """``tests/fixtures/export_links.json`` is what TS signs for fixed inputs."""
    fixture = json.loads(
        (Path(__file__).parents[2] / "fixtures" / "export_links.json").read_text()
    )
    secrets = {s["name"]: s["resolved_secret"] for s in fixture["secrets"]}
    for link in fixture["links"]:
        secret = secrets[link["secret"]]
        assert service.derive_export_signing_key(secret) == link["signing_key"]
        assert (
            service.sign_export_token(link["user_id"], link["expires_at_ms"], secret)
            == link["token"]
        )
        valid_before = fixture["verify"]["valid_before_ms"]
        assert (
            service.verify_export_token(link["token"], valid_before - 1, secret)
            == (link["user_id"])
        )
        assert service.verify_export_token(link["token"], valid_before, secret) is None


_TS_VERIFY = """
const { signExportToken, verifyExportToken, deriveExportSigningKey } = await import(
    server + "/src/domain/export-link.ts"
);
const { createHmac } = await import("node:crypto");
const secret = "x".repeat(40);
const handSigned = (userId, exp) => {
    const payload = `e1.${userId}.${exp}`;
    const mac = createHmac("sha256", deriveExportSigningKey(secret)).update(payload).digest("hex");
    return `${payload}.${mac}`;
};
const out = [];
for (const c of input.exp) {
    const [v, uid, , mac] = signExportToken(input.user, c.ms, secret).split(".");
    const token = [v, uid, c.form, mac].join(".");
    out.push({ token, ts: verifyExportToken(token, input.now, secret) });
}
for (const userId of input.users) {
    let signed;
    try {
        signed = signExportToken(userId, input.later, secret);
    } catch (e) {
        signed = null;
    }
    const token = handSigned(userId, Math.floor(input.later / 1000));
    out.push({ token, ts: verifyExportToken(token, input.now, secret), signed });
}
return out;
"""


def test_a_link_verifies_exactly_when_typescript_s_does() -> None:
    """``verifyExportToken`` reads the expiry with ``Number()`` and signs it back
    as ``String()``, so a link whose expiry is spelt another way (a sign, spaces,
    an exponent, hex) still verifies; its user id must be the whole segment."""
    exp = 4_102_444_800
    ms = exp * 1000
    forms = [str(exp), f" {exp}", f"+{exp}", f"{exp}e0", f"{exp}.0", f"\t{exp}\n",
             f"\u00a0{exp}\ufeff", f"\u2028{exp}", "0xf486a700", "0XF486A700",
             "41024448e2", "4.1024448e9", f"{exp}.5", f"{exp}e", f"++{exp}", "1e21",
             "1000000000000000000000", "1e+21", "Infinity", "-0", "0", "-1", " ",
             f"{exp}_", "0b11110100100001101010011100000000", "0o36441523400",
             f"0x{exp}", f"-0x{exp}", f"{exp}\u200b", f"\u3000{exp}"]  # fmt: skip
    cases = [{"form": f, "ms": ms} for f in forms]
    cases += [{"form": f, "ms": 1e24} for f in ("1e21", "1e+21", " 1e21 ")]
    cases += [{"form": f, "ms": 1e3} for f in ("1", "+1", "1e0")]  # expired
    users = [
        "00000000-0000-4000-8000-010000000001",
        "00000000-0000-4000-8000-01000000000A",
        "00000000-0000-4000-8000-010000000001\n",
        "\n00000000-0000-4000-8000-010000000001",
        "00000000-0000-4000-8000-0100000000\n1",
        "00000000-0000-4000-8000-01000000000g",
    ]
    want = bun_eval(
        _TS_VERIFY,
        {"exp": cases, "user": users[0], "users": users, "now": 0, "later": ms},
    )
    secret = "x" * 40
    got = [service.verify_export_token(w["token"], 0, secret) for w in want]
    assert [(w["token"], g, w["ts"]) for g, w in zip(got, want, strict=True)
            if g != w["ts"]] == []  # fmt: skip
    assert sum(w["ts"] is not None for w in want) > 10  # the forms are exercised
    for user, w in zip(users, want[len(cases) :], strict=True):
        try:
            signed: str | None = service.sign_export_token(user, ms, secret)
        except ValueError:
            signed = None
        assert signed == w["signed"], user


# ---- d3bb0311's foods-serving.test.ts, "the basis labels the per-100 columns and
# does not change logging": a per-100 ml food scales by ml, and grams turn into ml
# only through the food's own density.


def _logged(food: foods.Food, amount: float, unit: str) -> dict[str, Any]:
    return service.snapshot_food_item(
        service.MealItemSpec(food_id=food.id, amount=amount, unit=unit), food, 0
    )


def test_an_off_liquid_whose_basis_becomes_100_ml_logs_250_ml_like_250_g_before() -> (
    None
):
    before = foods.new_food(
        HOUSEHOLD_ID,
        "food",
        "Milk",
        calories=42,
        protein_g=3.4,
        nutrition_source="openfoodfacts",
    )
    by_grams = _logged(before, 250, "g")
    milk = {
        "name": "Milk",
        "serving": "100 g",
        "serving_size": None,
        "serving_quantity": None,
        "serving_quantity_unit": None,
        "calories": 42,
        "nutrition_basis": "100ml",
        "per_100": {
            "calories": 42,
            "protein_g": 3.4,
            "carbs_g": None,
            "fat_g": None,
            "fiber_g": None,
            "sugar_g": None,
            "saturated_fat_g": None,
            "alcohol_g": None,
        },
    }
    patch = foods.off_nutrition_patch_from_hit(before, milk) or {}
    assert patch.get("nutrition_basis") == "100ml"
    after = replace(before, nutrition_basis=patch["nutrition_basis"])
    by_ml = _logged(after, 250, "ml")
    assert by_grams["calories"] == 105
    assert service.sum_item_nutrients([by_ml]) == service.sum_item_nutrients([by_grams])
    assert by_ml["calories"] == 105
    # By weight, with no density, the ml are unknown rather than guessed.
    by_weight = _logged(after, 250, "g")
    assert by_weight["unknown"] is True
    assert by_weight["calories"] is None


def test_a_per_100_ml_food_logged_by_weight_scales_through_its_own_density() -> None:
    oil = foods.new_food(
        HOUSEHOLD_ID,
        "food",
        "Oil",
        calories=800,
        grams_per_ml=0.92,
        nutrition_basis="100ml",
    )
    # 92 g at 0.92 g/ml is 100 ml, not 92.
    assert _logged(oil, 92, "g")["calories"] == 800


def test_a_new_off_liquid_logged_in_ml_has_nutrition_not_unknown() -> None:
    half = foods.new_food(
        HOUSEHOLD_ID,
        "food",
        "Half & Half",
        calories=133.3,
        nutrition_basis="100ml",
        nutrition_source="openfoodfacts",
    )
    logged = _logged(half, 250, "ml")
    assert logged["unknown"] is False
    # 133.3 per 100 x 250 / 100.
    assert service.sum_item_nutrients([logged])["calories"] == 333.3


def test_a_food_with_no_basis_logs_unchanged() -> None:
    oats = foods.new_food(HOUSEHOLD_ID, "food", "Oats", calories=380)
    assert _logged(oats, 50, "g")["calories"] == 190


async def test_a_logged_meal_keeps_its_figures_after_the_usual_product_switches(
    seeded: RealDb,
) -> None:
    """d3bb0311 usual-products.test.ts: meal items are write-time snapshots."""
    from foodable_api.domains.foods.repository import FoodsStore

    egg = {
        "default_unit": "each",
        "carbs_g": 1,
        "fat_g": 10,
        "nutrition_source": "manual",
    }

    async def in_foods[T](fn: Callable[[FoodsStore], Awaitable[T]]) -> T:
        async with run(OWNER) as tx:
            return await fn(FoodsStore(tx))

    plain = await in_foods(
        lambda s: foods.insert_food(s, foods.new_food(HOUSEHOLD_ID, "food", "Hen eggs"))
    )
    kirkland = await in_foods(
        lambda s: foods.create_product(
            s, HOUSEHOLD_ID, plain.id, "Kirkland",
            {**egg, "calories": 140, "protein_g": 12, "grams_per_each": 50},
            make_usual=True,
        )
    )  # fmt: skip

    async def household_id() -> str:
        return HOUSEHOLD_ID

    logged = await service.log_meal(
        OWNER,
        OWNER_ID,
        service.MealWrite(description="Eggs"),
        [service.MealItemSpec(food_id=plain.id, amount=2, unit="each")],
        household_id,
        "create",
    )
    great_value = await in_foods(
        lambda s: foods.create_product(
            s, HOUSEHOLD_ID, plain.id, "Great Value",
            {**egg, "calories": 90, "protein_g": 8, "grams_per_each": 60},
        )
    )  # fmt: skip
    await in_foods(
        lambda s: foods.set_usual_product(s, HOUSEHOLD_ID, plain.id, great_value.id)
    )
    assert kirkland.id != great_value.id
    meal_id = logged.meal["id"]
    assert seeded.rows(
        "select calories::float8, protein_g::float8 from public.meals where id = %s",
        (meal_id,),
    ) == [(140, 12)]
    assert seeded.rows(
        "select calories::float8, protein_g::float8 from public.meal_items "
        "where meal_id = %s",
        (meal_id,),
    ) == [(140, 12)]


def test_a_quick_meal_s_calories_scale_to_a_whole_number_and_the_rest_to_2_places() -> (
    None
):
    # ``scaleMealTotals``: 333 kcal at 1 serving is 499.5 at 1.5, shown as 500.
    meal = {"calories": 333, "protein_g": 10.01, "servings": 1, "fiber_g": None}
    scaled = service.scale_meal_totals(meal, 1.5)
    assert (scaled["calories"], scaled["protein_g"], scaled["fiber_g"]) == (
        500, 15.02, None)  # fmt: skip


# Appended last: the module's recorded calls keep their place on the pinned clock.
async def test_two_concurrent_meals_with_one_key_store_one_row_and_both_answer_it(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A double submit (two tabs, a double click) of one meal. Both requests miss
    each other's row on their first read and both insert; the unique index refuses
    the loser, which answers with the winner's meal, as ``insertMeal`` did. One
    row, one created answer and one deduplicated."""
    real_by_key = repository.by_key
    both_looked = asyncio.Barrier(2)

    async def look_then_wait(
        tx: Any, user_id: str, key: str, context: str = "look up meal"
    ) -> Any:
        found = await real_by_key(tx, user_id, key, context)
        if context == "look up meal":
            await both_looked.wait()
        return found

    monkeypatch.setattr(repository, "by_key", look_then_wait)
    write = service.MealWrite(
        description="Toast", meal_type="breakfast", calories=200,
        logged_at="2026-11-30T08:00:00.000Z",
    )  # fmt: skip
    first, second = await asyncio.wait_for(
        asyncio.gather(
            service.insert_meal(OWNER, OWNER_ID, write),
            service.insert_meal(OWNER, OWNER_ID, write),
        ),
        timeout=30,
    )
    assert sorted([first.deduplicated, second.deduplicated]) == [False, True]
    assert first.meal["id"] == second.meal["id"]
    assert seeded.rows(
        "select description, calories from public.meals where user_id = %s",
        (OWNER_ID,),
    ) == [("Toast", 200)]


# ---- pre-logging: any day, Through, Delete this and later
#
# Pre-logging: a meal on any day up to a year ahead, a Through day that writes one
# meal per day under one ``log_batch_id``, and Delete this and later.
#
# The clock is frozen at Saturday 2026-12-12 15:00Z (the same day in UTC and in New
# York), so "+3 days" and "+400 days" are exact.


PRELOG_NOW = "2026-12-12T15:00:00.000Z"
PRELOG_ACTOR = UserActor(OWNER_ID, HOUSEHOLD_ID)


@pytest.fixture
def prelog_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, PRELOG_NOW)


async def _household() -> str:
    return HOUSEHOLD_ID


def _breakfast(logged_at: str | None = "2027-01-10T08:00:00.000Z", **kw: Any) -> Any:
    return service.MealWrite(
        description="Eggs and toast",
        meal_type="breakfast",
        calories=300,
        logged_at=logged_at,
        **kw,
    )


async def _range(
    write: service.MealWrite, through: str, items: Any = None
) -> service.Logged:
    return await service.log_meal(
        PRELOG_ACTOR, OWNER_ID, write, items, _household, "create", through=through
    )


def _days(real: RealDb) -> list[tuple[str, str | None, str | None]]:
    """(UTC day, batch id, idempotency key) of every meal, oldest first."""
    return [
        (str(r[0]), r[1], r[2])
        for r in real.rows(
            "select to_char(logged_at at time zone 'UTC', 'YYYY-MM-DD'), "
            "log_batch_id::text, idempotency_key from public.meals "
            "order by logged_at, id"
        )
    ]


def _count(real: RealDb) -> int:
    return int(real.scalar("select count(*) from public.meals"))


# ---- any day: log_meal three days ahead, 400 days ahead, water for tomorrow


@pytest.mark.usefixtures("prelog_clock")
async def test_log_meal_three_days_ahead_is_accepted_400_refused_and_water_tomorrow_refused(
    seeded: RealDb,
) -> None:
    """A meal takes +3 days and refuses +400; water still refuses
    tomorrow."""
    ahead = await call_tool(
        OWNER,
        "log_meal",
        {"meal_type": "dinner", "description": "Stew", "calories": 500,
         "logged_at": "2026-12-15"},
    )  # fmt: skip
    assert ahead.get("isError") is not True, text(ahead)
    assert text(ahead).startswith("Meal logged:")
    assert _days(seeded)[0][0] == "2026-12-15"
    far = await call_tool(
        OWNER,
        "log_meal",
        {"meal_type": "dinner", "description": "Stew", "calories": 500,
         "logged_at": "2028-01-16"},
    )  # fmt: skip
    assert far["isError"] is True
    assert "logged_at is more than a year ahead (2028-01-16)" in text(far)
    assert _count(seeded) == 1
    mcp = FastMCP("water")
    water_tools.register(mcp)
    tool = await mcp.get_tool("log_water")
    assert isinstance(tool, RecordedTool)
    with _as(OWNER):
        answered = await tool.run({"amount_ml": 250, "logged_at": "2026-12-13"})
    refused = (
        cast("SentAsRecorded", answered)
        .to_mcp_result()
        .model_dump(mode="json", by_alias=True, exclude_none=True)
    )
    assert refused["isError"] is True
    assert "logged_at is in the future (2026-12-13)" in text(refused)
    assert seeded.scalar("select count(*) from public.water_log") == 0


# ---- Through: one meal per day under one batch


@pytest.mark.usefixtures("prelog_clock")
async def test_through_over_five_days_writes_five_meals_with_one_batch_and_a_retry_writes_none(
    seeded: RealDb,
) -> None:
    """Five days, both ends included, one batch id, a key per
    day; the same call again answers the stored meals and writes nothing."""
    write = _breakfast(idempotency_key="k-1")
    first = await _range(write, "2027-01-14")
    assert first.deduplicated is False
    assert len(first.meal_ids) == 5
    assert first.meal["id"] == first.meal_ids[0]
    batch = first.log_batch_id
    assert batch is not None
    assert _days(seeded) == [
        ("2027-01-10", batch, "k-1:2027-01-10"),
        ("2027-01-11", batch, "k-1:2027-01-11"),
        ("2027-01-12", batch, "k-1:2027-01-12"),
        ("2027-01-13", batch, "k-1:2027-01-13"),
        ("2027-01-14", batch, "k-1:2027-01-14"),
    ]
    assert (
        seeded.scalar("select count(distinct logged_at::time) from public.meals") == 1
    )
    retry = await _range(write, "2027-01-14")
    assert retry.deduplicated is True
    assert retry.meal_ids == first.meal_ids
    assert retry.log_batch_id == batch
    assert _count(seeded) == 5


@pytest.mark.usefixtures("prelog_clock")
async def test_a_retry_whose_first_day_key_exists_answers_the_stored_batch_even_if_the_range_differs(
    seeded: RealDb,
) -> None:
    """The first day's key decides; a longer retry writes nothing."""
    first = await _range(_breakfast(idempotency_key="k-2"), "2027-01-12")
    longer = await _range(_breakfast(idempotency_key="k-2"), "2027-01-20")
    assert longer.deduplicated is True
    assert longer.meal_ids == first.meal_ids
    assert _count(seeded) == 3


@pytest.mark.usefixtures("prelog_clock")
async def test_a_key_that_already_wrote_a_later_day_refuses_the_whole_range(
    seeded: RealDb,
) -> None:
    """A range reusing a key whose copies cover only its later days is
    a different request, so nothing is written."""
    await _range(
        _breakfast("2027-01-12T08:00:00.000Z", idempotency_key="k-3"), "2027-01-13"
    )
    with pytest.raises(ApiError) as caught:
        await _range(
            _breakfast("2027-01-10T08:00:00.000Z", idempotency_key="k-3"), "2027-01-13"
        )
    assert "idempotency_key" in str(caught.value.detail)
    assert _count(seeded) == 2


@pytest.mark.usefixtures("prelog_clock")
async def test_a_keyless_range_replays_to_the_same_meals_and_a_one_day_meal_never_matches_it(
    seeded: RealDb,
) -> None:
    """With no key the content key carries `through`, so a
    one-day meal logged first does not swallow the range's first day, and a replay
    of the range still writes nothing."""
    one = await service.log_meal(
        PRELOG_ACTOR, OWNER_ID, _breakfast(), None, _household, "create"
    )
    assert one.log_batch_id is None
    assert one.meal_ids == (one.meal["id"],)
    ranged = await _range(_breakfast(), "2027-01-12")
    assert ranged.deduplicated is False
    assert len(ranged.meal_ids) == 3
    assert one.meal["id"] not in ranged.meal_ids
    assert _count(seeded) == 4
    replay = await _range(_breakfast(), "2027-01-12")
    assert replay.deduplicated is True
    assert replay.meal_ids == ranged.meal_ids
    assert _count(seeded) == 4


@pytest.mark.usefixtures("prelog_clock")
async def test_a_keyless_range_overlapping_an_earlier_identical_one_writes_a_fresh_batch(
    seeded: RealDb,
) -> None:
    """F7: with no key sent, an identical range that starts a day earlier and
    shares its later days is not a replay (its first day is new), so it writes
    every day as fresh meals under a new batch (identical meals are allowed) and
    leaves the first batch alone; repeating it writes nothing."""
    first = await _range(_breakfast("2027-01-10T08:00:00.000Z"), "2027-01-14")
    earlier = await _range(_breakfast("2027-01-09T08:00:00.000Z"), "2027-01-14")
    assert earlier.deduplicated is False
    assert len(earlier.meal_ids) == 6
    assert earlier.log_batch_id is not None
    assert earlier.log_batch_id != first.log_batch_id
    assert not set(earlier.meal_ids) & set(first.meal_ids)
    assert _count(seeded) == 11
    assert (
        seeded.scalar(
            "select count(*) from public.meals where log_batch_id = %s::uuid",
            (first.log_batch_id,),
        )
        == 5
    )
    replay = await _range(_breakfast("2027-01-09T08:00:00.000Z"), "2027-01-14")
    assert replay.deduplicated is True
    assert replay.meal_ids == earlier.meal_ids
    assert _count(seeded) == 11


@pytest.mark.usefixtures("prelog_clock")
async def test_a_keyless_range_logged_again_after_its_first_day_was_deleted_writes_every_day(
    seeded: RealDb,
) -> None:
    """F7: the same keyless range after its first day was deleted is a new log,
    not a refusal naming a key nobody sent: all five days exist again, as fresh
    meals under a new batch."""
    first = await _range(_breakfast(), "2027-01-14")
    await service.delete_meal_scoped(PRELOG_ACTOR, OWNER_ID, first.meal_ids[0], "one")
    assert _count(seeded) == 4
    again = await _range(_breakfast(), "2027-01-14")
    assert again.deduplicated is False
    assert len(again.meal_ids) == 5
    assert again.log_batch_id != first.log_batch_id
    assert _count(seeded) == 9


@pytest.mark.usefixtures("prelog_clock")
async def test_through_equal_to_the_day_writes_one_meal_with_no_batch(
    seeded: RealDb,
) -> None:
    """A one-day range is a plain meal under the plain key."""
    logged = await _range(_breakfast(idempotency_key="k-4"), "2027-01-10")
    assert logged.log_batch_id is None
    assert _days(seeded) == [("2027-01-10", None, "k-4")]


@pytest.mark.usefixtures("prelog_clock")
async def test_two_identical_keyless_log_meal_calls_still_make_one_meal(
    seeded: RealDb,
) -> None:
    """A plain one-day log_meal with the same content and time is a retry."""
    args = {"meal_type": "lunch", "description": "Soup", "calories": 300,
            "logged_at": "2026-12-12T12:00:00Z"}  # fmt: skip
    first = await call_tool(OWNER, "log_meal", args)
    second = await call_tool(OWNER, "log_meal", args)
    assert text(first).startswith("Meal logged:")
    assert text(second).startswith("Meal already logged (idempotent retry):")
    assert _count(seeded) == 1


@pytest.mark.usefixtures("prelog_clock")
async def test_two_concurrent_ranges_with_one_key_store_one_batch_and_both_answer_it(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both calls pass the first look; the second hits the unique index on day
    one, rolls back and answers the first call's meals."""
    real_keys = repository.existing_keys
    both_looked = asyncio.Barrier(2)

    async def look_then_wait(tx: Any, user_id: str, keys: Any) -> Any:
        found = await real_keys(tx, user_id, keys)
        await both_looked.wait()
        return found

    monkeypatch.setattr(repository, "existing_keys", look_then_wait)
    write = _breakfast(idempotency_key="k-5")
    first, second = await asyncio.wait_for(
        asyncio.gather(_range(write, "2027-01-12"), _range(write, "2027-01-12")),
        timeout=30,
    )
    assert sorted([first.deduplicated, second.deduplicated]) == [False, True]
    assert first.meal_ids == second.meal_ids
    assert _count(seeded) == 3


@pytest.mark.usefixtures("prelog_clock")
async def test_a_62_day_range_for_one_person_finishes_under_two_seconds(
    seeded: RealDb,
) -> None:
    """62 food-backed meals in one transaction."""
    started = time.perf_counter()
    logged = await _range(
        _breakfast("2027-01-01T08:00:00.000Z"),
        "2027-03-03",
        [service.MealItemSpec(food_id=EGGS, amount=2, unit="each")],
    )
    elapsed = time.perf_counter() - started
    assert len(logged.meal_ids) == 62
    assert _count(seeded) == 62
    assert seeded.scalar("select count(*) from public.meal_items") == 62
    assert elapsed < 2, elapsed


@pytest.mark.usefixtures("prelog_clock")
async def test_a_range_keeps_the_local_clock_time_through_a_daylight_saving_change(
    seeded: RealDb,
) -> None:
    """02:30 in New York exists on 2027-03-13 (07:30Z), is skipped on
    03-14 (lands on 03:30 EDT, 07:30Z) and exists again on 03-15 (06:30Z)."""
    seeded.execute(
        "insert into public.profiles (user_id, timezone) values (%s, "
        "'America/New_York')",
        (OWNER_ID,),
    )
    await _range(
        _breakfast("2027-03-13T07:30:00.000Z", idempotency_key="dst"), "2027-03-15"
    )
    stored = [
        str(r[0])
        for r in seeded.rows(
            "select to_char(logged_at at time zone 'UTC', 'YYYY-MM-DD\"T\"HH24:MI') "
            "from public.meals order by logged_at"
        )
    ]
    assert stored == ["2027-03-13T07:30", "2027-03-14T07:30", "2027-03-15T06:30"]


@pytest.mark.usefixtures("prelog_clock")
@pytest.mark.parametrize(
    ("logged_at", "through", "message"),
    [
        ("2027-01-10T08:00:00.000Z", "2027-01-09", "through must not be before the day"),
        ("2027-01-10T08:00:00.000Z", "2027-03-13", "through must be within 62 days of the day"),
        ("2027-01-10T08:00:00.000Z", "", "through must be a date (YYYY-MM-DD)"),
        ("2027-01-10T08:00:00.000Z", "2026-1-5", "through must be a date (YYYY-MM-DD)"),
        ("2027-01-10T08:00:00.000Z", "2026-02-30", "through must be a date (YYYY-MM-DD)"),
        ("2027-01-10T08:00:00.000Z", "0002-11-04", "through must be a date (YYYY-MM-DD)"),
        ("2027-01-10T08:00:00.000Z", "2026-12-31T23:59:60Z", "through must be a date (YYYY-MM-DD)"),
        ("2027-01-10T08:00:00.000Z", "9999-12-31", "through is more than a year ahead"),
        ("2027-12-10T08:00:00.000Z", "2027-12-14", "through is more than a year ahead"),
    ],
)  # fmt: skip
async def test_a_bad_through_is_refused_by_name_and_nothing_is_written(
    seeded: RealDb, logged_at: str, through: str, message: str
) -> None:
    """The printed awkward dates and the span limits."""
    with pytest.raises(ApiError) as caught:
        await _range(_breakfast(logged_at), through)
    assert str(caught.value.detail).startswith(message), caught.value.detail
    assert _count(seeded) == 0


@pytest.mark.usefixtures("prelog_clock")
async def test_a_range_with_no_logged_at_starts_today_at_the_clock_time(
    seeded: RealDb,
) -> None:
    """`through` with no `logged_at` starts today at the current local time."""
    logged = await _range(_breakfast(None), "2026-12-14")
    assert len(logged.meal_ids) == 3
    assert [d for d, _, _ in _days(seeded)] == [
        "2026-12-12",
        "2026-12-13",
        "2026-12-14",
    ]
    assert (
        seeded.scalar(
            "select to_char(min(logged_at) at time zone 'UTC', 'HH24:MI:SS') "
            "from public.meals"
        )
        == "15:00:00"
    )


# ---- Delete this and later


async def _batch(real: RealDb) -> list[str]:
    """Five meals on 2027-01-10 to 14 under one batch, oldest first, plus a second
    batch overlapping days 12 to 13 and a one-day meal on day 12."""
    first = await _range(_breakfast(idempotency_key="a"), "2027-01-14")
    await _range(
        _breakfast("2027-01-12T09:00:00.000Z", idempotency_key="b"), "2027-01-13"
    )
    await service.log_meal(
        PRELOG_ACTOR,
        OWNER_ID,
        _breakfast("2027-01-12T10:00:00.000Z"),
        None,
        _household,
        "create",
    )
    return list(first.meal_ids)


@pytest.mark.usefixtures("prelog_clock")
async def test_keyless_later_subrange_with_same_through_is_written_and_a_replay_is_not(
    seeded: RealDb,
) -> None:
    """A keyless range that starts later but ends on the same day as an earlier
    identical one is its own range (8 meals, two batches); only a true replay of the
    same range (same first day, same through) writes nothing."""
    first = await _range(_breakfast("2027-01-10T08:00:00.000Z"), "2027-01-14")
    later = await _range(_breakfast("2027-01-12T08:00:00.000Z"), "2027-01-14")
    assert later.deduplicated is False
    assert len(later.meal_ids) == 3
    assert later.log_batch_id != first.log_batch_id
    assert _count(seeded) == 8
    replay = await _range(_breakfast("2027-01-12T08:00:00.000Z"), "2027-01-14")
    assert replay.deduplicated is True
    assert replay.log_batch_id == later.log_batch_id
    assert _count(seeded) == 8


@pytest.mark.usefixtures("prelog_clock")
async def test_following_from_day_3_leaves_days_1_and_2_deletes_an_edited_day_4_and_another_batch(
    seeded: RealDb,
) -> None:
    """`following` removes this batch's meals on or after the day,
    the edited one included, and nothing else."""
    ids = await _batch(seeded)
    await service.update_meal(
        PRELOG_ACTOR, OWNER_ID, ids[3],
        service.MealPatch(description="Edited by hand", calories=999),
    )  # fmt: skip
    gone = await service.delete_meal_scoped(PRELOG_ACTOR, OWNER_ID, ids[2], "following")
    assert gone == ids[2:]
    left = seeded.rows(
        "select description, to_char(logged_at at time zone 'UTC', 'YYYY-MM-DD') "
        "from public.meals order by logged_at, id"
    )
    assert [(d, day) for d, day in left] == [
        ("Eggs and toast", "2027-01-10"),
        ("Eggs and toast", "2027-01-11"),
        ("Eggs and toast", "2027-01-12"),
        ("Eggs and toast", "2027-01-12"),
        ("Eggs and toast", "2027-01-13"),
    ]
    assert _count(seeded) == 5


@pytest.mark.usefixtures("prelog_clock")
async def test_scope_one_or_a_meal_with_no_batch_deletes_that_meal_only(
    seeded: RealDb,
) -> None:
    """`one` takes one meal of a batch; `following` on a batchless meal too."""
    ids = await _batch(seeded)
    assert await service.delete_meal_scoped(PRELOG_ACTOR, OWNER_ID, ids[1], "one") == [
        ids[1]
    ]
    single = seeded.scalar(
        "select id::text from public.meals where log_batch_id is null"
    )
    assert await service.delete_meal_scoped(
        PRELOG_ACTOR, OWNER_ID, single, "following"
    ) == [single]
    assert _count(seeded) == 6


@pytest.mark.usefixtures("prelog_clock")
async def test_a_meal_that_is_not_found_deletes_nothing(seeded: RealDb) -> None:
    """An unknown id, or another person's meal, is not found; nothing goes."""
    await _batch(seeded)
    other = "00000000-0000-4000-8000-0000000000aa"
    assert (
        await service.delete_meal_scoped(PRELOG_ACTOR, OWNER_ID, other, "following")
        == []
    )
    assert _count(seeded) == 8


@pytest.mark.usefixtures("prelog_clock")
@pytest.mark.parametrize(
    "awkward",
    [
        "",
        "0",
        "-1",
        "not-a-uuid",
        "00000000-0000-0000-0000-000000000000",
        "3F2504E0-4F89-11D3-9A0C-0305E82C3301",
        "id with space",
        "../x",
        "a" * 200,
    ],
)
async def test_every_awkward_id_is_not_found_and_deletes_nothing(
    seeded: RealDb, awkward: str
) -> None:
    """An id that is no uuid, or no meal of the person's, takes nothing, for both
    scopes, and does not reach the database as a uuid."""
    await _batch(seeded)
    for scope in ("one", "following"):
        assert (
            await service.delete_meal_scoped(PRELOG_ACTOR, OWNER_ID, awkward, scope)  # type: ignore[arg-type]
            == []
        )
    assert _count(seeded) == 8


@pytest.mark.usefixtures("prelog_clock")
async def test_a_person_s_following_delete_leaves_another_person_s_batch_meals(
    seeded: RealDb,
) -> None:
    """Only the acting person's own meals go, even for the same batch id."""
    ids = await _batch(seeded)
    batch = seeded.scalar(
        "select log_batch_id::text from public.meals where id = %s", (ids[0],)
    )
    seeded.execute(
        "insert into public.meals (user_id, description, meal_type, logged_at, "
        "log_batch_id, idempotency_key) values (%s, 'Max', 'lunch', "
        "'2027-01-13T12:00Z', %s, 'max-1')",
        (MEMBER_ID, batch),
    )
    await service.delete_meal_scoped(PRELOG_ACTOR, OWNER_ID, ids[2], "following")
    # The owner's days 3 to 5 went; the other person's meal in that batch stayed.
    assert (
        seeded.scalar(
            "select count(*) from public.meals where user_id = %s", (OWNER_ID,)
        )
        == 5
    )
    assert (
        seeded.scalar(
            "select count(*) from public.meals where user_id = %s", (MEMBER_ID,)
        )
        == 1
    )


@pytest.mark.usefixtures("prelog_clock")
async def test_the_mcp_following_delete_is_undone_to_exactly_days_3_to_5(
    seeded: RealDb,
) -> None:
    """The guard locks, records, then deletes the days; undo
    brings back exactly those, with their items."""
    seeded.execute("update public.household_members set agents_can_delete = true")
    first = await _range(
        _breakfast(idempotency_key="u"),
        "2027-01-14",
        [service.MealItemSpec(food_id=EGGS, amount=2, unit="each")],
    )
    ids = list(first.meal_ids)
    before = seeded.rows(
        "select to_jsonb(m) from public.meals m union all "
        "select to_jsonb(i) from public.meal_items i order by 1"
    )
    result = await call_tool(OWNER, "delete_meal", {"id": ids[2], "scope": "following"})
    assert result.get("isError") is not True, text(result)
    assert result["structuredContent"]["deleted"] == 3
    assert result["structuredContent"]["meal_ids"] == ids[2:]
    assert [d for d, _, _ in _days(seeded)] == ["2027-01-10", "2027-01-11"]
    assert seeded.scalar("select count(*) from public.meal_items") == 2
    action_id = seeded.scalar(
        "select id::text from public.agent_actions where tool = 'delete_meal'"
    )
    undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action_id))
    assert undone.status == "undone"
    assert (
        seeded.rows(
            "select to_jsonb(m) from public.meals m union all "
            "select to_jsonb(i) from public.meal_items i order by 1"
        )
        == before
    )


# ---- log_recipe_portion takes the same Through day


RECIPE = "00000000-0000-4000-8000-0f0000000a01"


async def _recipe_portion(arguments: dict[str, Any]) -> dict[str, Any]:
    mcp = FastMCP("recipes")
    recipe_tools.register(mcp)
    tool = await mcp.get_tool("log_recipe_portion")
    assert isinstance(tool, RecordedTool)
    with _as(OWNER):
        answered = await tool.run(arguments)
    return (
        cast("SentAsRecorded", answered)
        .to_mcp_result()
        .model_dump(mode="json", by_alias=True, exclude_none=True)
    )


def _seed_recipe(real: RealDb) -> None:
    real.execute(
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions, verification) values (%s, %s, %s, 'Omelette', 2, 'verified')",
        (RECIPE, HOUSEHOLD_ID, OWNER_ID),
    )
    real.execute(
        "insert into public.recipe_ingredients (id, household_id, recipe_id, kind, "
        "display_name, amount, unit, food_id) values "
        "('00000000-0000-4000-8000-0f0000000a02', %s, %s, 'food', 'Eggs', 4, 'each', %s)",
        (HOUSEHOLD_ID, RECIPE, EGGS),
    )


@pytest.mark.usefixtures("prelog_clock")
async def test_log_recipe_portion_through_writes_one_portion_a_day_in_one_batch(
    seeded: RealDb,
) -> None:
    """A recipe portion may be logged ahead and over a range."""
    _seed_recipe(seeded)
    done = await _recipe_portion(
        {"recipe_id": RECIPE, "portions": 1, "meal_type": "dinner",
         "logged_at": "2026-12-14T18:00:00.000Z", "through": "2026-12-16"},
    )  # fmt: skip
    assert done.get("isError") is not True, text(done)
    assert text(done).startswith("Meal logged:")
    assert "Logged 3 meals in one range (log_batch_id " in text(done)
    rows = _days(seeded)
    assert [r[0] for r in rows] == ["2026-12-14", "2026-12-15", "2026-12-16"]
    assert len({r[1] for r in rows}) == 1
    assert rows[0][1] is not None
    assert seeded.scalar("select count(*) from public.meal_items") == 3
    again = await _recipe_portion(
        {"recipe_id": RECIPE, "portions": 1, "meal_type": "dinner",
         "logged_at": "2026-12-14T18:00:00.000Z", "through": "2026-12-16"},
    )  # fmt: skip
    assert text(again).startswith("Meal already logged (idempotent retry):")
    assert _count(seeded) == 3


@pytest.mark.usefixtures("prelog_clock")
@pytest.mark.parametrize(
    ("portions", "message"),
    [
        (1000, "Error: portions must be 999 or less."),
        (0, "portions: Too small: expected number to be >0"),
    ],
)
async def test_log_recipe_portion_refuses_a_portion_of_zero_or_over_999(
    seeded: RealDb, portions: int, message: str
) -> None:
    """Refused by name, nothing written."""
    _seed_recipe(seeded)
    refused = await _recipe_portion(
        {"recipe_id": RECIPE, "portions": portions, "meal_type": "dinner"},
    )
    assert refused["isError"] is True
    assert message in text(refused)
    assert _count(seeded) == 0


# ---- pre-logging: history readers stop at today
#
# History readers stop at today: an explicit end in the future (a pre-logged
# meal can sit there now) is read as today, so a trend, a pattern or a summary never
# averages over days that have not happened.
#
# The clock is frozen at Saturday 2026-12-12 15:00Z.


async def _log_ahead(logged_at: str, description: str) -> None:
    done = await call_tool(
        OWNER,
        "log_meal",
        {"meal_type": "dinner", "description": description, "calories": 500,
         "logged_at": logged_at},
    )  # fmt: skip
    assert done.get("isError") is not True, text(done)


@pytest.mark.usefixtures("prelog_clock")
async def test_get_trends_with_a_future_end_ends_at_today(seeded: RealDb) -> None:
    """A trend asked to end next week ends today, and a pre-logged meal in
    between is not on its last day."""
    await _log_ahead("2026-12-11T18:00:00.000Z", "Soup")
    await _log_ahead("2026-12-15T18:00:00.000Z", "Stew")
    read = await call_tool(OWNER, "get_trends", {"end_date": "2027-03-01", "days": 7})
    shown = read["structuredContent"]
    assert shown["end_date"] == "2026-12-12"
    assert [d["date"] for d in shown["days"]][-2:] == ["2026-12-11", "2026-12-12"]
    assert shown["days"][-2]["calories"] == 500
    assert shown["days"][-1]["calories"] == 0


@pytest.mark.usefixtures("prelog_clock")
async def test_get_meal_patterns_with_a_future_end_reads_the_same_as_today(
    seeded: RealDb,
) -> None:
    """A pattern read to a future day answers as one read to today."""
    await _log_ahead("2026-12-11T18:00:00.000Z", "Soup")
    await _log_ahead("2026-12-15T18:00:00.000Z", "Stew")
    today = await call_tool(OWNER, "get_meal_patterns", {"end_date": "2026-12-12"})
    ahead = await call_tool(OWNER, "get_meal_patterns", {"end_date": "2027-03-01"})
    assert ahead.get("isError") is not True, text(ahead)
    assert text(ahead) == text(today)
    assert text(ahead).startswith(
        "Patterns — 2026-11-13 to 2026-12-12 (1 logged days of 30)"
    )


@pytest.mark.usefixtures("prelog_clock")
async def test_search_meals_finds_past_meals_only_never_a_pre_logged_one(
    seeded: RealDb,
) -> None:
    """A meal pre-logged after today is not a past meal: search_meals finds
    yesterday's soup and not next week's, even newest first with a limit of 1."""
    await _log_ahead("2026-12-11T18:00:00.000Z", "Soup")
    await _log_ahead("2026-12-15T18:00:00.000Z", "Soup")
    read = await call_tool(OWNER, "search_meals", {"queries": ["soup"], "limit": 1})
    assert read.get("isError") is not True, text(read)
    assert "2026-12-11" in text(read)
    assert "2026-12-15" not in text(read)
    assert text(read).startswith("Found 1 past meal")


@pytest.mark.usefixtures("prelog_clock")
async def test_get_nutrition_summary_with_a_future_end_ends_at_today(
    seeded: RealDb,
) -> None:
    """A summary over 12-01 to next March covers 12-01 to today, and the
    pre-logged meal is not in it."""
    await _log_ahead("2026-12-11T18:00:00.000Z", "Soup")
    await _log_ahead("2026-12-15T18:00:00.000Z", "Stew")
    read = await call_tool(
        OWNER,
        "get_nutrition_summary",
        {"start_date": "2026-12-01", "end_date": "2027-03-01"},
    )
    shown = read["structuredContent"]
    assert shown["end_date"] == "2026-12-12"
    assert shown["days_in_range"] == 12
    assert [d["date"] for d in shown["days"]] == ["2026-12-11"]


@pytest.mark.usefixtures("prelog_clock")
async def test_get_nutrition_summary_starting_after_today_says_those_days_have_not_happened(
    seeded: RealDb,
) -> None:
    """F8: a summary that starts after today answers plainly that the days
    have not happened yet and that a summary covers days up to today (named),
    never "between 2027-01-10 and 2026-12-12"; the pre-logged meal in it is
    not summarised."""
    await _log_ahead("2027-01-11T18:00:00.000Z", "Stew")
    read = await call_tool(
        OWNER,
        "get_nutrition_summary",
        {"start_date": "2027-01-10", "end_date": "2027-01-14"},
    )
    assert read.get("isError") is not True, text(read)
    assert text(read) == (
        "Nothing to summarise: 2027-01-10 to 2027-01-14 is after today "
        "(2026-12-12), so those days haven't happened yet. A summary covers days "
        "up to today, 2026-12-12."
    )
    shown = read["structuredContent"]
    assert shown["start_date"] == "2027-01-10"
    assert shown["end_date"] == "2027-01-14"
    assert shown["logged_days"] == 0
    assert shown["days"] == []
    assert shown["meals"] == []


@pytest.mark.usefixtures("prelog_clock")
async def test_two_following_deletes_with_a_same_day_batch_meal_do_not_deadlock(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Day 4 was moved by an edit onto day 3, an hour earlier; two `following`
    deletes tapping the two same-day meals overlap (a barrier holds each after its
    first lock): both finish, never `deadlock detected`."""
    r = await _range(
        _breakfast("2027-01-10T08:00:00.000Z", idempotency_key="d"), "2027-01-14"
    )
    ids = list(r.meal_ids)
    seeded.execute(
        "update public.meals set logged_at = '2027-01-12T07:00:00Z' where id = %s",
        (ids[3],),
    )
    barrier = asyncio.Barrier(2)

    def hold(real: Any) -> Any:
        async def locked(*args: Any, **kwargs: Any) -> Any:
            got = await real(*args, **kwargs)
            # the other delete may be waiting on our lock: carry on after 2 s
            with contextlib.suppress(TimeoutError, asyncio.BrokenBarrierError):
                await asyncio.wait_for(barrier.wait(), 2)
            return got

        return locked

    for name in ("lock_one", "lock_batch"):
        monkeypatch.setattr(repository, name, hold(getattr(repository, name)))
    results = await asyncio.gather(
        service.delete_meal_scoped(PRELOG_ACTOR, OWNER_ID, ids[2], "following"),
        service.delete_meal_scoped(PRELOG_ACTOR, OWNER_ID, ids[3], "following"),
        return_exceptions=True,
    )
    assert not any(isinstance(x, BaseException) for x in results)
    assert _count(seeded) == 2


@pytest.mark.usefixtures("prelog_clock")
async def test_two_following_deletes_racing_an_edit_that_moves_a_batch_meal_do_not_deadlock(
    seeded: RealDb,
) -> None:
    """The batch is locked in an order no edit can change. An open edit holds day
    2; delete A locks day 1 and waits on it; an edit then moves day 3 before day
    1; delete B starts. Ordered by time, B would take day 3 first and A would wait
    on B: `deadlock detected`. Both finish."""
    r = await _range(
        _breakfast("2027-01-10T08:00:00.000Z", idempotency_key="race"), "2027-01-12"
    )
    ids = list(r.meal_ids)
    edit = psycopg.connect(seeded.owner_url)
    try:
        edit.execute("update public.meals set notes = notes where id = %s", (ids[1],))
        a = asyncio.create_task(
            service.delete_meal_scoped(PRELOG_ACTOR, OWNER_ID, ids[0], "following")
        )
        await asyncio.sleep(0.5)
        # In a thread: with the fix, delete A may already hold day 3's row.
        move = asyncio.create_task(
            asyncio.to_thread(
                seeded.execute,
                "update public.meals set logged_at = '2027-01-09T08:00:00Z' "
                "where id = %s",
                (ids[2],),
            )
        )
        await asyncio.sleep(0.3)
        b = asyncio.create_task(
            service.delete_meal_scoped(PRELOG_ACTOR, OWNER_ID, ids[0], "following")
        )
        await asyncio.sleep(0.5)
        edit.commit()
    finally:
        edit.close()
    results = await asyncio.gather(a, b, move, return_exceptions=True)
    assert not any(isinstance(x, BaseException) for x in results), results
    # Days 1 and 2 are gone. Day 3 went with delete A if A locked it before the
    # move (ids are random), else it stays, moved before day 1.
    left = seeded.rows("select id::text from public.meals")
    assert left in ([], [(ids[2],)])


# ============================================================================
# Logging and editing a meal of foods while ``strict-macros`` is on: every food the
# meal names ends with calories, protein, carbs and fat, or the whole write is refused
# naming every food that lacks them; ``macros`` sent with an item are saved on its food
# first, and the meal reads them. A refusal leaves every table as it was. Again, an
# amount edit of the Today sheet and the other writers of a food's meal are not checked.
# ============================================================================

API = "/api/v1/nutrition"
AT = "2026-11-30T12:00:00.000Z"
FOUR = ["calories", "protein_g", "carbs_g", "fat_g"]
STEW = {
    "basis": "per_100g",
    "calories": "80",
    "protein_g": "6",
    "carbs_g": "9",
    "fat_g": "2",
}


async def signed_in(person: str = OWNER_ID) -> str:
    """A session made before a test reads the tables, so it is not a change."""
    return await create_session(person, None, None)


async def call(
    real: RealDb, method: str, path: str, body: Any = None, token: str | None = None
) -> Any:
    token = token or await signed_in()
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, f"{API}{path}", json=body)


def meal(items: list[dict[str, Any]], **over: Any) -> dict[str, Any]:
    return {
        "meal_type": "lunch",
        "description": "Lunch",
        "logged_at": AT,
        "items": items,
        **over,
    }


def stew(**over: Any) -> dict[str, Any]:
    return {"food_id": MYSTERY, "amount": 100, "unit": "g", **over}


def numbers(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select calories::float8, protein_g::float8, carbs_g::float8, fat_g::float8, "
        "nutrition_source from public.foods where id = %s",
        (food_id,),
    )[0]


# ---- a food that is short


async def test_a_meal_of_a_short_food_is_refused_naming_it_and_changes_nothing(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    token = await signed_in()
    before = table_state(seeded)
    res = await call(seeded, "POST", "/meals", meal([stew()]), token)
    assert res.status_code == 400, res.text
    body = res.json()
    assert body["code"] == "needs_macros"
    assert body["food_id"] == MYSTERY
    assert body["name"] == "Mystery stew"
    assert body["missing"] == FOUR
    assert table_state(seeded) == before


async def test_a_meal_of_a_short_food_is_logged_with_the_flag_off(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    res = await call(seeded, "POST", "/meals", meal([stew()]))
    assert res.status_code == 201, res.text
    assert numbers(seeded, MYSTERY) == (None, None, None, None, None)


async def test_every_short_food_of_the_meal_is_named_not_only_the_first(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    token = await signed_in()
    before = table_state(seeded)
    res = await call(
        seeded,
        "POST",
        "/meals",
        meal(
            [
                {"food_id": EGGS, "amount": 1, "unit": "each"},
                stew(),
                {"name": "Lentils", "amount": 50, "unit": "g"},
            ]
        ),
        token,
    )
    assert res.status_code == 400, res.text
    names = [f["name"] for f in res.json()["foods"]]
    assert sorted(names) == ["Lentils", "Mystery stew"]
    assert table_state(seeded) == before


async def test_a_meal_of_foods_that_have_numbers_is_logged_while_the_flag_is_on(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    res = await call(
        seeded, "POST", "/meals", meal([{"food_id": EGGS, "amount": 2, "unit": "each"}])
    )
    assert res.status_code == 201, res.text
    assert res.json()["meal"]["calories"] == 143


@pytest.mark.parametrize("strict", [False, True], ids=["flag off", "flag on"])
async def test_free_text_with_no_foods_and_no_numbers_is_logged_only_while_the_flag_is_off(
    seeded: RealDb, strict: bool
) -> None:
    """With the flag on it is a quick log with none of its four macros: refused, as
    one with fewer than four is, since a meal with no items could never be given any."""
    set_strict_macros(seeded, strict)
    before = table_state(seeded)
    res = await call(
        seeded,
        "POST",
        "/meals",
        {"meal_type": "lunch", "description": "Soup", "logged_at": AT},
    )
    if strict:
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "needs_macros"
        assert res.json()["missing"] == ["calories", "protein_g", "carbs_g", "fat_g"]
        assert table_state(seeded) == before
    else:
        assert res.status_code == 201, res.text
        assert res.json()["meal"]["items"] == []


# ---- macros sent with an item


@pytest.mark.parametrize("strict", [True, False])
async def test_macros_sent_with_an_item_are_saved_and_the_meal_reads_them(
    seeded: RealDb, strict: bool
) -> None:
    set_strict_macros(seeded, strict)
    res = await call(seeded, "POST", "/meals", meal([stew(macros=STEW)]))
    assert res.status_code == 201, res.text
    assert numbers(seeded, MYSTERY) == (80, 6, 9, 2, "manual")
    assert res.json()["meal"]["calories"] == 80
    assert res.json()["meal"]["items"][0]["calories"] == 80


async def test_macros_for_a_food_that_has_numbers_are_ignored(seeded: RealDb) -> None:
    set_strict_macros(seeded, True)
    res = await call(
        seeded,
        "POST",
        "/meals",
        meal([{"food_id": EGGS, "amount": 2, "unit": "each", "macros": STEW}]),
    )
    assert res.status_code == 201, res.text
    assert numbers(seeded, EGGS) == (143, 12.6, 0.7, 9.5, "manual")


async def test_two_items_of_one_food_both_with_macros_save_the_first_ones(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    other = {**STEW, "calories": "999"}
    res = await call(
        seeded, "POST", "/meals", meal([stew(macros=STEW), stew(macros=other)])
    )
    assert res.status_code == 201, res.text
    assert numbers(seeded, MYSTERY) == (80, 6, 9, 2, "manual")


@pytest.mark.parametrize("strict", [True, False])
async def test_bad_macros_refuse_the_meal_and_change_nothing(
    seeded: RealDb, strict: bool
) -> None:
    set_strict_macros(seeded, strict)
    token = await signed_in()
    before = table_state(seeded)
    res = await call(
        seeded, "POST", "/meals", meal([stew(macros={**STEW, "carbs_g": "NaN"})]), token
    )
    assert res.status_code == 422, res.text
    assert res.json()["field"] == "carbs_g"
    assert table_state(seeded) == before


async def test_a_meal_that_fails_after_the_macros_keeps_none_of_them(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from foodable_api.domains.nutrition import service

    async def refuse(*_: Any, **__: Any) -> None:
        raise service.MealItemsError("Add at least one food or recipe item.")

    monkeypatch.setattr(service, "insert_meal", refuse)
    set_strict_macros(seeded, True)
    token = await signed_in()
    before = table_state(seeded)
    res = await call(
        seeded,
        "POST",
        "/meals",
        meal([stew(macros=STEW), {"name": "Lentils", "macros": STEW}]),
        token,
    )
    assert res.status_code == 422, res.text
    assert table_state(seeded) == before
    assert numbers(seeded, MYSTERY) == (None, None, None, None, None)


# ---- editing a meal's items


async def test_an_edit_that_adds_a_short_food_is_refused_and_the_meal_is_kept(
    seeded: RealDb,
) -> None:
    logged = await call(
        seeded, "POST", "/meals", meal([{"food_id": EGGS, "amount": 2, "unit": "each"}])
    )
    meal_id = logged.json()["meal"]["id"]
    set_strict_macros(seeded, True)
    token = await signed_in()
    before = table_state(seeded)
    res = await call(seeded, "PATCH", f"/meals/{meal_id}", {"items": [stew()]}, token)
    assert res.status_code == 400, res.text
    assert res.json()["food_id"] == MYSTERY
    assert table_state(seeded) == before


async def test_an_edit_with_macros_saves_them_and_rebuilds_the_meal(
    seeded: RealDb,
) -> None:
    logged = await call(
        seeded, "POST", "/meals", meal([{"food_id": EGGS, "amount": 2, "unit": "each"}])
    )
    meal_id = logged.json()["meal"]["id"]
    set_strict_macros(seeded, True)
    res = await call(
        seeded, "PATCH", f"/meals/{meal_id}", {"items": [stew(macros=STEW)]}
    )
    assert res.status_code == 200, res.text
    assert res.json()["meal"]["calories"] == 80
    assert numbers(seeded, MYSTERY) == (80, 6, 9, 2, "manual")


# ---- the right to edit foods


async def test_macros_need_the_right_to_edit_foods(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from foodable_api.core import permissions

    monkeypatch.setattr(
        permissions,
        "ROLE_ACTIONS",
        {
            role: tuple(a for a in actions if a != "food.edit")
            for role, actions in permissions.ROLE_ACTIONS.items()
        },
    )
    token = await signed_in()
    before = table_state(seeded)
    res = await call(seeded, "POST", "/meals", meal([stew(macros=STEW)]), token)
    assert res.status_code == 403, res.text
    assert table_state(seeded) == before
    plain = await call(seeded, "POST", "/meals", meal([stew()]), token)
    assert plain.status_code == 201, plain.text


# ---- an agent logs through the tool


async def test_an_agent_logging_a_short_food_is_told_what_to_do(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    answered = await call_tool(
        OWNER,
        "log_meal",
        {
            "meal_type": "lunch",
            "description": "Lunch",
            "items": [{"food_id": MYSTERY, "amount": 100, "unit": "g"}],
        },
    )
    assert answered["isError"] is True
    said = text(answered)
    assert said.startswith(
        "Error: Mystery stew needs its calories, protein, carbs and fat before it can "
        "be used."
    )
    assert f"food_id {MYSTERY}" in said
    assert "upsert_food" in said


async def test_an_agent_updating_a_meal_with_a_short_food_is_refused(
    seeded: RealDb,
) -> None:
    first = await call_tool(
        OWNER,
        "log_meal",
        {
            "meal_type": "lunch",
            "description": "Lunch",
            "items": [{"food_id": EGGS, "amount": 2, "unit": "each"}],
        },
    )
    assert not first.get("isError")
    set_strict_macros(seeded, True)
    meal_id = seeded.scalar("select id::text from public.meals limit 1")
    answered = await call_tool(
        OWNER,
        "update_meal",
        {"id": meal_id, "items": [{"food_id": MYSTERY, "amount": 100, "unit": "g"}]},
    )
    assert answered["isError"] is True
    assert "Mystery stew needs its" in text(answered)


# ---- what is not checked


async def test_log_again_and_a_sheet_edit_work_on_a_food_without_numbers(
    seeded: RealDb,
) -> None:
    """A meal logged before the flag was on can be logged again and edited by its
    amounts: neither names a food afresh."""
    set_strict_macros(seeded, False)
    first = await call(seeded, "POST", "/meals", meal([stew()]))
    assert first.status_code == 201, first.text
    meal_id = first.json()["meal"]["id"]
    set_strict_macros(seeded, True)
    again = await call(
        seeded,
        "POST",
        f"/meals/{meal_id}/again",
        {"date": "2026-12-01", "submit_key": "again-1"},
    )
    assert again.status_code == 201, again.text
    item_id = seeded.scalar(
        "select id::text from public.meal_items where meal_id = %s", (meal_id,)
    )
    edit = await call(
        seeded,
        "POST",
        f"/meals/{meal_id}/sheet-edit",
        {
            "meal_type": "dinner",
            "logged_time": "12:30",
            "item_amounts": {item_id: 150},
        },
    )
    assert edit.status_code == 200, edit.text


# ---- the hint an agent follows leaves a per-100 ml food loggable


async def _tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """A tool of the foods or the nutrition domain, called as the owner."""
    mcp = FastMCP("both")
    foods_tools.register(mcp)
    nutrition_tools.register(mcp)
    found = await mcp.get_tool(name)
    assert isinstance(found, RecordedTool)
    with _as(OWNER):
        answered = await found.run(arguments)
    return (
        cast("SentAsRecorded", answered)
        .to_mcp_result()
        .model_dump(mode="json", by_alias=True, exclude_none=True)
    )


async def test_following_the_hint_for_a_per_100_ml_food_logs_it_again_with_totals(
    seeded: RealDb,
) -> None:
    """Milk has calories and protein per 100 ml and no carbs or fat. 200 ml is
    refused; the agent fills the two with ``upsert_food``, which keeps the basis the
    numbers are on; the same meal then logs with its totals."""
    seeded.execute(
        "update public.foods set carbs_g = null, fat_g = null where id = %s", (MILK,)
    )
    set_strict_macros(seeded, True)
    meal = {
        "meal_type": "lunch",
        "description": "Milk",
        "items": [{"food_id": MILK, "amount": 200, "unit": "ml"}],
    }
    refused = await _tool("log_meal", meal)
    assert refused["isError"] is True
    said = text(refused)
    assert "Milk needs its carbs and fat" in said
    assert "per 100 ml" in said
    saved = await _tool("upsert_food", {"food_id": MILK, "carbs_g": 4.8, "fat_g": 3.6})
    assert saved.get("isError") is not True, text(saved)
    assert (
        seeded.scalar("select nutrition_basis from public.foods where id = %s", (MILK,))
        == "100ml"
    )
    again = await _tool("log_meal", meal)
    assert again.get("isError") is not True, text(again)
    assert "Nutrition unknown" not in text(again)
    totals = seeded.rows(
        "select calories::float8, protein_g::float8, carbs_g::float8, fat_g::float8 "
        "from public.meals"
    )
    assert totals == [(128.0, 6.8, 9.6, 7.2)]


# ---------------------------------------------------------------------------
# A quick log: a description and typed totals, no items. It makes a reusable food and
# its meal gets one item of it. Each test runs ``service.log_meal``, or the tool and
# the route that call it, against real Postgres with ``strict-macros`` on or off.


QUICK_AT = "2026-12-12T12:00:00.000Z"
TYPED_FOUR: dict[str, Any] = {
    "calories": 612.4,
    "protein_g": 31.25,
    "carbs_g": 60.0,
    "fat_g": 24.0,
}


async def _quick_household() -> str:
    return HOUSEHOLD_ID


def _write(description: str = "Mum's lasagne", **totals: Any) -> service.MealWrite:
    return service.MealWrite(
        description=description,
        meal_type="dinner",
        logged_at=QUICK_AT,
        **(totals or TYPED_FOUR),
    )


async def _quick(description: str = "Mum's lasagne", **totals: Any) -> service.Logged:
    return await service.log_meal(
        OWNER, OWNER_ID, _write(description, **totals), None, _quick_household
    )


def _plain(row: tuple[Any, ...]) -> tuple[Any, ...]:
    """A row with its numerics as the floats a test writes."""
    return tuple(float(v) if isinstance(v, Decimal) else v for v in row)


def _foods(real: RealDb, name: str) -> list[tuple[Any, ...]]:
    return [_plain(r) for r in _food_rows(real, name)]


def _food_rows(real: RealDb, name: str) -> list[tuple[Any, ...]]:
    return real.rows(
        "select id::text, name, calories, protein_g, carbs_g, fat_g, fiber_g, "
        "sugar_g, alcohol_g, caffeine_mg, grams_per_each, default_unit, "
        "nutrition_basis, nutrition_source, quick_logged, concept, archived_at "
        "from public.foods where household_id = %s and name = %s order by id",
        (HOUSEHOLD_ID, name),
    )


@pytest.mark.parametrize("strict", [False, True])
async def test_four_typed_macros_make_a_food_and_log_one_each_of_it(
    seeded: RealDb, strict: bool
) -> None:
    set_strict_macros(seeded, strict)
    logged = await _quick()

    (food,) = _foods(seeded, "Mum's lasagne")
    assert food[2:11] == (612.4, 31.25, 60, 24, None, None, None, None, 100)
    assert food[11:15] == ("each", "100g", "manual", True)
    assert food[15] is None  # a quick log's concept stays empty
    (meal,) = seeded.rows(
        "select description, calories, protein_g, carbs_g, fat_g, fiber_g, servings "
        "from public.meals where id = %s",
        (logged.meal["id"],),
    )
    assert _plain(meal) == ("Mum's lasagne", 612, 31.25, 60, 24, None, None)
    (item,) = seeded.rows(
        "select food_id::text, recipe_id, label, amount, unit, grams, portions, "
        "calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, alcohol_g, "
        "caffeine_mg, typed_totals from public.meal_items where meal_id = %s",
        (logged.meal["id"],),
    )
    assert _plain(item) == (
        food[0], None, "Mum's lasagne", 1, "each", None, None,
        612.4, 31.25, 60, 24, None, None, None, None, True,
    )  # fmt: skip


def _meals(real: RealDb) -> list[tuple[Any, ...]]:
    return [
        _plain(r)
        for r in real.rows(
            "select description, calories, protein_g, carbs_g, fat_g, fiber_g, "
            "sugar_g, alcohol_g, caffeine_mg, servings, idempotency_key "
            "from public.meals order by logged_at, id"
        )
    ]


def _quick_count(real: RealDb, table: str) -> int:
    return int(real.scalar(f"select count(*) from public.{table}"))  # noqa: S608


FEWER: list[dict[str, float]] = [
    {"calories": 450},
    {"calories": 450, "protein_g": 12},
    {"calories": 0},
    {"protein_g": 12, "carbs_g": 30, "fat_g": 4},
    {"calories": 450, "protein_g": 12, "carbs_g": 30, "fiber_g": 3},
]


@pytest.mark.parametrize("totals", FEWER)
async def test_fewer_than_four_macros_with_the_flag_off_log_a_totals_only_meal(
    seeded: RealDb, totals: dict[str, float]
) -> None:
    set_strict_macros(seeded, False)
    foods_before = _quick_count(seeded, "foods")
    logged = await _quick("Snack bar", **totals)

    assert _quick_count(seeded, "foods") == foods_before
    assert _quick_count(seeded, "meal_items") == 0
    assert not logged.meal.get("items")
    (meal,) = _meals(seeded)
    typed = {**dict.fromkeys(service.NUTRIENTS), **totals}
    assert meal[:9] == ("Snack bar", *typed.values())
    assert meal[9] is None


@pytest.mark.parametrize("totals", FEWER)
async def test_fewer_than_four_macros_with_the_flag_on_are_refused_and_write_nothing(
    seeded: RealDb, totals: dict[str, float]
) -> None:
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    with pytest.raises(ApiError) as refused:
        await _quick("Snack bar", **totals)

    assert refused.value.code == Code.needs_macros
    absent = [k for k in foods.MACRO_KEYS if k not in totals]
    assert refused.value.ext["missing"] == absent
    assert refused.value.ext["food_id"] is None
    assert refused.value.ext["name"] == "Snack bar"
    assert refused.value.ext["foods"] == [
        {"food_id": None, "name": "Snack bar", "missing": absent}
    ]
    assert table_state(seeded) == before


@pytest.mark.parametrize(
    ("description", "name"),
    [
        ("  Snack bar  ", "Snack bar"),
        ("word " * 30, ("word " * 20).strip()),
        ("Snack\\u0020bar", "Snack bar"),
    ],
)
async def test_the_refusal_names_the_food_the_quick_log_would_have_made(
    seeded: RealDb, description: str, name: str
) -> None:
    set_strict_macros(seeded, True)
    with pytest.raises(ApiError) as refused:
        await _quick(description, calories=450)

    assert refused.value.ext["name"] == name
    assert refused.value.ext["foods"][0]["name"] == name


async def test_a_typed_zero_is_a_number_and_a_nutrient_not_typed_stays_unknown(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    logged = await _quick(
        "Black coffee", calories=0, protein_g=0, carbs_g=0, fat_g=0, caffeine_mg=0
    )

    (food,) = _foods(seeded, "Black coffee")
    assert food[2:10] == (0, 0, 0, 0, None, None, None, 0)
    (item,) = seeded.rows(
        "select calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, alcohol_g, "
        "caffeine_mg from public.meal_items where meal_id = %s",
        (logged.meal["id"],),
    )
    assert _plain(item) == (0, 0, 0, 0, None, None, None, 0)
    (meal,) = _meals(seeded)
    assert meal[1:9] == (0, 0, 0, 0, None, None, None, 0)


async def test_a_quick_log_s_meal_keeps_the_whole_description_and_the_totals_as_typed(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    long_text = "Chicken and rice, " * 40 + "the end"
    await _quick(
        long_text,
        calories=2.5,
        protein_g=0.05,
        carbs_g=10.005,
        fat_g=1.25,
        fiber_g=0.35,
    )

    (meal,) = _meals(seeded)
    assert meal[0] == long_text
    # Calories are stored whole as ever; the rest stay as typed, not rounded again.
    assert meal[1:9] == (3, 0.05, 10.005, 1.25, 0.35, None, None, None)


NAME_CASES: list[tuple[str, str]] = [
    ("  Mum's lasagne  ", "Mum's lasagne"),
    ("a" * 100, "a" * 100),
    ("a" * 101, "a" * 100),
    ("word " * 30, ("word " * 20).strip()),
    ("x" * 98 + " yz and more", "x" * 98),
    ("x" * 99 + " yz and more", "x" * 99),
    ("y" * 100 + " tail", "y" * 100),
    ("😀" * 60, "😀" * 50),
    ("a" + "😀" * 60, "a" + "😀" * 49),
    ("é" * 100 + "z", "é" * 100),
    ("字" * 150, "字" * 100),
    ("ok " + "👨‍👩‍👧‍👦" * 20, "ok"),
    ("z" * 99 + "\u200d" + "q" * 20, "z" * 99),
    ("aa" + "👨‍👩‍👧‍👦" * 20, "aa" + "👨‍👩‍👧‍👦" * 8 + "👨‍👩‍👧"),
]


@pytest.mark.parametrize(("description", "name"), NAME_CASES)
def test_a_description_names_its_food_by_its_first_hundred_units_cut_at_a_space(
    description: str, name: str
) -> None:
    assert service.quick_log_name(description) == name
    assert js_length(service.quick_log_name(description)) <= 100


@pytest.mark.parametrize("empty", ["", "   ", "\u3000\n\t"])
def test_a_description_with_nothing_in_it_names_no_food(empty: str) -> None:
    with pytest.raises(ApiError) as refused:
        service.quick_log_name(empty)
    assert refused.value.code == Code.invalid_input
    assert refused.value.detail == "Enter a food name."


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("Lasagne \ud800 for two", "Lasagne \ufffd for two"),
        ("Lasagne \\ud83d\\ude00 night", "Lasagne \U0001f600 night"),
        ("Lasagne \\ud83d night", "Lasagne \ufffd night"),
    ],
)
async def test_a_description_s_stray_surrogates_are_stored_as_the_meal_stores_them(
    seeded: RealDb, typed: str, stored: str
) -> None:
    """A lone half of a pair is stored as U+FFFD and a pair typed as two escapes
    joins, in the meal and in the food named after it: the same text both ways."""
    logged = await _quick(typed)

    (meal,) = _meals(seeded)
    assert meal[0] == stored
    (food,) = _foods(seeded, stored)
    assert food[0] == str(logged.meal["items"][0]["food_id"])


QUICK_RECIPE = "00000000-0000-4000-8000-0f0000000a41"
SUPPLY = "00000000-0000-4000-8000-0f0000000041"
ARCHIVED = "00000000-0000-4000-8000-0f0000000042"
PRODUCT = "00000000-0000-4000-8000-0f0000000043"


def _seed_lookalikes(real: RealDb) -> None:
    """A supply, an archived food, an alias of Eggs and a brandless product, each
    named so a quick log of that name meets it."""
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, carbs_g, fat_g, nutrition_basis, nutrition_source, "
        "archived_at) values "
        "(%(supply)s, %(h)s, 'supply', 'Foil', 'foil', null, null, null, null, "
        "null, null, null), "
        "(%(old)s, %(h)s, 'food', 'Old jam', 'old jam', 250, 0.5, 60, 0.1, '100g', "
        "'manual', now()), "
        "(%(pb)s, %(h)s, 'food', 'Peanut butter', 'peanut butter', 588, 25, 20, 50, "
        "'100g', 'manual', null)",
        {"supply": SUPPLY, "old": ARCHIVED, "pb": PRODUCT, "h": HOUSEHOLD_ID},
    )
    real.execute(
        "insert into public.food_aliases (household_id, food_id, alias) values "
        "(%s, %s, 'hen eggs')",
        (HOUSEHOLD_ID, EGGS),
    )


def _everything_but_the_meals(real: RealDb) -> dict[str, tuple[int, str]]:
    state = table_state(real)
    return {k: v for k, v in state.items() if k not in ("meals", "meal_items")}


QUICK_FOUR = {"calories": 410, "protein_g": 9, "carbs_g": 52, "fat_g": 18}


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("description", "reused"),
    [
        ("Eggs", EGGS),
        ("  eggs  ", EGGS),
        ("Hen eggs", EGGS),
        ("Mystery stew", MYSTERY),
        ("Peanut butter", PRODUCT),
    ],
)
async def test_a_description_naming_a_live_food_reuses_it_and_never_changes_it(
    seeded: RealDb, strict: bool, description: str, reused: str
) -> None:
    _seed_lookalikes(seeded)
    set_strict_macros(seeded, strict)
    before = table_state(seeded)
    foods_before = {k: v for k, v in before.items() if k not in ("meals", "meal_items")}
    logged = await _quick(description, **QUICK_FOUR)

    assert _everything_but_the_meals(seeded) == foods_before
    (item,) = seeded.rows(
        "select food_id::text, amount, unit, calories, typed_totals "
        "from public.meal_items where meal_id = %s",
        (logged.meal["id"],),
    )
    assert _plain(item) == (reused, 1, "each", 410, True)
    assert _meals(seeded)[0][0] == description


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("description", "other"), [("Foil", SUPPLY), ("Old jam", ARCHIVED)]
)
async def test_a_description_naming_a_supply_or_an_archived_food_makes_its_own_food(
    seeded: RealDb, strict: bool, description: str, other: str
) -> None:
    _seed_lookalikes(seeded)
    set_strict_macros(seeded, strict)
    untouched = seeded.rows("select * from public.foods where id = %s", (other,))
    logged = await _quick(description, **QUICK_FOUR)

    assert (
        seeded.rows("select * from public.foods where id = %s", (other,)) == untouched
    )
    made = [r for r in _foods(seeded, description) if r[0] != other and r[16] is None]
    assert len(made) == 1
    assert made[0][14] is True  # quick_logged
    (item,) = seeded.rows(
        "select food_id::text from public.meal_items where meal_id = %s",
        (logged.meal["id"],),
    )
    assert item[0] == made[0][0]


# ---- a range, a retry and a meal the version before wrote


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-12-12T15:00:00.000Z")


def _archive_the_food(real: RealDb, name: str) -> None:
    real.execute(
        "update public.foods set archived_at = now() "
        "where household_id = %s and name = %s",
        (HOUSEHOLD_ID, name),
    )


async def _quick_range(
    through: str = "2026-12-16", key: str | None = None, **totals: Any
) -> service.Logged:
    write = _write("Lunch box", **totals)
    write.idempotency_key = key
    return await service.log_meal(
        OWNER, OWNER_ID, write, None, _quick_household, through=through
    )


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize("strict", [False, True])
async def test_a_range_makes_one_food_and_one_item_a_day(
    seeded: RealDb, strict: bool
) -> None:
    set_strict_macros(seeded, strict)
    logged = await _quick_range("2026-12-15")

    assert len(logged.meal_ids) == 4
    assert len(_foods(seeded, "Lunch box")) == 1
    rows = seeded.rows(
        "select m.id::text, count(i.id), min(i.typed_totals::int), "
        "count(distinct i.food_id) from public.meals m "
        "left join public.meal_items i on i.meal_id = m.id group by m.id"
    )
    assert sorted(r[0] for r in rows) == sorted(logged.meal_ids)
    assert [(r[1], r[2], r[3]) for r in rows] == [(1, 1, 1)] * 4


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize("key", [None, "form-1"])
async def test_a_retry_of_a_range_is_deduplicated_and_makes_no_second_food(
    seeded: RealDb, key: str | None
) -> None:
    set_strict_macros(seeded, True)
    first = await _quick_range("2026-12-15", key)
    # The food it made is gone by the time of the retry (archived, as a merge does):
    # the name no longer finds it, so only the stored meal can answer the retry.
    _archive_the_food(seeded, "Lunch box")
    before = table_state(seeded)
    again = await _quick_range("2026-12-15", key)

    assert (first.deduplicated, again.deduplicated) == (False, True)
    assert again.meal_ids == first.meal_ids
    assert table_state(seeded) == before


@pytest.mark.usefixtures("clock")
async def test_a_retry_of_a_one_day_quick_log_is_deduplicated_and_makes_no_second_food(
    seeded: RealDb,
) -> None:
    first = await _quick()
    # The food it made is gone by the time of the retry (archived, as a merge does):
    # the name no longer finds it, so only the stored meal can answer the retry.
    _archive_the_food(seeded, "Mum's lasagne")
    before = table_state(seeded)
    again = await _quick()

    assert (first.deduplicated, again.deduplicated) == (False, True)
    assert again.meal["id"] == first.meal["id"]
    assert table_state(seeded) == before
    assert len(_foods(seeded, "Mum's lasagne")) == 1


@pytest.mark.usefixtures("clock")
async def test_a_retry_of_a_meal_the_version_before_logged_matches_it_and_makes_no_food(
    seeded: RealDb,
) -> None:
    # What the version before wrote for this call: the totals, no item, the content key.
    old = await service.insert_meal(OWNER, OWNER_ID, _write())
    assert not old.deduplicated
    before = table_state(seeded)
    again = await _quick()

    assert again.deduplicated is True
    assert again.meal["id"] == old.meal["id"]
    assert table_state(seeded) == before
    assert _foods(seeded, "Mum's lasagne") == []


# ---- at once, and a failure part way


@pytest.mark.parametrize("strict", [False, True])
async def test_two_quick_logs_at_once_make_one_food_and_the_same_meal_once(
    seeded: RealDb, strict: bool
) -> None:
    set_strict_macros(seeded, strict)
    first, second = await asyncio.wait_for(
        asyncio.gather(_quick(), _quick()), timeout=30
    )

    assert sorted([first.deduplicated, second.deduplicated]) == [False, True]
    assert first.meal["id"] == second.meal["id"]
    assert len(_foods(seeded, "Mum's lasagne")) == 1
    assert _quick_count(seeded, "meals") == 1
    assert _quick_count(seeded, "meal_items") == 1


async def test_two_long_descriptions_that_start_alike_share_a_food_and_keep_their_totals(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    shared = (
        "Sunday roast with all the trimmings, as made on the day we had company " * 2
    )
    await asyncio.wait_for(
        asyncio.gather(
            _quick(shared + "and gravy", **QUICK_FOUR),
            _quick(shared + "and mustard", calories=720, protein_g=1, carbs_g=2,
                   fat_g=3),
        ),
        timeout=30,
    )  # fmt: skip
    name = service.quick_log_name(shared)
    (food,) = _foods(seeded, name)
    assert food[14] is True
    rows = seeded.rows(
        "select m.description, m.calories, i.food_id::text, i.calories "
        "from public.meals m join public.meal_items i on i.meal_id = m.id "
        "order by m.calories"
    )
    assert [(_plain(r)[1], r[2], _plain(r)[3]) for r in rows] == [
        (410, food[0], 410),
        (720, food[0], 720),
    ]
    assert {r[0] for r in rows} == {shared + "and gravy", shared + "and mustard"}


@pytest.mark.parametrize("failing", ["insert", "replace_items"])
async def test_a_quick_log_that_fails_after_its_food_is_made_leaves_nothing_behind(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    set_strict_macros(seeded, False)
    before = table_state(seeded)

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise ApiError(Code.internal, "disk on fire")

    monkeypatch.setattr(repository, failing, broken)
    with pytest.raises(ApiError, match="disk on fire"):
        await _quick()

    assert table_state(seeded) == before


# ---- the item keeps what was typed: an amount edit, Again, an items edit


async def _logged_meal(real: RealDb, **kw: Any) -> dict[str, Any]:
    """A quick log of Mum's lasagne, read back as the edit sheet and Again read it."""
    logged = await _quick(**kw)
    meal = await service.owned_meal(OWNER, OWNER_ID, str(logged.meal["id"]))
    assert meal is not None
    return meal


async def _sheet(meal: dict[str, Any], amount: float) -> dict[str, Any]:
    tz = await service.viewer_timezone(OWNER, OWNER_ID)
    item = meal["items"][0]
    return await service.edit_from_sheet(
        OWNER,
        OWNER_ID,
        HOUSEHOLD_ID,
        meal,
        service.SheetEdit(
            meal_type="dinner",
            logged_time=service.local_time_value(meal["logged_at"], tz),
            item_amounts={item["id"]: amount},
            servings=None,
        ),
    )


def _items(real: RealDb, meal_id: str) -> list[tuple[Any, ...]]:
    return [
        _plain(r)
        for r in real.rows(
            "select food_id::text, label, amount, unit, grams, calories, protein_g, "
            "carbs_g, fat_g, typed_totals from public.meal_items "
            "where meal_id = %s order by sort_order, id",
            (meal_id,),
        )
    ]


async def test_the_edit_sheet_scales_a_quick_log_s_own_totals_and_leaves_its_food_alone(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    food = _food_rows(seeded, "Mum's lasagne")[0][0]
    foods_before = seeded.rows("select * from public.foods order by id")
    edited = await _sheet(meal, 2)

    assert foods_before == seeded.rows("select * from public.foods order by id")
    assert _items(seeded, str(edited["id"])) == [
        (food, "Mum's lasagne", 2, "each", None, 1224.8, 62.5, 120, 48, True)
    ]
    assert _meals(seeded)[0][:5] == ("Mum's lasagne", 1225, 62.5, 120, 48)


async def test_an_items_edit_of_the_same_food_and_unit_scales_the_typed_totals(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    food = _food_rows(seeded, "Mum's lasagne")[0][0]
    edited = await service.edit_meal(
        OWNER,
        OWNER_ID,
        str(meal["id"]),
        {},
        [service.MealItemSpec(food_id=food, amount=3, unit="each")],
        _quick_household,
        check_numbers=True,
    )

    assert _items(seeded, str(edited.meal["id"])) == [
        (food, "Mum's lasagne", 3, "each", None, 1837.2, 93.8, 180, 72, True)
    ]


@pytest.mark.parametrize(
    ("spec", "marked"),
    [
        ({"amount": 50, "unit": "g"}, False),
        ({"amount": 1, "unit": "serving"}, False),
        ({"food_id": EGGS, "amount": 1, "unit": "each"}, False),
    ],
)
async def test_another_unit_or_another_food_in_an_items_edit_ends_the_mark(
    seeded: RealDb, spec: dict[str, Any], marked: bool
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    food = _food_rows(seeded, "Mum's lasagne")[0][0]
    edited = await service.edit_meal(
        OWNER,
        OWNER_ID,
        str(meal["id"]),
        {},
        [service.MealItemSpec(**{"food_id": food, **spec})],
        _quick_household,
        check_numbers=True,
    )

    items = _items(seeded, str(edited.meal["id"]))
    assert [i[-1] for i in items] == [marked]


async def _with_two_lines(
    real: RealDb, lines: list[dict[str, Any]]
) -> tuple[str, list[tuple[Any, ...]]]:
    """A quick log of Mum's lasagne whose food has since been edited, its items then
    replaced by ``lines``: the meal's id and its stored items."""
    set_strict_macros(real, False)
    meal = await _logged_meal(real)
    food = _food_rows(real, "Mum's lasagne")[0][0]
    real.execute(
        "update public.foods set calories = 999, protein_g = 99 where id = %s", (food,)
    )
    edited = await service.edit_meal(
        OWNER,
        OWNER_ID,
        str(meal["id"]),
        {},
        [service.MealItemSpec(**{"food_id": food, **line}) for line in lines],
        _quick_household,
        check_numbers=True,
    )
    return str(edited.meal["id"]), _items(real, str(edited.meal["id"]))


async def test_a_second_line_of_the_same_food_takes_the_food_s_numbers_not_the_typed_ones(
    seeded: RealDb,
) -> None:
    _meal, items = await _with_two_lines(
        seeded, [{"amount": 1, "unit": "each"}, {"amount": 1, "unit": "each"}]
    )

    assert [(i[5], i[6], i[9]) for i in items] == [
        (612.4, 31.25, True),
        (999, 99, False),
    ]


async def test_a_line_of_another_food_does_not_take_the_typed_item_from_the_lines_after_it(
    seeded: RealDb,
) -> None:
    _meal, items = await _with_two_lines(
        seeded,
        [{"food_id": EGGS, "amount": 2, "unit": "each"}, {"amount": 2, "unit": "each"}],
    )

    assert [(i[1], i[9]) for i in items] == [("Eggs", False), ("Mum's lasagne", True)]
    assert items[1][5] == 1224.8


async def test_again_of_a_meal_with_a_typed_item_and_another_item_sums_them_both(
    seeded: RealDb,
) -> None:
    meal_id, _items_now = await _with_two_lines(
        seeded,
        [{"amount": 1, "unit": "each"}, {"food_id": EGGS, "amount": 2, "unit": "each"}],
    )
    meal = await service.owned_meal(OWNER, OWNER_ID, meal_id)
    assert meal is not None
    relogged = await service.relog_meal(OWNER, HOUSEHOLD_ID, meal)

    assert relogged.description != "Mum's lasagne"
    assert relogged.nutrients["calories"] == pytest.approx(612.4 + 143, abs=0.1)
    assert relogged.items is not None
    assert [bool(i["typed_totals"]) for i in relogged.items] == [True, False]


def _marked(
    food_id: str, amount: float = 1, unit: str = "each", **over: Any
) -> dict[str, Any]:
    """A stored item whose totals were typed: 300 kcal for the amount it was logged at."""
    return {
        "food_id": food_id,
        "amount": amount,
        "unit": unit,
        "grams": None,
        "calories": 300.0,
        "protein_g": 20.0,
        "carbs_g": 40.0,
        "fat_g": 10.0,
        "typed_totals": True,
        **over,
    }


def _pasta() -> foods.Food:
    return foods.new_food(
        HOUSEHOLD_ID, "food", "Pasta", calories=360, protein_g=12, carbs_g=72,
        fat_g=1.5, grams_per_each=100, default_unit="each",
    )  # fmt: skip


@pytest.mark.parametrize(
    ("logged", "amount", "unit", "kept"),
    [
        # Its own food, its own unit: what was typed, by the new amount.
        ({}, 2, "each", (600.0, True)),
        ({}, 0.5, "each", (150.0, True)),
        # Another unit: the food's numbers (100 g = 360 kcal), and no mark.
        ({}, 100, "g", (360.0, False)),
        # Totals nobody typed: the food's numbers (one each = 100 g = 360 kcal).
        ({"typed_totals": False}, 1, "each", (360.0, False)),
        ({"typed_totals": None}, 1, "each", (360.0, False)),
    ],
)
def test_a_typed_item_keeps_its_figures_only_in_its_own_unit_scaled_by_the_amount(
    logged: dict[str, Any], amount: float, unit: str, kept: tuple[float, bool]
) -> None:
    food = _pasta()
    spec = service.MealItemSpec(
        food_id=food.id,
        amount=amount,
        unit=unit,
        logged=_marked(food.id, **logged),
    )
    item = service.snapshot_food_item(spec, food, 0)
    assert (item["calories"], item["typed_totals"]) == kept


def test_a_typed_item_of_another_food_or_of_no_food_is_not_kept() -> None:
    food = _pasta()
    spec = service.MealItemSpec(
        food_id=food.id, amount=1, unit="each", logged=_marked(EGGS)
    )
    other = service.snapshot_food_item(spec, food, 0)
    assert (other["calories"], other["typed_totals"]) == (360.0, False)
    gone = service.snapshot_food_item(spec, None, 0)
    assert (gone["calories"], gone["typed_totals"]) == (None, False)


def test_a_typed_item_whose_line_has_no_amount_is_not_kept() -> None:
    food = _pasta()
    spec = service.MealItemSpec(
        food_id=food.id, amount=None, unit="each", logged=_marked(food.id)
    )
    assert service.snapshot_food_item(spec, food, 0)["typed_totals"] is False


async def test_an_item_written_without_the_mark_is_stored_unmarked(
    seeded: RealDb,
) -> None:
    meal = await service.insert_meal(OWNER, OWNER_ID, _write("Plain", calories=100))
    item = {
        "food_id": EGGS,
        "label": "Eggs",
        "amount": 2,
        "unit": "each",
        "calories": 143,
    }
    async with run(OWNER) as tx:
        (stored,) = await repository.replace_items(
            tx, OWNER_ID, str(meal.meal["id"]), [item], new_id
        )
    assert stored["typed_totals"] is False


async def test_replacing_a_quick_log_s_items_with_other_foods_ends_every_mark(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    edited = await service.edit_meal(
        OWNER,
        OWNER_ID,
        str(meal["id"]),
        {},
        [
            service.MealItemSpec(food_id=EGGS, amount=2, unit="each"),
            service.MealItemSpec(food_id=MILK, amount=100, unit="ml"),
        ],
        _quick_household,
        check_numbers=True,
    )

    assert [i[-1] for i in _items(seeded, str(edited.meal["id"]))] == [False, False]


async def test_again_copies_the_mark_and_the_typed_totals_though_the_food_changed(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    food = _food_rows(seeded, "Mum's lasagne")[0][0]
    seeded.execute(
        "update public.foods set calories = 999, protein_g = 99 where id = %s", (food,)
    )
    again = await service.log_again(
        OWNER, OWNER_ID, HOUSEHOLD_ID, meal, "2026-12-13", "again-1"
    )

    assert _items(seeded, str(again.meal["id"])) == [
        (food, "Mum's lasagne", 1, "each", None, 612.4, 31.25, 60, 24, True)
    ]
    assert again.meal["description"] == "Mum's lasagne"
    assert _plain((again.meal["calories"], again.meal["protein_g"])) == (612, 31.25)


@pytest.mark.parametrize("gone", ["archived", "deleted"])
async def test_again_copies_the_mark_when_the_food_is_archived_or_gone(
    seeded: RealDb, gone: str
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    food = _food_rows(seeded, "Mum's lasagne")[0][0]
    if gone == "archived":
        seeded.execute(
            "update public.foods set archived_at = now() where id = %s", (food,)
        )
    else:
        seeded.execute("delete from public.foods where id = %s", (food,))
    meal = await service.owned_meal(OWNER, OWNER_ID, str(meal["id"])) or {}
    again = await service.log_again(
        OWNER, OWNER_ID, HOUSEHOLD_ID, meal, "2026-12-13", "again-1"
    )

    (item,) = _items(seeded, str(again.meal["id"]))
    assert item[0] == (food if gone == "archived" else None)
    assert item[2:] == (1, "each", None, 612.4, 31.25, 60, 24, True)
    assert again.meal["description"] == "Mum's lasagne"


# ---- what an automatic rewrite, a merge or an undo leaves alone


def _stored(real: RealDb, meal_id: str) -> list[Any]:
    return real.rows(
        "select to_jsonb(m) from public.meals m where id = %s "
        "union all select to_jsonb(i) from public.meal_items i where meal_id = %s",
        (meal_id, meal_id),
    )


async def test_an_undone_delete_brings_a_quick_log_s_item_back_with_its_mark(
    seeded: RealDb,
) -> None:
    seeded.execute("update public.household_members set agents_can_delete = true")
    set_strict_macros(seeded, False)
    logged = await call_tool(
        OWNER,
        "log_meal",
        {
            "meal_type": "dinner",
            "description": "Mum's lasagne",
            "logged_at": QUICK_AT,
            **TYPED_FOUR,
        },
    )
    assert logged.get("isError") is not True, text(logged)
    meal_id = str(seeded.scalar("select id::text from public.meals"))
    before = _stored(seeded, meal_id)
    assert before[1][0]["typed_totals"] is True

    result = await call_tool(OWNER, "delete_meal", {"id": meal_id})
    assert result.get("isError") is not True, text(result)
    assert _quick_count(seeded, "meal_items") == 0
    action = seeded.scalar(
        "select id::text from public.agent_actions where tool = 'delete_meal'"
    )
    assert (await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action))).status == (
        "undone"
    )

    assert _stored(seeded, meal_id) == before
    assert len(_foods(seeded, "Mum's lasagne")) == 1


async def test_editing_or_merging_a_quick_log_s_food_leaves_its_meal_and_item_as_typed(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    meal_id = str(meal["id"])
    food = _food_rows(seeded, "Mum's lasagne")[0][0]
    before = _stored(seeded, meal_id)
    meal_before = _meals(seeded)[0]

    async with run(OWNER) as tx:
        await foods.update_food(
            foods.store_of(tx),
            HOUSEHOLD_ID,
            food,
            foods.FoodPatch(calories=999, protein_g=99),
        )
    assert _stored(seeded, meal_id) == before

    async with run(OWNER) as tx:
        await foods.merge_foods(foods.store_of(tx), HOUSEHOLD_ID, EGGS, food)
    # The item follows its food to the one kept, as every item does; what was typed,
    # its label and its mark stay.
    ((_, *typed),) = _items(seeded, meal_id)
    assert _items(seeded, meal_id) == [(EGGS, *typed)]
    assert typed == ["Mum's lasagne", 1, "each", None, 612.4, 31.25, 60, 24, True]
    assert _meals(seeded)[0] == meal_before
    assert _foods(seeded, "Mum's lasagne")[0][16] is not None  # archived


async def test_a_recipe_re_snapshot_after_the_food_changes_leaves_a_quick_log_alone(
    seeded: RealDb, clock: None
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    meal_id = str(meal["id"])
    food = _food_rows(seeded, "Mum's lasagne")[0][0]
    seeded.execute(
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions, verification) values (%s, %s, %s, 'Lasagne night', 2, "
        "'verified')",
        (QUICK_RECIPE, HOUSEHOLD_ID, OWNER_ID),
    )
    seeded.execute(
        "insert into public.recipe_ingredients (id, household_id, recipe_id, kind, "
        "display_name, amount, unit, food_id) values "
        "('00000000-0000-4000-8000-0f0000000a42', %s, %s, 'food', 'Lasagne', 2, "
        "'each', %s)",
        (HOUSEHOLD_ID, QUICK_RECIPE, food),
    )
    planned = await _recipe_portion(
        {"recipe_id": QUICK_RECIPE, "portions": 1, "meal_type": "dinner",
         "logged_at": "2026-12-14T18:00:00.000Z"},
    )  # fmt: skip
    assert planned.get("isError") is not True, text(planned)
    plan = str(
        seeded.scalar("select id::text from public.meals where id <> %s", (meal_id,))
    )
    before = _stored(seeded, meal_id)
    plan_before = _stored(seeded, plan)

    async with run(OWNER) as tx:
        await foods.update_food(
            foods.store_of(tx), HOUSEHOLD_ID, food, foods.FoodPatch(calories=999)
        )
    await recipes_service.resnapshot_for_foods(OWNER, HOUSEHOLD_ID, [food])

    assert _stored(seeded, plan) != plan_before  # the control: the recipe followed
    assert _stored(seeded, meal_id) == before


async def test_what_is_not_a_quick_log_makes_no_food_and_no_item_of_typed_totals(
    seeded: RealDb, clock: None
) -> None:
    set_strict_macros(seeded, False)
    imported = await service.import_meals(
        UserActor(OWNER_ID, HOUSEHOLD_ID),
        OWNER_ID,
        service.BulkImport(
            meals=[
                service.ImportRow(
                    source_line=1,
                    description="Imported stew",
                    meal_type="dinner",
                    logged_at="2026-12-10T18:00:00.000Z",
                    **TYPED_FOUR,
                )
            ],
            expected_row_count=1,
        ),
    )
    assert isinstance(imported, service.ImportResult)
    assert imported.summary["created"] == 1

    old = await _quick("Old totals", calories=300)
    old_id = str(old.meal["id"])
    await service.edit_meal(
        OWNER,
        OWNER_ID,
        old_id,
        {"calories": 350, "protein_g": 10, "carbs_g": 30, "fat_g": 5},
        None,
        _quick_household,
    )
    meal = await service.owned_meal(OWNER, OWNER_ID, old_id) or {}
    again = await service.log_again(
        OWNER, OWNER_ID, HOUSEHOLD_ID, meal, "2026-12-13", "again-1"
    )

    seeded.execute(
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions, verification) values (%s, %s, %s, 'Egg night', 2, "
        "'verified')",
        (QUICK_RECIPE, HOUSEHOLD_ID, OWNER_ID),
    )
    seeded.execute(
        "insert into public.recipe_ingredients (id, household_id, recipe_id, kind, "
        "display_name, amount, unit, food_id) values "
        "('00000000-0000-4000-8000-0f0000000a43', %s, %s, 'food', 'Eggs', 2, "
        "'each', %s)",
        (HOUSEHOLD_ID, QUICK_RECIPE, EGGS),
    )
    portion = await _recipe_portion(
        {"recipe_id": QUICK_RECIPE, "portions": 1, "meal_type": "dinner",
         "logged_at": "2026-12-14T18:00:00.000Z"},
    )  # fmt: skip
    assert portion.get("isError") is not True, text(portion)

    assert _quick_count(seeded, "foods where quick_logged") == 0
    assert _quick_count(seeded, "meal_items where typed_totals") == 0
    # The control: the same four numbers typed into a quick log do make one.
    control = await _quick("Control lasagne")
    assert _quick_count(seeded, "foods where quick_logged") == 1
    assert [i[-1] for i in _items(seeded, str(control.meal["id"]))] == [True]
    assert _items(seeded, old_id) == []
    assert _items(seeded, str(again.meal["id"])) == []
    assert _quick_count(seeded, "meal_items") == 2  # the portion's and the control's
    stored = seeded.rows(
        "select description, calories, protein_g from public.meals where id = %s",
        (old_id,),
    )
    assert _plain(stored[0]) == ("Old totals", 350, 10)


# ---- the route and the tool, with awkward values


def _post(description: str = "Mum's lasagne", **over: Any) -> dict[str, Any]:
    return {
        "meal_type": "dinner",
        "description": description,
        "logged_at": QUICK_AT,
        **TYPED_FOUR,
        **over,
    }


@pytest.mark.parametrize("strict", [False, True])
async def test_the_route_logs_a_quick_log_once_and_answers_a_repeat_with_it(
    seeded: RealDb, strict: bool
) -> None:
    set_strict_macros(seeded, strict)
    first = await call(seeded, "POST", "/meals", _post())
    second = await call(seeded, "POST", "/meals", _post())

    assert (first.status_code, second.status_code) == (201, 200), first.text
    meal = first.json()["meal"]
    assert second.json()["meal"]["id"] == meal["id"]
    assert [
        (i["label"], i["amount"], i["unit"], i["grams"], i["calories"])
        for i in meal["items"]
    ] == [("Mum's lasagne", 1, "each", None, 612.4)]
    assert meal["calories"] == 612
    (food,) = _foods(seeded, "Mum's lasagne")
    assert meal["items"][0]["food_id"] == food[0]
    assert _quick_count(seeded, "meals") == 1


async def test_the_route_says_which_item_of_a_meal_was_typed(seeded: RealDb) -> None:
    """A quick log's one item carries ``typed_totals`` true, an item of the
    catalog false, in the answer that logs the meal, the one that reads it back
    and the day's list."""
    typed = (await call(seeded, "POST", "/meals", _post("Mum's lasagne"))).json()[
        "meal"
    ]
    plain = (
        await call(
            seeded,
            "POST",
            "/meals",
            meal(
                [{"food_id": EGGS, "amount": 2, "unit": "each"}],
                logged_at="2026-12-12T13:00:00.000Z",
            ),
        )
    ).json()["meal"]

    assert [i["typed_totals"] for i in typed["items"]] == [True]
    assert [i["typed_totals"] for i in plain["items"]] == [False]
    one = await call(seeded, "GET", f"/meals/{typed['id']}")
    other = await call(seeded, "GET", f"/meals/{plain['id']}")
    assert [i["typed_totals"] for i in one.json()["items"]] == [True]
    assert [i["typed_totals"] for i in other.json()["items"]] == [False]
    day = await call(seeded, "GET", "/meals?date=2026-12-12")
    assert {
        m["id"]: [i["typed_totals"] for i in m["items"]] for m in day.json()["meals"]
    } == {typed["id"]: [True], plain["id"]: [False]}


async def test_the_route_refuses_fewer_than_four_macros_with_the_flag_on_and_writes_nothing(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    res = await call(
        seeded,
        "POST",
        "/meals",
        {
            "meal_type": "snack",
            "description": "Bar",
            "calories": 200,
            "logged_at": QUICK_AT,
        },
    )

    assert res.status_code == 400, res.text
    body = res.json()
    assert body["code"] == "needs_macros"
    assert body["missing"] == ["protein_g", "carbs_g", "fat_g"]
    assert body["food_id"] is None
    assert body["name"] == "Bar"
    assert table_state(seeded) == before


async def test_the_route_logs_calories_alone_as_a_totals_only_meal_with_the_flag_off(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    foods_before = _quick_count(seeded, "foods")
    res = await call(
        seeded,
        "POST",
        "/meals",
        {
            "meal_type": "snack",
            "description": "Bar",
            "calories": 200,
            "logged_at": QUICK_AT,
        },
    )

    assert res.status_code == 201, res.text
    assert res.json()["meal"]["items"] == []
    assert _quick_count(seeded, "foods") == foods_before


DESCRIPTIONS: list[tuple[str, str, str]] = [
    ("Mum's lasagne", "Mum's lasagne", "Mum's lasagne"),
    ("  padded  ", "  padded  ", "padded"),
    ("x" * 10000, "x" * 10000, "x" * 100),
    ("字" * 2000, "字" * 2000, "字" * 100),
    ("слово " * 400, "слово " * 400, ("слово " * 16).strip()),
    ("😀" * 400, "😀" * 400, "😀" * 50),
    ("👨‍👩‍👧‍👦 " * 100, "👨‍👩‍👧‍👦 " * 100, ("👨‍👩‍👧‍👦 " * 8).strip()),
    ("مرحبا بالعالم " * 30, "مرحبا بالعالم " * 30, ("مرحبا بالعالم " * 7).strip()),
    ("e\u0301" * 90, "e\u0301" * 90, "e\u0301" * 50),
    ("caf\\u00e9 au lait", "café au lait", "café au lait"),
    ("two\nlines", "two\nlines", "two\nlines"),
]


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("typed", "kept", "named"),
    DESCRIPTIONS,
    ids=[f"{i}" for i in range(len(DESCRIPTIONS))],
)
async def test_the_route_keeps_the_whole_description_and_names_the_food_by_its_start(
    seeded: RealDb, strict: bool, typed: str, kept: str, named: str
) -> None:
    set_strict_macros(seeded, strict)
    first = await call(seeded, "POST", "/meals", _post(typed))
    second = await call(seeded, "POST", "/meals", _post(typed))

    assert (first.status_code, second.status_code) == (201, 200), first.text
    assert first.json()["meal"]["description"] == kept
    assert _meals(seeded)[0][0] == kept
    (food,) = [r for r in _food_rows(seeded, named) if r[16] is None]
    assert food[14] is True
    assert _quick_count(seeded, "meals") == 1


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    "totals",
    [
        {"calories": 0, "protein_g": 0, "carbs_g": 0, "fat_g": 0},
        {"calories": 20000, "protein_g": 5000, "carbs_g": 5000, "fat_g": 5000},
        {"calories": 0.4, "protein_g": 0.005, "carbs_g": 0.004, "fat_g": 1e-9},
        {"calories": 0.5, "protein_g": 1, "carbs_g": 2, "fat_g": 3},
        {"calories": 1.5, "protein_g": 1, "carbs_g": 2, "fat_g": 3,
         "fiber_g": 0, "sugar_g": 0, "alcohol_g": 0, "caffeine_mg": 0},
    ],
)  # fmt: skip
async def test_the_route_takes_the_edges_of_every_number_as_typed(
    seeded: RealDb, strict: bool, totals: dict[str, float]
) -> None:
    set_strict_macros(seeded, strict)
    body = {
        "meal_type": "dinner",
        "description": "Edge",
        "logged_at": QUICK_AT,
        **totals,
    }
    res = await call(seeded, "POST", "/meals", body)

    assert res.status_code == 201, res.text
    (item,) = res.json()["meal"]["items"]
    for key in service.NUTRIENTS:
        assert item[key] == totals.get(key), key
    (food,) = _foods(seeded, "Edge")
    assert dict(zip(service.NUTRIENTS, food[2:10], strict=True)) == {
        k: totals.get(k) for k in service.NUTRIENTS
    }
    assert res.json()["meal"]["calories"] == service.math_round(totals["calories"])


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    "totals",
    [
        {"calories": -1, "protein_g": 1, "carbs_g": 1, "fat_g": 1},
        {"calories": 20001, "protein_g": 1, "carbs_g": 1, "fat_g": 1},
        {"calories": 1, "protein_g": 5001, "carbs_g": 1, "fat_g": 1},
        {"calories": 1, "protein_g": 1, "carbs_g": 1, "fat_g": -0.001},
        {"calories": 1, "protein_g": 1, "carbs_g": 1, "fat_g": 1, "caffeine_mg": -1},
        {"calories": "1e400", "protein_g": 1, "carbs_g": 1, "fat_g": 1},
        {"calories": "NaN", "protein_g": 1, "carbs_g": 1, "fat_g": 1},
        {"calories": "ten", "protein_g": 1, "carbs_g": 1, "fat_g": 1},
    ],
)
async def test_the_route_refuses_a_number_out_of_range_and_makes_no_food(
    seeded: RealDb, strict: bool, totals: dict[str, Any]
) -> None:
    set_strict_macros(seeded, strict)
    before = table_state(seeded)
    body = {
        "meal_type": "dinner",
        "description": "Bad",
        "logged_at": QUICK_AT,
        **totals,
    }
    res = await call(seeded, "POST", "/meals", body)

    assert res.status_code == 422, res.text
    assert table_state(seeded) == before
    # The control: the same words with numbers in range do make the food.
    ok = await call(
        seeded,
        "POST",
        "/meals",
        {
            "meal_type": "dinner",
            "description": "Bad",
            "logged_at": QUICK_AT,
            **TYPED_FOUR,
        },
    )
    assert ok.status_code == 201, ok.text
    assert len(_foods(seeded, "Bad")) == 1


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("over", "status"),
    [
        ({"logged_at": "2026-12-12T08:00:00Z"}, 201),
        ({"logged_at": "2026-12-12"}, 201),
        ({"logged_at": "2026-12-12T08:00:00+05:30"}, 201),
        ({"logged_at": "2027-12-31T08:00:00Z"}, 422),
        ({"logged_at": "not a time"}, 422),
        ({"through": "2026-12-14"}, 201),
        ({"through": "2026-12-10"}, 422),
        ({"through": "2027-12-31"}, 422),
        ({"through": "someday"}, 422),
        ({"idempotency_key": "k" * 255}, 201),
        ({"idempotency_key": "k" * 256}, 422),
        ({"idempotency_key": ""}, 422),
    ],
)
async def test_the_route_answers_a_bad_date_or_key_by_name_and_makes_no_food_then(
    seeded: RealDb, strict: bool, over: dict[str, Any], status: int
) -> None:
    set_strict_macros(seeded, strict)
    before = _quick_count(seeded, "foods")
    res = await call(seeded, "POST", "/meals", _post(**over))

    assert res.status_code == status, res.text
    assert _quick_count(seeded, "foods") == before + (1 if status == 201 else 0)
    if status != 201:
        assert _quick_count(seeded, "meals") == 0


@pytest.mark.parametrize("strict", [False, True])
async def test_a_key_that_already_wrote_a_meal_answers_it_and_makes_no_food(
    seeded: RealDb, strict: bool
) -> None:
    set_strict_macros(seeded, strict)
    first = await call(seeded, "POST", "/meals", _post(idempotency_key="form-7"))
    before = table_state(seeded)
    again = await call(
        seeded,
        "POST",
        "/meals",
        _post("Something else", idempotency_key="form-7"),
    )

    assert (first.status_code, again.status_code) == (201, 200), again.text
    assert again.json()["meal"]["id"] == first.json()["meal"]["id"]
    assert table_state(seeded) == before


async def test_the_description_with_a_nul_is_refused_by_the_route_and_nothing_is_written(
    seeded: RealDb,
) -> None:
    before = table_state(seeded)
    res = await call(seeded, "POST", "/meals", _post("bad\x00name"))

    assert res.status_code == 422, res.text
    assert table_state(seeded) == before
    # The control: the same call without the NUL does make the food.
    ok = await call(seeded, "POST", "/meals", _post("badname"))
    assert ok.status_code == 201, ok.text
    assert len(_foods(seeded, "badname")) == 1


@pytest.mark.parametrize("strict", [False, True])
async def test_the_tool_logs_a_quick_log_and_says_what_it_made(
    seeded: RealDb, strict: bool
) -> None:
    set_strict_macros(seeded, strict)
    args = {
        "meal_type": "dinner",
        "description": "Mum's lasagne",
        "logged_at": QUICK_AT,
        **TYPED_FOUR,
    }
    first = await call_tool(OWNER, "log_meal", args)
    again = await call_tool(OWNER, "log_meal", args)

    assert first.get("isError") is not True, text(first)
    assert text(first).startswith("Meal logged:")
    assert "Item: Mum's lasagne (1 each) — 612.4 kcal" in text(first)
    assert text(again).startswith("Meal already logged (idempotent retry):")
    logged = first["structuredContent"]["logged_meal"]
    assert (logged["calories"], logged["protein_g"], logged["fiber_g"]) == (
        612,
        31.25,
        None,
    )
    assert len(_foods(seeded, "Mum's lasagne")) == 1
    assert _quick_count(seeded, "meals") == 1


async def test_a_food_the_tool_makes_is_marked_an_agent_s_and_one_the_route_makes_is_not(
    seeded: RealDb,
) -> None:
    by_tool = await call_tool(
        OWNER,
        "log_meal",
        {
            "meal_type": "dinner",
            "description": "Tool lasagne",
            "logged_at": QUICK_AT,
            **TYPED_FOUR,
        },
    )
    by_route = await call(seeded, "POST", "/meals", _post("Route lasagne"))

    assert by_tool.get("isError") is not True, text(by_tool)
    assert by_route.status_code == 201, by_route.text
    marks = {
        name: ai_made
        for name, ai_made in seeded.rows(
            "select name, ai_made from public.foods "
            "where household_id = %s and quick_logged",
            (HOUSEHOLD_ID,),
        )
    }
    assert marks == {"Tool lasagne": True, "Route lasagne": False}


async def test_the_tool_refuses_fewer_than_four_macros_with_the_flag_on_saying_what_the_log_lacks(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    refused = await call_tool(
        OWNER,
        "log_meal",
        {
            "meal_type": "snack",
            "description": "Bar",
            "calories": 200,
            "logged_at": QUICK_AT,
        },
    )

    assert refused["isError"] is True
    assert "This log needs protein, carbs and fat." in text(refused)
    assert table_state(seeded) == before


async def test_a_person_with_no_household_logs_typed_totals_as_a_totals_only_meal(
    seeded: RealDb,
) -> None:
    loner = UserActor(LONER_ID, None)
    seeded.execute(
        "insert into public.profiles (user_id) values (%s) on conflict do nothing",
        (LONER_ID,),
    )
    foods_before = _quick_count(seeded, "foods")
    for description, totals in (
        ("One macro", {"calories": 300}),
        ("Four macros", TYPED_FOUR),
    ):
        logged = await call_tool(
            loner,
            "log_meal",
            {
                "meal_type": "snack",
                "description": description,
                "logged_at": QUICK_AT,
                **totals,
            },
        )
        assert logged.get("isError") is not True, text(logged)
        assert text(logged).startswith("Meal logged:")
    # Each is the meal it always was: its own totals, no food and no item.
    meals = seeded.rows(
        "select description, calories from public.meals where user_id = %s "
        "order by description",
        (LONER_ID,),
    )
    assert [(d, float(c)) for d, c in meals] == [
        ("Four macros", 612),
        ("One macro", 300),
    ]
    assert _quick_count(seeded, "foods") == foods_before
    assert _quick_count(seeded, "meal_items") == 0

    # Items still need a household, and any other failure of the lookup is raised.
    with_items = await call_tool(
        loner,
        "log_meal",
        {
            "meal_type": "snack",
            "description": "With items",
            "items": [{"food_id": EGGS, "amount": 1, "unit": "each"}],
        },
    )
    assert with_items["isError"] is True
    assert "not a household member" in text(with_items)

    for failure in (
        ApiError(Code.forbidden, "only the household owner or an admin may call this"),
        ApiError(Code.no_household, "No household."),
        RuntimeError("the lookup failed"),
    ):

        async def lookup_fails(failure: Exception = failure) -> str:
            raise failure

        with pytest.raises(type(failure), match=str(failure)):
            await service.log_meal(
                loner, LONER_ID, _write(calories=300), None, lookup_fails
            )
    assert _quick_count(seeded, "meals") == 2


# ---- a quick log's amount does not need its food to be live


async def _quick_meal_of_a_gone_food(
    real: RealDb, gone: str
) -> tuple[dict[str, Any], str]:
    """A quick log of Mum's lasagne whose food is then archived or merged into Eggs:
    the meal as it now reads, and the food its item names."""
    set_strict_macros(real, False)
    meal = await _logged_meal(real)
    food = _food_rows(real, "Mum's lasagne")[0][0]
    if gone == "archived":
        real.execute(
            "update public.foods set archived_at = now() where id = %s", (food,)
        )
    else:
        async with run(OWNER) as tx:
            await foods.merge_foods(foods.store_of(tx), HOUSEHOLD_ID, EGGS, food)
        food = EGGS  # the item follows the merge to the food kept
    now = await service.owned_meal(OWNER, OWNER_ID, str(meal["id"]))
    assert now is not None
    return now, food


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("how", ["the edit sheet", "update_meal"])
@pytest.mark.parametrize("gone", ["archived", "merged away"])
async def test_a_quick_log_s_amount_can_still_be_changed_once_its_food_is_gone(
    seeded: RealDb, gone: str, how: str, strict: bool
) -> None:
    meal, food = await _quick_meal_of_a_gone_food(seeded, gone)
    set_strict_macros(seeded, strict)
    foods_before = seeded.rows("select * from public.foods order by id")

    if how == "the edit sheet":
        await _sheet(meal, 2)
    else:
        answered = await call_tool(
            OWNER,
            "update_meal",
            {
                "id": str(meal["id"]),
                "items": [{"food_id": food, "amount": 2, "unit": "each"}],
            },
        )
        assert answered.get("isError") is not True, text(answered)

    # The item scales its own figures and keeps its mark, its label and its food.
    assert _items(seeded, str(meal["id"])) == [
        (food, "Mum's lasagne", 2, "each", None, 1224.8, 62.5, 120, 48, True)
    ]
    assert _meals(seeded)[0][1:5] == (1225, 62.5, 120, 48)
    assert seeded.rows("select * from public.foods order by id") == foods_before


async def test_a_gone_food_is_still_refused_for_everything_but_a_quick_log_s_amount(
    seeded: RealDb,
) -> None:
    meal, food = await _quick_meal_of_a_gone_food(seeded, "archived")
    eggs_meal = await service.log_meal(
        OWNER,
        OWNER_ID,
        _write("Two eggs", calories=None),
        [service.MealItemSpec(food_id=EGGS, amount=1, unit="each")],
        _quick_household,
    )
    seeded.execute("update public.foods set archived_at = now() where id = %s", (EGGS,))
    elsewhere = "00000000-0000-4000-8000-0f00000000ee"
    seeded.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "values (%s, %s, 'food', 'Rice', 'rice')",
        (elsewhere, OTHER_HOUSEHOLD_ID),
    )
    each = {"amount": 2, "unit": "each"}
    refused: list[tuple[str, dict[str, Any]]] = [
        # an item whose totals nobody typed
        (str(eggs_meal.meal["id"]), {"items": [{"food_id": EGGS, **each}]}),
        # the quick log's own food, with no amount, in another unit, or on a new line
        (str(meal["id"]), {"items": [{"food_id": food, "unit": "each"}]}),
        (str(meal["id"]), {"items": [{"food_id": food, "amount": 50, "unit": "g"}]}),
        (
            str(meal["id"]),
            {"items": [{"food_id": food, **each}, {"food_id": food, **each}]},
        ),
        # another food, archived, and another household's
        (str(meal["id"]), {"items": [{"food_id": EGGS, **each}]}),
        (str(meal["id"]), {"items": [{"food_id": elsewhere, **each}]}),
    ]
    for meal_id, patch in refused:
        before = table_state(seeded)
        answered = await call_tool(OWNER, "update_meal", {"id": meal_id, **patch})
        assert answered["isError"] is True, patch
        assert text(answered) == "Error: Unknown food.", patch
        assert table_state(seeded) == before, patch

    # A marked item that names a food of another household is no food of this one's
    # to keep: its amount line is refused as well, and nothing is read from it.
    seeded.execute(
        "update public.meal_items set food_id = %s where meal_id = %s",
        (elsewhere, meal["id"]),
    )
    before = table_state(seeded)
    answered = await call_tool(
        OWNER,
        "update_meal",
        {"id": str(meal["id"]), "items": [{"food_id": elsewhere, **each}]},
    )
    assert answered["isError"] is True
    assert text(answered) == "Error: Unknown food."
    assert table_state(seeded) == before


async def test_a_short_quick_log_through_the_tool_says_to_send_the_log_again_with_all_four(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    args = {
        "meal_type": "snack",
        "description": "Bar",
        "calories": 200,
        "logged_at": QUICK_AT,
    }

    refused = await call_tool(OWNER, "log_meal", args)
    by_route = await call(seeded, "POST", "/meals", args)

    # The agent is not sent to save a food: one meal's numbers are no food's per 100 g.
    assert refused["isError"] is True
    assert text(refused) == (
        "Error: This log needs protein, carbs and fat. "
        "Ask the person for what is missing, then send the log again with all four "
        "macros: calories, protein_g, carbs_g and fat_g. If the household already "
        "has this food (search_food), log it with items instead: its food_id, an "
        "amount and a unit, and no totals."
    )
    # The web's answer has the same fields, the log's sentence, and no hint.
    assert by_route.status_code == 400, by_route.text
    body = by_route.json()
    assert body["code"] == "needs_macros"
    assert body["detail"] == "This log needs protein, carbs and fat."
    assert set(body) == {
        "type", "title", "status", "detail", "code",
        "missing", "food_id", "name", "foods",
    }  # fmt: skip
    assert table_state(seeded) == before


async def test_a_quick_log_s_item_belongs_to_the_household_as_every_item_does(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    food = _food_rows(seeded, "Mum's lasagne")[0][0]

    assert (
        seeded.scalar(
            "select household_id::text from public.meal_items where meal_id = %s",
            (meal["id"],),
        )
        == HOUSEHOLD_ID
    )
    async with run(OWNER) as tx:
        refs = await foods.store_of(tx).count_food_refs(HOUSEHOLD_ID)
    assert refs[food] == 1


async def test_a_typed_item_is_kept_by_one_line_when_the_food_is_named_and_given_by_id(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    food = _food_rows(seeded, "Mum's lasagne")[0][0]
    seeded.execute(
        "update public.foods set calories = 999, protein_g = 99 where id = %s", (food,)
    )
    each = {"amount": 1, "unit": "each"}
    answered = await call_tool(
        OWNER,
        "update_meal",
        {
            "id": str(meal["id"]),
            "items": [{"name": "Mum's lasagne", **each}, {"food_id": food, **each}],
        },
    )

    assert answered.get("isError") is not True, text(answered)
    assert [(i[0], i[5], i[9]) for i in _items(seeded, str(meal["id"]))] == [
        (food, 999, False),
        (food, 612.4, True),
    ]


async def test_a_number_corrected_on_a_quick_log_is_what_again_and_an_amount_change_use(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    meal_id = str(meal["id"])
    foods_before = seeded.rows("select * from public.foods order by id")
    answered = await call_tool(
        OWNER, "update_meal", {"id": meal_id, "calories": 700, "fiber_g": 5}
    )
    assert answered.get("isError") is not True, text(answered)
    assert "(1 each) — 700 kcal" in text(answered)

    corrected = await service.owned_meal(OWNER, OWNER_ID, meal_id)
    assert corrected is not None
    again = await service.log_again(
        OWNER, OWNER_ID, HOUSEHOLD_ID, corrected, "2026-12-13", "a1"
    )
    assert (again.meal["calories"], again.meal["fiber_g"]) == (700, 5)

    doubled = await _sheet(corrected, 2)
    assert (doubled["calories"], doubled["protein_g"], doubled["fiber_g"]) == (
        1400,
        62.5,
        10,
    )
    # The food keeps the first log's numbers.
    assert seeded.rows("select * from public.foods order by id") == foods_before


async def test_a_nutrient_sent_with_a_quick_log_s_new_amount_is_on_its_item_too(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    meal = await _logged_meal(seeded)
    meal_id = str(meal["id"])
    line = {"food_id": str(meal["items"][0]["food_id"]), "amount": 1, "unit": "each"}
    answered = await call_tool(
        OWNER, "update_meal", {"id": meal_id, "fiber_g": 7, "items": [line]}
    )
    assert answered.get("isError") is not True, text(answered)

    changed = await service.owned_meal(OWNER, OWNER_ID, meal_id)
    assert changed is not None
    (item,) = changed["items"]
    # The item's own figures stay as typed, finer than the meal's rounded totals.
    assert (item["fiber_g"], item["calories"], item["protein_g"]) == (7, 612.4, 31.25)
    assert (changed["fiber_g"], changed["protein_g"]) == (7, 31.3)
    doubled = await _sheet(changed, 2)
    assert (doubled["fiber_g"], doubled["protein_g"]) == (14, 62.5)


async def test_a_number_corrected_on_a_meal_of_other_items_leaves_its_items_alone(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    logged = await service.log_meal(
        OWNER,
        OWNER_ID,
        _write("Two eggs", calories=None),
        [service.MealItemSpec(food_id=EGGS, amount=1, unit="each")],
        _quick_household,
    )
    meal_id = str(logged.meal["id"])
    items = _items(seeded, meal_id)
    answered = await call_tool(
        OWNER, "update_meal", {"id": meal_id, "calories": 700, "fiber_g": 5}
    )

    assert answered.get("isError") is not True, text(answered)
    assert _items(seeded, meal_id) == items


@pytest.mark.parametrize("amount", [1, 2])
async def test_a_quick_log_keeps_what_was_typed_when_an_agent_changes_its_amount(
    seeded: RealDb, amount: int
) -> None:
    set_strict_macros(seeded, False)
    long = "Chicken burrito bowl " + "with extra guacamole and black beans " * 4 + "end"
    meal = await _logged_meal(seeded, description=long)
    food = str(meal["items"][0]["food_id"])

    async def described_after(**fields: Any) -> str:
        args = {
            "id": str(meal["id"]),
            "items": [{"food_id": food, "amount": amount, "unit": "each"}],
        }
        answered = await call_tool(OWNER, "update_meal", {**args, **fields})
        assert answered.get("isError") is not True, text(answered)
        return str(_meals(seeded)[0][0])

    assert await described_after() == long
    # A new text sent along is taken; items that end the quick log name the meal.
    assert await described_after(description="Burrito bowl") == "Burrito bowl"
    eggs = {"food_id": EGGS, "amount": 2, "unit": "each"}
    own = {"food_id": food, "amount": amount, "unit": "each"}
    name = str(meal["items"][0]["label"])
    assert (
        await described_after(items=[own, eggs])
        == f"{amount} each {name} + 2 each Eggs"
    )
    assert await described_after() == f"{amount} each {name}"
    assert await described_after(items=[eggs]) == "2 each Eggs"


# ---------------------------------------------------------------------------
# Locked meals (`strict-macros`): Locked meals: while ``strict-macros`` is on a meal's totals are the sum of its items,
# and a meal with no items is locked. Each test makes its meals with the flag off (the
# way every meal made before the flag was), turns it on, and asks over REST and over the
# tool. With the flag off every answer is the one it always was.
#
# Three shapes of meal: an item meal (a log sheet's, from foods), a quick log (typed
# totals, which made a food and one item of it) and a locked meal (totals only: what an
# import wrote, and what every meal was before items).

LK_AT = "2026-11-30T12:00:00.000Z"
LK_MEALS = "/api/v1/nutrition/meals"
LK_SHAPES = ["item meal", "quick log", "locked meal"]
LK_NUTRIENTS = [
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
]
LK_TOTALS_FROM_ITEMS = (
    "A meal's totals are the sum of its items. Change an item's amount instead."
)
LK_NEEDS_ITEM = "A meal needs at least one item; delete the meal instead"
LK_LOCKED = (
    "This meal has no items, so its totals and items cannot change. Its time, meal "
    "type, description and notes can, and it can be deleted."
)
LK_LOCKED_AGAIN = (
    "This meal has no items, so it cannot be logged again. Delete it, or log a meal "
    "with items."
)
LK_BOTH = (
    "A meal's totals are the sum of its items. Send the items without totals, or "
    "the totals without items."
)
LK_EGGS = [{"food_id": EGGS, "amount": 2, "unit": "each"}]
LK_MILK = [{"food_id": MILK, "amount": 200, "unit": "ml"}]


async def _lk_session_call(
    real: RealDb, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    """A request to the app as ``user_id``, signed in."""
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


@pytest.fixture
def lk_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-12-02T03:30:00.000Z")


@dataclass(frozen=True)
class LkAnswer:
    """What one request answered, the same for a route and for a tool."""

    ok: bool
    code: str | None
    detail: str
    body: Any


async def _lk_household() -> str:
    return HOUSEHOLD_ID


async def _lk_meal(real: RealDb, shape: str, label: str = "") -> str:
    """The id of a meal of ``shape``, written with ``strict-macros`` off. A second
    meal of one shape needs its own ``label``: the same meal twice is one write."""
    set_strict_macros(real, False)
    known = {str(r[0]) for r in real.rows("select id::text from public.meals")}
    if shape == "locked meal":
        await service.insert_meal(
            OWNER,
            OWNER_ID,
            service.MealWrite(
                description=f"Soup{label}",
                meal_type="lunch",
                calories=300,
                protein_g=12,
                carbs_g=30,
                fat_g=9,
                logged_at=LK_AT,
            ),
        )
    elif shape == "quick log":
        await service.log_meal(
            OWNER,
            OWNER_ID,
            service.MealWrite(
                description=f"Mum's lasagne{label}",
                meal_type="dinner",
                calories=612,
                protein_g=31,
                carbs_g=60,
                fat_g=24,
                logged_at=LK_AT,
            ),
            None,
            _lk_household,
        )
    else:
        logged = await call_tool(
            OWNER,
            "log_meal",
            {
                "meal_type": "lunch",
                "description": f"Eggs{label}",
                "items": LK_EGGS,
                "logged_at": LK_AT,
            },
        )
        assert not logged.get("isError"), text(logged)
    (made,) = {
        str(r[0]) for r in real.rows("select id::text from public.meals")
    } - known
    return made


def _lk_only_meal(real: RealDb) -> str:
    ((meal_id,),) = real.rows("select id::text from public.meals")
    return str(meal_id)


def _lk_state(real: RealDb, meal_id: str) -> dict[str, Any]:
    """The meal and its items as stored, for 'nothing changed' and 'it changed'."""
    (meal,) = real.rows(
        "select description, meal_type, calories, protein_g, carbs_g, fat_g, "
        "fiber_g, sugar_g, alcohol_g, caffeine_mg, servings, "
        "to_char(logged_at at time zone 'UTC', 'YYYY-MM-DD HH24:MI'), "
        "notes from public.meals where id = %s",
        (meal_id,),
    )
    items = real.rows(
        "select food_id::text, amount::float8, unit from public.meal_items "
        "where meal_id = %s order by sort_order, id",
        (meal_id,),
    )
    return {"meal": meal, "items": items}


async def _lk_rest(
    real: RealDb, method: str, path: str, body: Any = None, user_id: str = OWNER_ID
) -> LkAnswer:
    res = await _lk_session_call(real, user_id, method, path, body)
    ok = res.status_code < 400
    data = res.json() if res.content else None
    return LkAnswer(
        ok,
        None if ok or not data else data.get("code"),
        "" if ok or not data else str(data.get("detail")),
        data,
    )


async def _lk_tool(name: str, args: dict[str, Any]) -> LkAnswer:
    result = await call_tool(OWNER, name, args)
    if not result.get("isError"):
        return LkAnswer(True, None, "", text(result))
    detail = text(result)
    return LkAnswer(False, None, detail.removeprefix("Error: "), detail)


async def _lk_update(
    real: RealDb, via: str, meal_id: str, body: dict[str, Any]
) -> LkAnswer:
    if via == "REST":
        return await _lk_rest(real, "PATCH", f"{LK_MEALS}/{meal_id}", body)
    return await _lk_tool("update_meal", {"id": meal_id, **body})


def _lk_refused(answer: LkAnswer, code: str, detail: str, via: str) -> None:
    assert not answer.ok, answer
    # A route names the code; a tool answers in the words.
    if via == "REST":
        assert answer.code == code, answer
        assert answer.detail == detail
    else:
        assert answer.detail.startswith(detail), answer


# ---------------------------------------------------------------------------
# Flag off: every answer is what it always was


@pytest.mark.parametrize("via", ["REST", "MCP"])
@pytest.mark.parametrize("shape", LK_SHAPES)
async def test_locked_off_a_typed_total_still_changes_every_meal_shape(
    seeded: RealDb, shape: str, via: str
) -> None:
    meal_id = await _lk_meal(seeded, shape)
    before = _lk_state(seeded, meal_id)
    answer = await _lk_update(seeded, via, meal_id, {"calories": 111, "fiber_g": 3})
    assert answer.ok, answer
    after = _lk_state(seeded, meal_id)
    assert (after["meal"][2], after["meal"][6]) == (111, 3)
    # The items are the ones the meal had: only the totals moved.
    assert after["items"] == before["items"]


@pytest.mark.parametrize("shape", LK_SHAPES)
async def test_locked_off_a_null_nutrient_still_clears_it(
    seeded: RealDb, shape: str
) -> None:
    meal_id = await _lk_meal(seeded, shape)
    answer = await _lk_rest(
        seeded, "PATCH", f"{LK_MEALS}/{meal_id}", {"calories": None, "fat_g": None}
    )
    assert answer.ok, answer
    meal = _lk_state(seeded, meal_id)["meal"]
    assert (meal[2], meal[5]) == (None, None)


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_off_a_meal_with_no_items_takes_its_first_item(
    seeded: RealDb, via: str
) -> None:
    meal_id = await _lk_meal(seeded, "locked meal")
    answer = await _lk_update(seeded, via, meal_id, {"items": LK_EGGS})
    assert answer.ok, answer
    state = _lk_state(seeded, meal_id)
    assert [item[0] for item in state["items"]] == [EGGS]
    assert state["meal"][2] == 143  # 2 eggs of 50 g at 143 kcal per 100 g


async def test_locked_off_again_logs_a_meal_with_no_items(
    seeded: RealDb, lk_clock: None
) -> None:
    meal_id = await _lk_meal(seeded, "locked meal")
    answer = await _lk_rest(seeded, "POST", f"{LK_MEALS}/{meal_id}/again", {})
    assert answer.ok, answer
    assert len(seeded.rows("select 1 from public.meals")) == 2


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_off_an_empty_item_list_changes_nothing(
    seeded: RealDb, via: str
) -> None:
    meal_id = await _lk_meal(seeded, "item meal")
    before = _lk_state(seeded, meal_id)
    answer = await _lk_update(seeded, via, meal_id, {"items": []})
    assert answer.ok, answer
    assert _lk_state(seeded, meal_id) == before


async def test_locked_off_totals_sent_with_items_are_ignored_with_a_warning(
    seeded: RealDb,
) -> None:
    logged = await call_tool(
        OWNER,
        "log_meal",
        {
            "meal_type": "lunch",
            "description": "Eggs",
            "items": LK_EGGS,
            "calories": 9999,
            "logged_at": LK_AT,
        },
    )
    assert not logged.get("isError"), text(logged)
    assert "calories" in text(logged)
    assert "ignored" in text(logged).lower()
    assert seeded.rows("select calories from public.meals") == [(143,)]


async def test_locked_off_the_note_after_a_log_still_names_update_meal(
    seeded: RealDb,
) -> None:
    logged = await call_tool(
        OWNER,
        "log_meal",
        {
            "meal_type": "lunch",
            "description": "Eggs",
            "items": LK_EGGS,
            "logged_at": LK_AT,
        },
    )
    assert "fill it in with update_meal, id " in text(logged)


# ---------------------------------------------------------------------------
# Flag on: a typed total is refused on every shape, and nothing is written


@pytest.mark.parametrize("via", ["REST", "MCP"])
@pytest.mark.parametrize("shape", LK_SHAPES)
async def test_locked_on_every_nutrient_is_refused_on_every_meal_shape(
    seeded: RealDb, shape: str, via: str
) -> None:
    meal_id = await _lk_meal(seeded, shape)
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    for field in LK_NUTRIENTS:
        answer = await _lk_update(seeded, via, meal_id, {field: 5, "notes": "x"})
        _lk_refused(answer, "meal_totals_from_items", LK_TOTALS_FROM_ITEMS, via)
        assert table_state(seeded) == before, field


@pytest.mark.parametrize("via", ["REST", "MCP"])
@pytest.mark.parametrize("shape", LK_SHAPES)
async def test_locked_on_a_nutrient_of_zero_is_a_typed_total_and_refused(
    seeded: RealDb, shape: str, via: str
) -> None:
    meal_id = await _lk_meal(seeded, shape)
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    for field in LK_NUTRIENTS:
        answer = await _lk_update(seeded, via, meal_id, {field: 0})
        _lk_refused(answer, "meal_totals_from_items", LK_TOTALS_FROM_ITEMS, via)
    assert table_state(seeded) == before


@pytest.mark.parametrize("via", ["REST", "MCP"])
@pytest.mark.parametrize("shape", LK_SHAPES)
async def test_locked_on_a_nutrient_sent_with_items_is_refused_not_ignored(
    seeded: RealDb, shape: str, via: str
) -> None:
    meal_id = await _lk_meal(seeded, shape)
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    answer = await _lk_update(seeded, via, meal_id, {"calories": 5, "items": LK_MILK})
    _lk_refused(answer, "meal_totals_from_items", LK_TOTALS_FROM_ITEMS, via)
    assert table_state(seeded) == before


@pytest.mark.parametrize("shape", LK_SHAPES)
async def test_locked_on_a_null_nutrient_and_a_left_out_one_change_nothing(
    seeded: RealDb, shape: str
) -> None:
    """``null`` on a route is the same as leaving the field out: while the totals are
    the items' sum there is nothing to clear. (With the flag off it wrote NULL.)"""
    meal_id = await _lk_meal(seeded, shape)
    before = _lk_state(seeded, meal_id)
    set_strict_macros(seeded, True)
    answer = await _lk_rest(
        seeded,
        "PATCH",
        f"{LK_MEALS}/{meal_id}",
        {"calories": None, "protein_g": None, "fiber_g": None, "notes": "Hot"},
    )
    assert answer.ok, answer
    after = _lk_state(seeded, meal_id)
    assert after["meal"][:12] == before["meal"][:12]
    assert after["meal"][12] == "Hot"
    assert after["items"] == before["items"]


@pytest.mark.parametrize("via", ["REST", "MCP"])
@pytest.mark.parametrize("shape", LK_SHAPES)
async def test_locked_on_time_type_description_and_notes_still_change(
    seeded: RealDb, shape: str, via: str
) -> None:
    meal_id = await _lk_meal(seeded, shape)
    before = _lk_state(seeded, meal_id)
    set_strict_macros(seeded, True)
    answer = await _lk_update(
        seeded,
        via,
        meal_id,
        {
            "meal_type": "snack",
            "description": "Renamed",
            "notes": "With rice",
            "logged_at": "2026-11-30T15:00:00.000Z",
        },
    )
    assert answer.ok, answer
    after = _lk_state(seeded, meal_id)
    assert after["meal"][:2] == ("Renamed", "snack")
    assert after["meal"][11].startswith("2026-11-30 15:00")
    assert after["meal"][12] == "With rice"
    # Totals and items are as they were.
    assert after["meal"][2:11] == before["meal"][2:11]
    assert after["items"] == before["items"]


# ---------------------------------------------------------------------------
# Flag on: a meal with no items is locked


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_on_a_locked_meal_refuses_items_the_first_one_too(
    seeded: RealDb, via: str
) -> None:
    meal_id = await _lk_meal(seeded, "locked meal")
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    answer = await _lk_update(seeded, via, meal_id, {"items": LK_EGGS})
    _lk_refused(answer, "meal_locked", LK_LOCKED, via)
    assert table_state(seeded) == before


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_on_a_nutrient_wins_over_the_lock(
    seeded: RealDb, via: str
) -> None:
    meal_id = await _lk_meal(seeded, "locked meal")
    set_strict_macros(seeded, True)
    answer = await _lk_update(seeded, via, meal_id, {"calories": 5, "items": LK_EGGS})
    _lk_refused(answer, "meal_totals_from_items", LK_TOTALS_FROM_ITEMS, via)


async def test_locked_on_again_refuses_a_locked_meal_and_logs_the_others(
    seeded: RealDb, lk_clock: None
) -> None:
    locked = await _lk_meal(seeded, "locked meal")
    quick = await _lk_meal(seeded, "quick log")
    items = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    refused = await _lk_rest(seeded, "POST", f"{LK_MEALS}/{locked}/again", {})
    _lk_refused(refused, "meal_locked", LK_LOCKED_AGAIN, "REST")
    assert table_state(seeded) == before
    for meal_id in (quick, items):
        again = await _lk_rest(seeded, "POST", f"{LK_MEALS}/{meal_id}/again", {})
        assert again.ok, again
    assert len(seeded.rows("select 1 from public.meals")) == 5


async def test_locked_on_the_edit_sheet_keeps_a_locked_meal_s_servings(
    seeded: RealDb, lk_clock: None
) -> None:
    meal_id = await _lk_meal(seeded, "locked meal")
    set_strict_macros(seeded, True)
    path = f"{LK_MEALS}/{meal_id}/sheet-edit"
    body = {"meal_type": "lunch", "logged_time": "03:30"}
    before = table_state(seeded)
    refused = await _lk_rest(seeded, "POST", path, {**body, "servings": 2})
    _lk_refused(refused, "meal_locked", LK_LOCKED, "REST")
    assert table_state(seeded) == before
    # Its time and slot still change, with the servings as they are.
    moved = await _lk_rest(
        seeded, "POST", path, {**body, "meal_type": "dinner", "servings": 1}
    )
    assert moved.ok, moved
    state = _lk_state(seeded, meal_id)
    assert (state["meal"][1], state["meal"][2], state["meal"][10]) == (
        "dinner",
        300,
        None,
    )


@pytest.mark.parametrize("scope", ["one", "following"])
@pytest.mark.parametrize("shape", LK_SHAPES)
async def test_locked_on_a_meal_of_any_shape_can_be_deleted(
    seeded: RealDb, shape: str, scope: str
) -> None:
    meal_id = await _lk_meal(seeded, shape)
    set_strict_macros(seeded, True)
    gone = await _lk_rest(seeded, "DELETE", f"{LK_MEALS}/{meal_id}?scope={scope}")
    assert gone.ok, gone
    assert seeded.rows("select 1 from public.meals") == []
    assert seeded.rows("select 1 from public.meal_items") == []


async def test_locked_on_a_range_of_locked_meals_is_deleted_from_a_day_on(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, False)
    logged = await service.log_meal(
        OWNER,
        OWNER_ID,
        service.MealWrite(
            description="Lunch box", meal_type="lunch", calories=400, logged_at=LK_AT
        ),
        None,
        _lk_household,
        through="2026-12-02",
    )
    assert len(logged.meal_ids) == 3
    assert seeded.rows("select 1 from public.meal_items") == []
    ids = [
        str(r[0])
        for r in seeded.rows("select id::text from public.meals order by logged_at")
    ]
    set_strict_macros(seeded, True)
    gone = await _lk_rest(seeded, "DELETE", f"{LK_MEALS}/{ids[1]}?scope=following")
    assert gone.ok, gone
    left = [str(r[0]) for r in seeded.rows("select id::text from public.meals")]
    assert left == [ids[0]]


# ---------------------------------------------------------------------------
# Flag on: an item meal keeps at least one item


@pytest.mark.parametrize("via", ["REST", "MCP"])
@pytest.mark.parametrize("shape", ["item meal", "quick log"])
async def test_locked_on_an_edit_that_would_leave_no_item_is_refused(
    seeded: RealDb, shape: str, via: str
) -> None:
    meal_id = await _lk_meal(seeded, shape)
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    answer = await _lk_update(seeded, via, meal_id, {"items": []})
    _lk_refused(answer, "meal_needs_item", LK_NEEDS_ITEM, via)
    assert table_state(seeded) == before


async def test_locked_on_an_empty_item_list_on_a_locked_meal_changes_nothing(
    seeded: RealDb,
) -> None:
    meal_id = await _lk_meal(seeded, "locked meal")
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    answer = await _lk_rest(
        seeded, "PATCH", f"{LK_MEALS}/{meal_id}", {"items": [], "notes": None}
    )
    assert answer.ok, answer
    assert table_state(seeded) == before


async def test_locked_on_a_meal_patch_that_empties_the_items_is_refused_in_the_service(
    seeded: RealDb,
) -> None:
    """The only way into ``update_meal`` that is not a route, a tool or the edit
    sheet: a caller that builds the patch itself cannot leave a meal with none."""
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    with pytest.raises(ApiError) as caught:
        await service.update_meal(
            OWNER,
            OWNER_ID,
            meal_id,
            service.MealPatch(items=[], item_digest="x"),
            strict=True,
        )
    assert caught.value.code is Code.meal_needs_item
    assert table_state(seeded) == before


async def test_locked_on_the_edit_sheet_cannot_remove_an_item(
    seeded: RealDb, lk_clock: None
) -> None:
    """The sheet takes an amount for each item, and an amount is more than zero: a
    form that leaves the item out is refused as it always was, and nothing goes."""
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    answer = await _lk_rest(
        seeded,
        "POST",
        f"{LK_MEALS}/{meal_id}/sheet-edit",
        {"meal_type": "lunch", "logged_time": "03:30", "item_amounts": {}},
    )
    assert not answer.ok
    assert answer.body["detail"] == "Enter an amount greater than zero."
    assert table_state(seeded) == before


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_on_new_items_replace_an_item_meal_s_items(
    seeded: RealDb, via: str
) -> None:
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, True)
    answer = await _lk_update(seeded, via, meal_id, {"items": LK_MILK})
    assert answer.ok, answer
    state = _lk_state(seeded, meal_id)
    assert [item[0] for item in state["items"]] == [MILK]
    assert state["meal"][2] == 128  # 200 ml at 64 kcal per 100 ml


# ---------------------------------------------------------------------------
# Totals and items together on a new meal


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_on_a_log_of_items_and_typed_totals_is_refused(
    seeded: RealDb, via: str
) -> None:
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    body = {
        "meal_type": "lunch",
        "description": "Eggs",
        "items": LK_EGGS,
        "calories": 500,
        "logged_at": LK_AT,
    }
    if via == "REST":
        answer = await _lk_rest(seeded, "POST", LK_MEALS, body)
    else:
        answer = await _lk_tool("log_meal", body)
    _lk_refused(answer, "meal_totals_from_items", LK_BOTH, via)
    assert table_state(seeded) == before


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_on_a_log_of_a_new_food_by_name_and_totals_makes_no_food(
    seeded: RealDb, via: str
) -> None:
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    body = {
        "meal_type": "lunch",
        "description": "Fruit",
        "items": [{"name": "Dragon fruit", "amount": 1, "unit": "each"}],
        "protein_g": 4,
        "logged_at": LK_AT,
    }
    if via == "REST":
        answer = await _lk_rest(seeded, "POST", LK_MEALS, body)
    else:
        answer = await _lk_tool("log_meal", body)
    _lk_refused(answer, "meal_totals_from_items", LK_BOTH, via)
    assert table_state(seeded) == before


@pytest.mark.parametrize("value", [0, 7])
@pytest.mark.parametrize("field", LK_NUTRIENTS)
@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_on_a_log_of_items_with_any_one_typed_total_is_refused(
    seeded: RealDb, via: str, field: str, value: int
) -> None:
    """Every way of sending a total with items is the one refusal: each of the eight
    nutrition fields, a zero as much as a figure. With the flag off the same log
    goes through as it always did, the items' totals kept."""
    body = {
        "meal_type": "lunch",
        "description": "Eggs",
        "items": LK_EGGS,
        field: value,
        "logged_at": LK_AT,
    }

    async def send() -> LkAnswer:
        if via == "REST":
            return await _lk_rest(seeded, "POST", LK_MEALS, body)
        return await _lk_tool("log_meal", body)

    set_strict_macros(seeded, True)
    before = table_state(seeded)
    _lk_refused(await send(), "meal_totals_from_items", LK_BOTH, via)
    assert table_state(seeded) == before
    set_strict_macros(seeded, False)
    assert (await send()).ok
    assert len(seeded.rows("select 1 from public.meals")) == 1


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_on_items_alone_and_typed_totals_alone_still_log(
    seeded: RealDb, via: str
) -> None:
    set_strict_macros(seeded, True)
    typed = {
        "meal_type": "dinner",
        "description": "Pasta bake",
        "calories": 700,
        "protein_g": 30,
        "carbs_g": 80,
        "fat_g": 20,
        "logged_at": LK_AT,
    }
    items = {
        "meal_type": "lunch",
        "description": "Eggs",
        "items": LK_EGGS,
        "logged_at": LK_AT,
    }
    for body in (typed, items):
        if via == "REST":
            answer = await _lk_rest(seeded, "POST", LK_MEALS, body)
        else:
            answer = await _lk_tool("log_meal", body)
        assert answer.ok, answer
    assert len(seeded.rows("select 1 from public.meals")) == 2
    # Both have an item: neither is locked.
    assert seeded.rows(
        "select count(*) from public.meals m where not exists "
        "(select 1 from public.meal_items i where i.meal_id = m.id)"
    ) == [(0,)]


# ---------------------------------------------------------------------------
# One rule: the function decides every refusal, whichever way a meal is changed


def _lk_never_locked(count: int) -> bool:
    return False


def _lk_always_locked(count: int) -> bool:
    return True


async def test_locked_one_function_decides_every_refusal(
    seeded: RealDb, lk_clock: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flip ``is_locked_meal`` and the item change, the edit sheet and Again all follow:
    nothing else in the nutrition domain decides what a locked meal is."""
    items = await _lk_meal(seeded, "item meal")

    async def refusals(round_: str) -> list[str | None]:
        found: list[LkAnswer] = []
        for how in ("items", "again", "servings"):
            locked = await _lk_meal(seeded, "locked meal", f"{round_} {how}")
            set_strict_macros(seeded, True)
            if how == "items":
                found.append(
                    await _lk_update(seeded, "REST", locked, {"items": LK_EGGS})
                )
            elif how == "again":
                found.append(
                    await _lk_rest(seeded, "POST", f"{LK_MEALS}/{locked}/again", {})
                )
            else:
                found.append(
                    await _lk_rest(
                        seeded,
                        "POST",
                        f"{LK_MEALS}/{locked}/sheet-edit",
                        {"meal_type": "lunch", "logged_time": "03:30", "servings": 2},
                    )
                )
        found.append(await _lk_rest(seeded, "POST", f"{LK_MEALS}/{items}/again", {}))
        return [a.code for a in found]

    assert await refusals("rule") == [
        "meal_locked",
        "meal_locked",
        "meal_locked",
        None,
    ]
    monkeypatch.setattr(service, "is_locked_meal", _lk_never_locked)
    assert await refusals("never") == [None, None, None, None]
    monkeypatch.setattr(service, "is_locked_meal", _lk_always_locked)
    again = await _lk_rest(seeded, "POST", f"{LK_MEALS}/{items}/again", {})
    assert again.code == "meal_locked"


@pytest.mark.parametrize(
    ("count", "locked"), [(0, True), (1, False), (2, False), (17, False)]
)
def test_locked_a_meal_is_locked_when_it_has_no_items(count: int, locked: bool) -> None:
    assert service.is_locked_meal(count) is locked


# ---------------------------------------------------------------------------
# What a refusal does not say, and what the note says


async def test_locked_on_the_note_after_a_log_does_not_name_update_meal(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    logged = await call_tool(
        OWNER,
        "log_meal",
        {
            "meal_type": "lunch",
            "description": "Eggs",
            "items": LK_EGGS,
            "logged_at": LK_AT,
        },
    )
    note = text(logged)
    assert "Not recorded on this meal: fiber_g" in note
    assert "update_meal" not in note
    assert "cannot be filled in on the meal" in note


async def test_locked_on_the_note_after_an_edit_does_not_name_update_meal(
    seeded: RealDb,
) -> None:
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, True)
    edited = await call_tool(OWNER, "update_meal", {"id": meal_id, "notes": "Hot"})
    assert not edited.get("isError"), text(edited)
    assert "Not recorded on this meal" in text(edited)
    assert "update_meal" not in text(edited)


# ---------------------------------------------------------------------------
# The ways round the lock


async def test_locked_on_again_of_another_person_s_meal_is_not_found(
    seeded: RealDb, lk_clock: None
) -> None:
    meal_id = await _lk_meal(seeded, "locked meal")
    set_strict_macros(seeded, True)
    other = await _lk_rest(
        seeded, "POST", f"{LK_MEALS}/{meal_id}/again", {}, user_id=MEMBER_ID
    )
    assert not other.ok
    assert other.code == "not_found"


async def test_locked_on_a_retry_with_the_same_key_is_found_not_written(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    body = {
        "meal_type": "dinner",
        "description": "Pasta bake",
        "calories": 700,
        "protein_g": 30,
        "carbs_g": 80,
        "fat_g": 20,
        "logged_at": LK_AT,
        "idempotency_key": "k-lock-1",
    }
    first = await _lk_rest(seeded, "POST", LK_MEALS, body)
    again = await _lk_rest(seeded, "POST", LK_MEALS, body)
    assert first.ok
    assert again.ok
    assert again.body["deduplicated"] is True
    assert len(seeded.rows("select 1 from public.meals")) == 1


async def test_locked_on_an_import_writes_totals_only_meals_that_arrive_locked(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    imported = await call_tool(
        OWNER,
        "bulk_import_meals",
        {
            "meals": [
                {
                    "meal_type": "lunch",
                    "description": "Old soup",
                    "calories": 250,
                    "protein_g": 9,
                    "logged_at": "2026-10-01T12:00:00.000Z",
                    "source_line": 1,
                }
            ],
            "expected_row_count": 1,
        },
    )
    assert not imported.get("isError"), text(imported)
    assert seeded.rows("select calories, protein_g from public.meals") == [(250, 9)]
    assert seeded.rows("select 1 from public.meal_items") == []
    meal_id = _lk_only_meal(seeded)
    again = await _lk_update(seeded, "MCP", meal_id, {"items": LK_EGGS})
    assert not again.ok
    assert "no items" in again.detail


async def test_locked_on_deleting_then_undoing_a_meal_restores_it_as_it_was(
    seeded: RealDb,
) -> None:
    seeded.execute("update public.household_members set agents_can_delete = true")
    kept: dict[str, dict[str, Any]] = {}
    for shape in ("locked meal", "item meal"):
        meal_id = await _lk_meal(seeded, shape)
        kept[meal_id] = _lk_state(seeded, meal_id)
        set_strict_macros(seeded, True)
        gone = await call_tool(OWNER, "delete_meal", {"id": meal_id})
        assert not gone.get("isError"), text(gone)
        assert seeded.rows("select 1 from public.meals where id = %s", (meal_id,)) == []
        action = seeded.scalar(
            "select id::text from public.agent_actions where tool = 'delete_meal' "
            "order by created_at desc limit 1"
        )
        await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action))
        assert _lk_state(seeded, meal_id) == kept[meal_id]


# ---------------------------------------------------------------------------
# The flag is read once for a write, so a flip in the middle of one cannot split it


@dataclass
class LkFlagReads:
    """Reads of ``strict_macros_on`` made by the nutrition service, and a flip to run
    after the first one."""

    reads: int = 0
    flip_to: bool | None = None


def _lk_spy_on_the_flag(monkeypatch: pytest.MonkeyPatch, real: RealDb) -> LkFlagReads:
    seen = LkFlagReads()
    original = foods.strict_macros_on

    async def spy(household_id: str) -> bool:
        value = await original(household_id)
        frame = inspect.currentframe()
        caller = (
            frame.f_back.f_globals.get("__name__") if frame and frame.f_back else None
        )
        if caller == service.__name__:
            seen.reads += 1
            if seen.reads == 1 and seen.flip_to is not None:
                set_strict_macros(real, seen.flip_to)
        return value

    monkeypatch.setattr(foods, "strict_macros_on", spy)
    return seen


@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize(
    "write",
    [
        "edit_meal with items",
        "edit_meal with a note",
        "log_meal with items",
        "log_meal with typed totals",
        "log_again",
        "edit_from_sheet",
    ],
)
async def test_locked_the_flag_is_read_once_for_a_write(
    seeded: RealDb,
    monkeypatch: pytest.MonkeyPatch,
    lk_clock: None,
    write: str,
    flag: bool,
) -> None:
    """Counts this domain's reads: the foods domain's check of a food's numbers reads
    the flag itself."""
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, flag)
    seen = _lk_spy_on_the_flag(monkeypatch, seeded)
    await _lk_do(write, meal_id)
    assert seen.reads == 1, write


async def _lk_do(write: str, meal_id: str) -> None:
    if write == "edit_meal with items":
        await service.edit_meal(
            OWNER, OWNER_ID, meal_id, {}, [_lk_spec(MILK, 200, "ml")], _lk_household
        )
    elif write == "edit_meal with a note":
        await service.edit_meal(
            OWNER, OWNER_ID, meal_id, {"notes": "Hot"}, None, _lk_household
        )
    elif write == "log_meal with items":
        await service.log_meal(
            OWNER,
            OWNER_ID,
            service.MealWrite(description="Eggs", meal_type="lunch", logged_at=LK_AT),
            [_lk_spec(EGGS, 1, "each")],
            _lk_household,
        )
    elif write == "log_meal with typed totals":
        await service.log_meal(
            OWNER,
            OWNER_ID,
            service.MealWrite(
                description="Pasta",
                meal_type="lunch",
                calories=700,
                protein_g=30,
                carbs_g=80,
                fat_g=20,
                logged_at=LK_AT,
            ),
            None,
            _lk_household,
        )
    elif write == "log_again":
        meal = await service.get_meal(OWNER, OWNER_ID, meal_id)
        assert meal is not None
        await service.log_again(OWNER, OWNER_ID, HOUSEHOLD_ID, meal, None, None)
    else:
        meal = await service.get_meal(OWNER, OWNER_ID, meal_id)
        assert meal is not None
        item = meal["items"][0]["id"]
        await service.edit_from_sheet(
            OWNER,
            OWNER_ID,
            HOUSEHOLD_ID,
            meal,
            service.SheetEdit("lunch", "03:30", {item: 3}, None),
        )


def _lk_spec(food_id: str, amount: float, unit: str) -> service.MealItemSpec:
    return service.MealItemSpec(food_id=food_id, amount=amount, unit=unit)


async def test_locked_a_flag_turned_on_in_the_middle_of_a_write_leaves_all_of_it(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write read the flag Off and went on as an Off write: its new items and its
    totals are written together, and nothing is refused halfway."""
    meal_id = await _lk_meal(seeded, "item meal")
    seen = _lk_spy_on_the_flag(monkeypatch, seeded)
    seen.flip_to = True
    await service.edit_meal(
        OWNER,
        OWNER_ID,
        meal_id,
        {"notes": "Hot", "calories": 1},
        [_lk_spec(MILK, 200, "ml")],
        _lk_household,
    )
    state = _lk_state(seeded, meal_id)
    assert [item[0] for item in state["items"]] == [MILK]
    assert state["meal"][12] == "Hot"
    assert state["meal"][2] == 128
    assert seen.reads == 1


async def test_locked_a_flag_turned_off_in_the_middle_of_a_write_leaves_none_of_it(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write read the flag On: the typed total is refused, and nothing is written
    although the flag is Off again by the time the write would run."""
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    before.pop("feature_flag_values")
    seen = _lk_spy_on_the_flag(monkeypatch, seeded)
    seen.flip_to = False
    with pytest.raises(ApiError) as caught:
        await service.edit_meal(
            OWNER,
            OWNER_ID,
            meal_id,
            {"notes": "Hot", "calories": 1},
            [_lk_spec(MILK, 200, "ml")],
            _lk_household,
        )
    assert caught.value.code is Code.meal_totals_from_items
    after = table_state(seeded)
    after.pop("feature_flag_values")
    assert after == before


async def test_locked_a_flag_turned_on_in_the_middle_of_a_log_writes_it_whole(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _lk_spy_on_the_flag(monkeypatch, seeded)
    seen.flip_to = True
    logged = await service.log_meal(
        OWNER,
        OWNER_ID,
        service.MealWrite(
            description="Eggs", meal_type="lunch", calories=900, logged_at=LK_AT
        ),
        [_lk_spec(EGGS, 2, "each")],
        _lk_household,
    )
    # Read Off: the totals sent with items are ignored, as they were.
    assert logged.strict is False
    assert seeded.rows("select calories from public.meals") == [(143,)]
    assert len(seeded.rows("select 1 from public.meal_items")) == 1


# ---------------------------------------------------------------------------
# A household's meals.csv imported into a fresh household


async def test_locked_the_meals_csv_imports_into_a_fresh_household_as_locked_meals(
    seeded: RealDb, lk_clock: None
) -> None:
    """Every kind of meal exports as totals and imports as totals: the same numbers,
    no items, so with the flag on every one of them arrives locked. A quick log, whose
    item is its food, is one of them. The import is not refused."""
    await _lk_meal(seeded, "item meal")
    await _lk_meal(seeded, "quick log")
    await _lk_meal(seeded, "locked meal")
    seeded.execute(
        "update public.meals set fiber_g = 1.25, sugar_g = 0.1 where fiber_g is null and sugar_g is null and calories = 300"
    )
    await service.export_all_data(OWNER, OWNER_ID, SECRET)
    rows = bun_live(
        WIDGET_PARSE, {"csv": files_of(archive_of(seeded, OWNER_ID))["meals.csv"]}
    )
    assert len(rows) == 3
    set_strict_macros(seeded, True)
    set_strict_macros(seeded, True, OTHER_HOUSEHOLD_ID)

    result = await service.import_meals(
        UserActor(OTHER_OWNER_ID, OTHER_HOUSEHOLD_ID),
        OTHER_OWNER_ID,
        service.BulkImport(
            meals=[service.ImportRow(**row) for row in rows],
            expected_row_count=len(rows),
        ),
    )
    assert isinstance(result, service.ImportResult)
    assert result.summary["created"] == 3

    columns = (
        "description, meal_type, calories, protein_g::float8, carbs_g::float8, "
        "fat_g::float8, fiber_g::float8, sugar_g::float8, alcohol_g::float8, "
        "caffeine_mg::float8, notes"
    )
    mine = seeded.rows(
        f"select {columns} from public.meals where user_id = %s "  # noqa: S608
        "order by description",
        (OWNER_ID,),
    )
    theirs = seeded.rows(
        f"select {columns} from public.meals where user_id = %s "  # noqa: S608
        "order by description",
        (OTHER_OWNER_ID,),
    )
    assert len(theirs) == 3
    assert theirs == mine
    assert (
        seeded.rows(
            "select 1 from public.meal_items where user_id = %s", (OTHER_OWNER_ID,)
        )
        == []
    )

    page = await _lk_rest(
        seeded,
        "GET",
        "/api/v1/views/log-pages/today?date=2026-11-30",
        user_id=OTHER_OWNER_ID,
    )
    shown = page.body["page"]["meals"]
    assert sorted(m["description"] for m in shown) == [
        "Eggs",
        "Mum's lasagne",
        "Soup",
    ]
    assert [m["locked"] for m in shown] == [True, True, True]
    imported = str(shown[0]["id"])
    refused = await _lk_rest(
        seeded,
        "PATCH",
        f"{LK_MEALS}/{imported}",
        {"items": LK_EGGS},
        user_id=OTHER_OWNER_ID,
    )
    assert refused.code == "meal_locked"


# ---------------------------------------------------------------------------
# Awkward ids, numbers and text: one table each, over the values a caller can send

# A typed total as the request reads it today: whether the value is a figure the field
# takes (``""`` and ``"-0"`` read as zero, ``" 7 "`` as 7), or is not valid.
LK_NUMBERS: list[tuple[str, bool]] = [
    ("", True),
    ("0", True),
    ("-0", True),
    ("-1", False),
    ("007", True),
    (" 7 ", True),
    ("0.1", True),
    ("1,5", False),
    ("1e9", False),
    ("9007199254740993", False),
    ("NaN", False),
    ("Infinity", False),
    ("\u0663", False),
]


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_every_printed_number_is_refused_or_invalid_as_it_always_was(
    seeded: RealDb, via: str
) -> None:
    for n, (value, takes) in enumerate(LK_NUMBERS):
        off = await _lk_meal(seeded, "item meal", f" off {n}")
        on = await _lk_meal(seeded, "item meal", f" on {n}")
        set_strict_macros(seeded, False)
        was = await _lk_update(seeded, via, off, {"calories": value})
        set_strict_macros(seeded, True)
        before = table_state(seeded)
        now = await _lk_update(seeded, via, on, {"calories": value})
        assert was.ok is takes, (value, was)
        if takes:
            # A figure the field takes is a typed total: refused, nothing written.
            _lk_refused(now, "meal_totals_from_items", LK_TOTALS_FROM_ITEMS, via)
        else:
            # A value that is not a figure is the answer it always was.
            assert (now.ok, now.code, now.detail) == (was.ok, was.code, was.detail)
        assert table_state(seeded) == before, value


LK_IDS = [
    "",
    "0",
    "-1",
    "not-a-uuid",
    "00000000-0000-0000-0000-000000000000",
    "3F2504E0-4F89-11D3-9A0C-0305E82C3301",
    "id with space",
    "../x",
    "a" * 200,
]


async def _lk_by_id(
    real: RealDb, via: str, meal_id: str, body: dict[str, Any]
) -> LkAnswer:
    if via == "REST":
        return await _lk_rest(
            real, "PATCH", f"{LK_MEALS}/{quote(meal_id, safe='')}", body
        )
    return await _lk_tool("update_meal", {"id": meal_id, **body})


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_every_printed_id_answers_the_same_with_the_flag_on_and_off(
    seeded: RealDb, via: str
) -> None:
    """An id that names no meal has no items to count: the lock and the last-item rule
    never answer for it, and the answer is the one the flag off gives."""
    await _lk_meal(seeded, "locked meal")
    bodies: list[dict[str, Any]] = [{"items": LK_EGGS}, {"items": []}, {"notes": "x"}]
    for body in bodies:
        for meal_id in LK_IDS:
            set_strict_macros(seeded, False)
            was = await _lk_by_id(seeded, via, meal_id, body)
            set_strict_macros(seeded, True)
            before = table_state(seeded)
            now = await _lk_by_id(seeded, via, meal_id, body)
            assert (now.ok, now.code, now.detail) == (was.ok, was.code, was.detail), (
                meal_id,
                body,
            )
            assert not now.ok, (meal_id, body)
            assert table_state(seeded) == before, (meal_id, body)


@pytest.mark.parametrize("meal_id", LK_IDS)
async def test_locked_every_printed_id_is_not_found_by_again_with_the_flag_on(
    seeded: RealDb, lk_clock: None, meal_id: str
) -> None:
    await _lk_meal(seeded, "locked meal")
    path = f"{LK_MEALS}/{quote(meal_id, safe='')}/again"
    set_strict_macros(seeded, False)
    was = await _lk_rest(seeded, "POST", path, {})
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    answer = await _lk_rest(seeded, "POST", path, {})
    assert (answer.ok, answer.code, answer.detail) == (was.ok, was.code, was.detail)
    assert answer.code == "not_found"
    assert table_state(seeded) == before


@pytest.mark.parametrize("shape", ["item meal", "locked meal"])
@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_an_upper_case_meal_id_is_the_same_meal(
    seeded: RealDb, shape: str, via: str
) -> None:
    meal_id = (await _lk_meal(seeded, shape)).upper()
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    if shape == "item meal":
        answer = await _lk_update(seeded, via, meal_id, {"items": []})
        _lk_refused(answer, "meal_needs_item", LK_NEEDS_ITEM, via)
    else:
        answer = await _lk_update(seeded, via, meal_id, {"items": LK_EGGS})
        _lk_refused(answer, "meal_locked", LK_LOCKED, via)
    assert table_state(seeded) == before


LK_TEXTS = [
    "",
    " ",
    "a\nb",
    "tab\there",
    "a\u0000b",
    "\U0001f469\u200d\U0001f469\u200d\U0001f467",
    "\u05d0\u05d1\u05d2",
    "<script>",
    "'; --",
    "x" * 10000,
]


LK_PLAIN_TEXTS = [
    "\U0001f469\u200d\U0001f469\u200d\U0001f467",
    "\u05d0\u05d1\u05d2",
    "<script>",
    "'; --",
]


@pytest.mark.parametrize("field", ["description", "notes"])
@pytest.mark.parametrize("shape", LK_SHAPES)
async def test_locked_every_printed_text_is_taken_or_refused_as_it_is_with_the_flag_off(
    seeded: RealDb, shape: str, field: str
) -> None:
    """A locked meal's description and notes change, or are refused, the way any
    meal's always did; the flag adds nothing to what text can do."""
    for n, value in enumerate(LK_TEXTS):
        set_strict_macros(seeded, False)
        off = await _lk_meal(seeded, shape, f" {n}")
        was = await _lk_update(seeded, "REST", off, {field: value})
        column = 0 if field == "description" else 12
        stored_off = _lk_state(seeded, off)["meal"][column]
        seeded.execute("delete from public.meals where id = %s", (off,))
        on = await _lk_meal(seeded, shape, f" {n}")
        set_strict_macros(seeded, True)
        before = _lk_state(seeded, on)
        now = await _lk_update(seeded, "REST", on, {field: value})
        assert (now.ok, now.code, now.detail) == (was.ok, was.code, was.detail), value
        if value in LK_PLAIN_TEXTS:
            # Text with nothing to decode or trim is stored as sent.
            assert was.ok, value
            assert stored_off == value, value
        if was.ok:
            assert _lk_state(seeded, on)["meal"][column] == stored_off, value
        else:
            assert _lk_state(seeded, on) == before, value
        seeded.execute("delete from public.meals where id = %s", (on,))


# ---------------------------------------------------------------------------
# A log with neither items nor numbers, a retry, and two edits at once

LK_NO_NUMBERS = "This log needs calories, protein, carbs and fat."
LK_THROUGH = "2026-12-02"


async def _lk_log_no_numbers(
    real: RealDb, via: str, through: str | None = None, description: str = "Coffee"
) -> LkAnswer:
    """A log of ``description`` alone: no items and no number."""
    body: dict[str, Any] = {
        "meal_type": "snack",
        "description": description,
        "logged_at": LK_AT,
    }
    if through is not None:
        body["through"] = through
    if via == "REST":
        return await _lk_rest(real, "POST", LK_MEALS, body)
    return await _lk_tool("log_meal", body)


@pytest.mark.parametrize("via", ["REST", "MCP"])
@pytest.mark.parametrize("through", [None, LK_THROUGH], ids=["one day", "a range"])
async def test_locked_a_log_with_no_items_and_no_numbers_is_refused_with_the_flag_on(
    seeded: RealDb, lk_clock: None, via: str, through: str | None
) -> None:
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    answer = await _lk_log_no_numbers(seeded, via, through)
    assert not answer.ok, answer
    if via == "REST":
        assert answer.code == "needs_macros", answer
    assert LK_NO_NUMBERS in answer.detail, answer
    # Nothing is written: no meal, no item and no food.
    assert table_state(seeded) == before


@pytest.mark.parametrize("via", ["REST", "MCP"])
@pytest.mark.parametrize(
    ("through", "days"), [(None, 1), (LK_THROUGH, 3)], ids=["one day", "a range"]
)
async def test_locked_off_a_log_with_no_items_and_no_numbers_is_still_written(
    seeded: RealDb, lk_clock: None, via: str, through: str | None, days: int
) -> None:
    answer = await _lk_log_no_numbers(seeded, via, through)
    assert answer.ok, answer
    meals = seeded.rows(
        "select calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, alcohol_g, "
        "caffeine_mg from public.meals"
    )
    assert meals == [(None,) * 8] * days
    assert seeded.scalar("select count(*) from public.meal_items") == 0
    assert seeded.scalar("select count(*) from public.foods where name = 'Coffee'") == 0


async def test_locked_a_person_with_no_household_still_logs_a_meal_with_no_numbers(
    seeded: RealDb, lk_clock: None
) -> None:
    """The flag is a household's: someone in none has no food to keep and no switch,
    so their log of a description alone is the meal it always was."""
    set_strict_macros(seeded, True)
    seeded.execute(
        "insert into public.profiles (user_id) values (%s) on conflict do nothing",
        (LONER_ID,),
    )
    loner = UserActor(LONER_ID, None)
    for through in (None, LK_THROUGH):
        logged = await call_tool(
            loner,
            "log_meal",
            {
                "meal_type": "snack",
                "description": f"Coffee {through}",
                "logged_at": LK_AT,
                **({"through": through} if through else {}),
            },
        )
        assert not logged.get("isError"), text(logged)
    assert seeded.rows(
        "select count(*), count(calories) from public.meals where user_id = %s",
        (LONER_ID,),
    ) == [(4, 0)]
    assert seeded.scalar("select count(*) from public.meal_items") == 0


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_a_retry_of_a_log_with_no_numbers_written_before_the_flag_is_refused(
    seeded: RealDb, lk_clock: None, via: str
) -> None:
    """A retry is a log like any other: it is answered by the refusal, and no way
    through ``log_meal`` answers that meal with the note of a flag that is off."""
    first = await _lk_log_no_numbers(seeded, via)
    assert first.ok, first
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    retry = await _lk_log_no_numbers(seeded, via)
    assert not retry.ok, retry
    assert LK_NO_NUMBERS in retry.detail, retry
    assert table_state(seeded) == before


# ---------------------------------------------------------------------------
# A log refused for its numbers speaks of the log, not of a food

SL_ALL = "This log needs calories, protein, carbs and fat."
SL_NEXT_STEP = (
    " Ask the person for what is missing, then send the log again with all four "
    "macros: calories, protein_g, carbs_g and fat_g. If the household already has "
    "this food (search_food), log it with items instead: its food_id, an amount "
    "and a unit, and no totals."
)
SL_MACROS = ["calories", "protein_g", "carbs_g", "fat_g"]
# What the log is called, the numbers it sends, what the refusal says, and the macros
# it lacks. The household has Eggs with all four, and has no Coffee.
SL_LOGS: list[tuple[str, dict[str, float], str, list[str]]] = [
    ("Eggs", {}, SL_ALL, SL_MACROS),
    ("eggs", {}, SL_ALL, SL_MACROS),
    ("2 eggs", {}, SL_ALL, SL_MACROS),
    ("Coffee", {}, SL_ALL, SL_MACROS),
    ("Eggs", {"fiber_g": 3}, SL_ALL, SL_MACROS),
    (
        "Eggs",
        {"calories": 200},
        "This log needs protein, carbs and fat.",
        ["protein_g", "carbs_g", "fat_g"],
    ),
    (
        "Coffee",
        {"calories": 200, "protein_g": 5},
        "This log needs carbs and fat.",
        ["carbs_g", "fat_g"],
    ),
    (
        "eggs",
        {"protein_g": 12, "carbs_g": 1, "fat_g": 9},
        "This log needs calories.",
        ["calories"],
    ),
]


async def _sl_log(
    real: RealDb,
    via: str,
    description: str,
    numbers: dict[str, float],
    through: str | None = None,
) -> LkAnswer:
    """A log of ``description`` with the ``numbers`` it is given and no items."""
    body: dict[str, Any] = {
        "meal_type": "snack",
        "description": description,
        "logged_at": LK_AT,
        **numbers,
    }
    if through is not None:
        body["through"] = through
    if via == "REST":
        return await _lk_rest(real, "POST", LK_MEALS, body)
    return await _lk_tool("log_meal", body)


@pytest.mark.parametrize("via", ["REST", "MCP"])
@pytest.mark.parametrize("through", [None, LK_THROUGH], ids=["one day", "a range"])
async def test_locked_a_log_short_of_numbers_is_refused_as_the_log_whatever_its_name(
    seeded: RealDb, lk_clock: None, via: str, through: str | None
) -> None:
    """It is the log that lacks numbers, not a food: the household's Eggs, in any
    case and with an amount in front, and a name it has never seen, are all answered
    in the log's words, naming only what the log lacks."""
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    for description, numbers, said, missing in SL_LOGS:
        answer = await _sl_log(seeded, via, description, numbers, through)
        assert not answer.ok, (description, numbers, answer)
        if via == "REST":
            assert answer.detail == said, (description, numbers, answer)
            assert answer.body == {
                "type": answer.body["type"],
                "title": answer.body["title"],
                "status": 400,
                "detail": said,
                "code": "needs_macros",
                "missing": missing,
                "food_id": None,
                "name": description,
                "foods": [{"food_id": None, "name": description, "missing": missing}],
            }, (description, numbers)
        else:
            assert answer.detail == said + SL_NEXT_STEP, (description, numbers)
        assert table_state(seeded) == before, (description, numbers)


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_a_new_food_named_in_items_is_still_new_to_the_household(
    seeded: RealDb, lk_clock: None, via: str
) -> None:
    """The refusal of a food named in ``items`` is about that food, and it is new."""
    set_strict_macros(seeded, True)
    before = table_state(seeded)
    body = {
        "meal_type": "snack",
        "description": "Lunch",
        "logged_at": LK_AT,
        "items": [{"name": "Lentils", "amount": 100, "unit": "g"}],
    }
    answer = (
        await _lk_rest(seeded, "POST", LK_MEALS, body)
        if via == "REST"
        else await _lk_tool("log_meal", body)
    )
    assert not answer.ok, answer
    new = "Lentils is new to your household, so it needs calories, protein, carbs and fat."
    if via == "REST":
        assert answer.code == "needs_macros", answer
        assert answer.detail == new, answer
        assert answer.body["foods"] == [
            {"food_id": None, "name": "Lentils", "missing": SL_MACROS}
        ]
    else:
        assert answer.detail.startswith(new), answer
    assert table_state(seeded) == before


LK_WRITES = [
    "a log of items",
    "a quick log",
    "a retry of a quick log",
    "a range of quick logs",
    "an edit with items",
    "an edit with a note",
    "an edit with items and a note",
]


@pytest.mark.parametrize("flag", [False, True], ids=["flag off", "flag on"])
@pytest.mark.parametrize("write", LK_WRITES)
async def test_locked_every_log_and_edit_reports_the_flag_it_read_for_its_note(
    seeded: RealDb, lk_clock: None, write: str, flag: bool
) -> None:
    """``Logged.strict`` is what the tool's note reads: a write the flag was on for
    never answers as if it were off, a retry of an earlier write included."""
    meal_id = await _lk_meal(seeded, "item meal")
    quick = service.MealWrite(
        description="Pasta",
        meal_type="lunch",
        calories=700,
        protein_g=30,
        carbs_g=80,
        fat_g=20,
        logged_at=LK_AT,
    )
    if write in ("a retry of a quick log", "a range of quick logs"):
        # Written before the flag went on, so the call below is a retry of it.
        await service.log_meal(
            OWNER, OWNER_ID, quick, None, _lk_household, through=LK_THROUGH
        ) if write == "a range of quick logs" else await service.log_meal(
            OWNER, OWNER_ID, quick, None, _lk_household
        )
    set_strict_macros(seeded, flag)
    logged: service.Logged
    if write == "a log of items":
        logged = await service.log_meal(
            OWNER,
            OWNER_ID,
            service.MealWrite(description="Eggs", meal_type="lunch", logged_at=LK_AT),
            [_lk_spec(EGGS, 1, "each")],
            _lk_household,
        )
    elif write in ("a quick log", "a retry of a quick log"):
        logged = await service.log_meal(OWNER, OWNER_ID, quick, None, _lk_household)
    elif write == "a range of quick logs":
        logged = await service.log_meal(
            OWNER, OWNER_ID, quick, None, _lk_household, through=LK_THROUGH
        )
    else:
        logged = await service.edit_meal(
            OWNER,
            OWNER_ID,
            meal_id,
            {"notes": "Hot"} if "note" in write else {},
            [_lk_spec(MILK, 200, "ml")] if "items" in write else None,
            _lk_household,
        )
    assert logged.strict is flag, write


async def _lk_wait_for_a_lock(real: RealDb, task: asyncio.Task[Any]) -> None:
    """Until the edit under test is done or waits on a lock another connection holds
    (the row of its meal), at most five seconds."""
    for _ in range(100):
        if task.done() or real.scalar(
            "select count(*) from pg_locks where not granted"
        ):
            return
        await asyncio.sleep(0.05)


@asynccontextmanager
async def _lk_connection_holding(
    real: RealDb, meal_id: str, *statements: LiteralString
) -> AsyncGenerator[psycopg.AsyncConnection[Any]]:
    """A second connection that has run ``statements`` on the meal in a transaction
    it has not committed: it holds the meal's row lock, as an edit does between its
    ``update`` and its commit. The caller commits it."""
    async with await psycopg.AsyncConnection.connect(real.owner_url) as other:
        for statement in statements:
            await other.execute(
                statement, {"meal": meal_id, "milk": MILK, "household": HOUSEHOLD_ID}
            )
        yield other


LK_SWAP: tuple[LiteralString, ...] = (
    "update public.meals set calories = 128, protein_g = 6.8, carbs_g = 9.6, "
    "fat_g = 7.2 where id = %(meal)s",
    "delete from public.meal_items where meal_id = %(meal)s",
    "insert into public.meal_items (id, meal_id, user_id, household_id, food_id, "
    "label, amount, unit, grams, calories, protein_g, carbs_g, fat_g, sort_order, "
    "typed_totals) select gen_random_uuid(), id, user_id, %(household)s, %(milk)s, "
    "'Milk', 200, 'ml', 200, 128, 6.8, 9.6, 7.2, 0, false "
    "from public.meals where id = %(meal)s",
)


async def _lk_items_of_meal(real: RealDb, meal_id: str) -> list[tuple[str, float]]:
    return [
        (str(food), float(calories))
        for food, calories in real.rows(
            "select food_id::text, calories from public.meal_items "
            "where meal_id = %s order by sort_order, id",
            (meal_id,),
        )
    ]


@pytest.mark.parametrize("flag", [False, True], ids=["flag off", "flag on"])
async def test_locked_an_edit_racing_an_item_swap_answers_with_the_items_that_are_kept(
    seeded: RealDb, flag: bool
) -> None:
    """A description edit that waits for the meal's row while another edit swaps its
    item answers with the swapped item: the totals it reports are those items'."""
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, flag)
    async with _lk_connection_holding(seeded, meal_id, *LK_SWAP) as other:
        edit = asyncio.create_task(
            _lk_rest(seeded, "PATCH", f"{LK_MEALS}/{meal_id}", {"description": "Hot"})
        )
        await _lk_wait_for_a_lock(seeded, edit)
        await other.commit()
        answer = await edit
    assert answer.ok, answer
    meal = answer.body["meal"]
    assert [(i["food_id"], i["calories"]) for i in meal["items"]] == [(MILK, 128)]
    assert meal["calories"] == 128
    assert await _lk_items_of_meal(seeded, meal_id) == [(MILK, 128)]


async def test_locked_the_service_answers_with_the_items_a_racing_swap_left(
    seeded: RealDb,
) -> None:
    """The same race through the service, which the tool and the sheet share."""
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, True)
    async with _lk_connection_holding(seeded, meal_id, *LK_SWAP) as other:
        edit = asyncio.create_task(
            service.edit_meal(
                OWNER, OWNER_ID, meal_id, {"notes": "Hot"}, None, _lk_household
            )
        )
        await _lk_wait_for_a_lock(seeded, edit)
        await other.commit()
        logged = await edit
    assert [i["food_id"] for i in logged.meal["items"]] == [MILK]


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_an_edit_that_would_empty_a_meal_racing_a_swap_leaves_the_swapped_item(
    seeded: RealDb, via: str
) -> None:
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, True)
    async with _lk_connection_holding(seeded, meal_id, *LK_SWAP) as other:
        edit = asyncio.create_task(_lk_update(seeded, via, meal_id, {"items": []}))
        await _lk_wait_for_a_lock(seeded, edit)
        await other.commit()
        answer = await edit
    _lk_refused(answer, "meal_needs_item", LK_NEEDS_ITEM, via)
    assert await _lk_items_of_meal(seeded, meal_id) == [(MILK, 128)]


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_an_edit_that_adds_items_racing_an_edit_of_a_locked_meal_is_refused(
    seeded: RealDb, via: str
) -> None:
    meal_id = await _lk_meal(seeded, "locked meal")
    set_strict_macros(seeded, True)
    async with _lk_connection_holding(
        seeded, meal_id, "update public.meals set notes = 'Hot' where id = %(meal)s"
    ) as other:
        edit = asyncio.create_task(_lk_update(seeded, via, meal_id, {"items": LK_EGGS}))
        await _lk_wait_for_a_lock(seeded, edit)
        await other.commit()
        answer = await edit
    _lk_refused(answer, "meal_locked", LK_LOCKED, via)
    assert await _lk_items_of_meal(seeded, meal_id) == []


@pytest.mark.parametrize("via", ["REST", "MCP"])
async def test_locked_an_edit_counts_the_items_of_the_meal_as_the_edit_before_it_left_it(
    seeded: RealDb, via: str
) -> None:
    """The count an edit decides on is read under the meal's row lock, after any edit
    in front of it has committed: a meal the edit before it left with no items
    refuses the items the edit brings, however many it had when this one began."""
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, True)
    async with _lk_connection_holding(
        seeded,
        meal_id,
        "update public.meals set notes = 'Emptied' where id = %(meal)s",
        "delete from public.meal_items where meal_id = %(meal)s",
    ) as other:
        edit = asyncio.create_task(_lk_update(seeded, via, meal_id, {"items": LK_MILK}))
        await _lk_wait_for_a_lock(seeded, edit)
        await other.commit()
        answer = await edit
    _lk_refused(answer, "meal_locked", LK_LOCKED, via)
    assert await _lk_items_of_meal(seeded, meal_id) == []


async def test_locked_two_item_swaps_at_once_leave_one_of_them_and_its_totals(
    seeded: RealDb,
) -> None:
    meal_id = await _lk_meal(seeded, "item meal")
    set_strict_macros(seeded, True)
    swaps = await asyncio.gather(
        service.edit_meal(
            OWNER, OWNER_ID, meal_id, {}, [_lk_spec(MILK, 200, "ml")], _lk_household
        ),
        service.edit_meal(
            OWNER, OWNER_ID, meal_id, {}, [_lk_spec(EGGS, 4, "each")], _lk_household
        ),
        return_exceptions=True,
    )
    assert [s for s in swaps if isinstance(s, BaseException)] == []
    items = await _lk_items_of_meal(seeded, meal_id)
    assert len(items) == 1
    calories = seeded.scalar(
        "select calories from public.meals where id = %s", (meal_id,)
    )
    assert float(calories) == pytest.approx(items[0][1], abs=1)
