"""The meal write path against real Postgres, and the TypeScript server reading
what it writes (and the other way round); meal import's ``logged_at`` resolved as
TypeScript resolves it over a generated corpus, and ``meals.csv`` exported,
re-imported through either server and exported again, byte for byte."""

import itertools
from pathlib import Path
from typing import Any

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.db import run
from foodable_api.domains.nutrition import service
from tests.core.conftest import ADMIN_ID, HOUSEHOLD_ID, MEMBER_ID, OWNER_ID, RealDb
from tests.domains.nutrition.conftest import EGGS, MILK, MYSTERY, ts
from tests.domains.nutrition.test_tools import call_tool, text
from tests.support.bun_eval import bun_eval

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
