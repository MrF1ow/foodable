"""The meal write path against real Postgres, and the TypeScript server reading
what it writes (and the other way round); meal import's ``logged_at`` resolved as
TypeScript resolves it over a generated corpus, and ``meals.csv`` exported,
re-imported through either server and exported again, byte for byte."""

import asyncio
import contextlib
import io
import itertools
import json
import time
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
from fastmcp import FastMCP

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError
from foodable_api.core.guard import undo_agent_action
from foodable_api.core.mcp import RecordedTool, SentAsRecorded
from foodable_api.domains.foods import service as foods
from foodable_api.domains.foods import tools as foods_tools
from foodable_api.domains.nutrition import repository, service
from foodable_api.domains.nutrition import tools as nutrition_tools
from foodable_api.domains.recipes import tools as recipe_tools
from foodable_api.domains.water import tools as water_tools
from foodable_api.registry import DOMAINS
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    MEMBER_ID,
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


async def test_free_text_with_no_foods_is_logged_while_the_flag_is_on(
    seeded: RealDb,
) -> None:
    set_strict_macros(seeded, True)
    res = await call(
        seeded,
        "POST",
        "/meals",
        {
            "meal_type": "lunch",
            "description": "Soup",
            "calories": 300,
            "logged_at": AT,
        },
    )
    assert res.status_code == 201, res.text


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
