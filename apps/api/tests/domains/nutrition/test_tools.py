"""The nutrition and goals tools as each bearer calls them: who may log, read and
delete whose meals, and delete_meal behind the guard."""

import json
import random
from pathlib import Path
from typing import Any, cast

import pytest
from fastmcp import FastMCP

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.clock import PARITY_NOW_ENV
from foodable_api.core.guard import undo_agent_action
from foodable_api.core.mcp import RecordedTool, SentAsRecorded
from foodable_api.domains.goals import tools as goals_tools
from foodable_api.domains.nutrition import tools
from foodable_api.registry import DOMAINS
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
)
from tests.domains.foods.conftest import EGG_CODE, EGG_OFF
from tests.domains.household.conftest import _as  # pyright: ignore[reportPrivateUsage]
from tests.domains.nutrition.conftest import EGGS, MYSTERY, ts

BOT = HouseholdActor(HOUSEHOLD_ID)
OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
ADMIN = UserActor(ADMIN_ID, HOUSEHOLD_ID)
MEMBER = UserActor(MEMBER_ID, HOUSEHOLD_ID)
LONER = UserActor(LONER_ID, None)
OTHER = UserActor(OTHER_OWNER_ID, OTHER_HOUSEHOLD_ID)
AT = "2026-11-30T12:00:00Z"


async def call_tool(
    actor: UserActor | HouseholdActor, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    mcp = FastMCP("nutrition")
    tools.register(mcp)
    goals_tools.register(mcp)
    found = await mcp.get_tool(name)
    assert isinstance(found, RecordedTool)
    with _as(actor):
        answered = await found.run(arguments)
    return (
        cast("SentAsRecorded", answered)
        .to_mcp_result()
        .model_dump(mode="json", by_alias=True, exclude_none=True)
    )


def text(result: dict[str, Any]) -> str:
    return str(result["content"][0]["text"])


def _meals(real: RealDb, user_id: str) -> list[str]:
    return [
        str(r[0])
        for r in real.rows(
            "select description from public.meals where user_id = %s order by "
            "logged_at",
            (user_id,),
        )
    ]


async def _log(actor: UserActor | HouseholdActor, **args: Any) -> dict[str, Any]:
    return await call_tool(
        actor,
        "log_meal",
        {"meal_type": "lunch", "description": "Soup", "calories": 300,
         "logged_at": AT, **args},
    )  # fmt: skip


# ---- who may log, read and delete whose meals: as TypeScript allows it

_TS_CALLS = """
const { handleMcp } = await import(src + "/mcp/server.ts");
const out = [];
for (const call of input.calls) {
    const body = JSON.stringify({
        jsonrpc: "2.0", id: 1, method: "tools/call",
        params: { name: call.tool, arguments: call.args },
    });
    const headers = {
        accept: "application/json, text/event-stream",
        "content-type": "application/json",
        "mcp-protocol-version": "2025-11-25",
    };
    const values = { authContext: call.auth };
    const c = {
        req: { method: "POST", raw: new Request("http://x/mcp", { method: "POST", headers, body }) },
        get: (k) => values[k],
        set: (k, v) => { values[k] = v; },
    };
    const res = await handleMcp(c);
    const text = await res.text();
    const line = text.split("\\n").find((l) => l.startsWith("data: "));
    const parsed = JSON.parse(line ? line.slice(6) : text);
    const result = parsed.result ?? {};
    out.push({ isError: result.isError === true,
               text: result.isError ? result.content?.[0]?.text : null });
}
return out;
"""

BEARERS: dict[str, tuple[UserActor | HouseholdActor, dict[str, Any]]] = {
    "household token": (BOT, {"kind": "household", "householdId": HOUSEHOLD_ID}),
    "owner": (OWNER, {"kind": "user", "userId": OWNER_ID}),
    "admin": (ADMIN, {"kind": "user", "userId": ADMIN_ID}),
    "member": (MEMBER, {"kind": "user", "userId": MEMBER_ID}),
    "no household": (LONER, {"kind": "user", "userId": LONER_ID}),
    "other household": (OTHER, {"kind": "user", "userId": OTHER_OWNER_ID}),
}

MEAL = "00000000-0000-4000-8000-0a0000000001"

# Reads and refusals: the same database answers both servers alike, since none
# of these writes (a write that is allowed is checked by the guard tests below).
CALLS: list[tuple[str, dict[str, Any]]] = [
    ("get_meals", {"date": "2026-11-30"}),
    ("get_meals", {"date": "2026-11-30", "user_id": OWNER_ID}),
    ("get_meals", {"date": "2026-11-30", "user_id": MEMBER_ID}),
    ("search_meals", {"queries": ["soup"], "user_id": OWNER_ID}),
    ("get_nutrition_summary",
     {"start_date": "2026-11-30", "end_date": "2026-11-30", "user_id": MEMBER_ID}),
    ("get_trends", {"user_id": OWNER_ID}),
    ("get_meal_patterns", {"user_id": MEMBER_ID}),
    ("get_weight_trends", {"user_id": OWNER_ID}),
    ("get_goal_progress", {"user_id": MEMBER_ID}),
    ("log_meal", {"meal_type": "lunch", "description": "Soup", "user_id": OWNER_ID,
                  "calories": 1e9}),
    ("update_meal", {"id": MEAL, "description": "Stew", "user_id": OWNER_ID}),
    ("delete_meal", {"id": MEAL, "user_id": OWNER_ID}),
    ("set_nutrition_goals", {"daily_calories": -1, "user_id": OWNER_ID}),
]  # fmt: skip


@pytest.mark.parametrize("bearer", list(BEARERS))
async def test_each_bearer_is_allowed_and_refused_as_typescript_does(
    seeded: RealDb, tmp_path: Path, bearer: str
) -> None:
    seeded.execute(
        "insert into public.meals (id, user_id, description, logged_at, calories) "
        "values (%s, %s, 'Soup', %s, 300)",
        (MEAL, OWNER_ID, AT),
    )
    actor, auth = BEARERS[bearer]
    want = ts(
        seeded,
        tmp_path,
        _TS_CALLS,
        calls=[{"tool": t, "args": a, "auth": auth} for t, a in CALLS],
    )
    got: list[dict[str, Any]] = []
    for tool, args in CALLS:
        result = await call_tool(actor, tool, args)
        failed = result.get("isError") is True
        got.append({"isError": failed, "text": text(result) if failed else None})
    assert [(t, g) for (t, _), g in zip(CALLS, got, strict=True)] == [
        (t, w) for (t, _), w in zip(CALLS, want, strict=True)
    ]
    # Nothing was logged or deleted: the oversized log and the delete are refused.
    assert seeded.scalar("select count(*) from public.meals") == 1


async def test_a_member_logs_and_reads_their_own_meals(seeded: RealDb) -> None:
    logged = await _log(MEMBER)
    assert text(logged).startswith("Meal logged:"), text(logged)
    read = await call_tool(MEMBER, "get_meals", {"date": "2026-11-30"})
    assert "Soup" in text(read)
    assert _meals(seeded, MEMBER_ID) == ["Soup"]


async def test_another_household_reaches_none_of_this_one_s_meals(
    seeded: RealDb,
) -> None:
    await _log(OWNER)
    meal_id = seeded.scalar("select id::text from public.meals")
    read = await call_tool(
        OTHER, "get_meals", {"date": "2026-11-30", "user_id": OWNER_ID}
    )
    assert read["isError"] is True
    gone = await call_tool(OTHER, "delete_meal", {"id": meal_id, "user_id": OWNER_ID})
    assert gone["isError"] is True
    edited = await call_tool(
        OTHER, "update_meal", {"id": meal_id, "description": "Mine now"}
    )
    assert edited["isError"] is True
    own = await call_tool(OTHER, "get_meals", {"date": "2026-11-30"})
    assert "Soup" not in text(own)
    assert _meals(seeded, OWNER_ID) == ["Soup"]


# ---- delete_meal behind the guard


async def test_delete_meal_is_refused_with_the_person_s_switch_off(
    seeded: RealDb,
) -> None:
    await _log(MEMBER)
    meal_id = seeded.scalar("select id::text from public.meals")
    seeded.execute(
        "update public.household_members set agents_can_delete = false "
        "where user_id = %s",
        (MEMBER_ID,),
    )
    result = await call_tool(MEMBER, "delete_meal", {"id": meal_id})
    assert "Your agents can delete is Off" in text(result)
    assert _meals(seeded, MEMBER_ID) == ["Soup"]
    assert seeded.scalar("select count(*) from public.agent_actions") == 0


async def test_delete_meal_is_refused_with_the_household_switch_off(
    seeded: RealDb,
) -> None:
    await _log(OWNER)
    meal_id = seeded.scalar("select id::text from public.meals")
    seeded.execute(
        "update public.households set household_preferences = "
        "household_preferences || '{\"agents.destructive_allowed\": false}'::jsonb"
    )
    result = await call_tool(OWNER, "delete_meal", {"id": meal_id})
    assert "Off" in text(result)
    assert _meals(seeded, OWNER_ID) == ["Soup"]


async def test_a_deleted_meal_and_its_items_come_back_on_undo(seeded: RealDb) -> None:
    seeded.execute("update public.household_members set agents_can_delete = true")
    logged = await _log(
        OWNER,
        description="Eggs",
        items=[{"food_id": EGGS, "amount": 2, "unit": "each"}],
    )
    assert logged.get("isError") is not True, text(logged)
    before = seeded.rows(
        "select to_jsonb(m) from public.meals m union all "
        "select to_jsonb(i) from public.meal_items i order by 1"
    )
    meal_id = seeded.scalar("select id::text from public.meals")
    result = await call_tool(OWNER, "delete_meal", {"id": meal_id})
    assert result.get("isError") is not True, text(result)
    assert "undo" in text(result).lower()
    assert seeded.scalar("select count(*) from public.meal_items") == 0
    action = seeded.scalar(
        "select id::text from public.agent_actions where tool = 'delete_meal'"
    )
    undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action))
    assert undone.status == "undone"
    after = seeded.rows(
        "select to_jsonb(m) from public.meals m union all "
        "select to_jsonb(i) from public.meal_items i order by 1"
    )
    assert after == before


async def test_a_deleted_meal_item_comes_back_with_its_typed_totals_mark(
    seeded: RealDb,
) -> None:
    seeded.execute("update public.household_members set agents_can_delete = true")
    logged = await _log(
        OWNER,
        description="Eggs",
        items=[{"food_id": EGGS, "amount": 2, "unit": "each"}],
    )
    assert logged.get("isError") is not True, text(logged)
    seeded.execute("update public.meal_items set typed_totals = true")
    before = seeded.rows("select to_jsonb(i) from public.meal_items i")
    assert before[0][0]["typed_totals"] is True
    meal_id = seeded.scalar("select id::text from public.meals")
    result = await call_tool(OWNER, "delete_meal", {"id": meal_id})
    assert result.get("isError") is not True, text(result)
    action = seeded.scalar(
        "select id::text from public.agent_actions where tool = 'delete_meal'"
    )
    undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action))
    assert undone.status == "undone"
    assert seeded.rows("select to_jsonb(i) from public.meal_items i") == before


async def test_a_meal_item_of_a_food_held_by_a_fallback_snapshots_the_fallback_s_numbers(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "update public.foods set fallback_off_code = %s, fallback_off = %s::jsonb "
        "where id = %s",
        (EGG_CODE, json.dumps(EGG_OFF), MYSTERY),
    )
    logged = await call_tool(
        OWNER,
        "log_meal",
        {
            "meal_type": "lunch",
            "description": "Stew",
            "logged_at": AT,
            "items": [{"food_id": MYSTERY, "amount": 200, "unit": "g"}],
        },
    )
    assert logged.get("isError") is not True, text(logged)
    assert seeded.rows(
        "select i.calories::float8, i.protein_g::float8, m.calories::float8 "
        "from public.meal_items i "
        "join public.meals m on m.id = i.meal_id"
    ) == [(286.0, 25.2, 286.0)]


async def test_a_meal_item_of_a_usual_with_no_nutrients_beside_a_fallback_weighs_by_the_fallback(
    seeded: RealDb,
) -> None:
    usual, fallback = (
        "00000000-0000-4000-8000-0f0000000031",
        "00000000-0000-4000-8000-0f0000000032",
    )
    seeded.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, grams_per_each, calories, protein_g, carbs_g, fat_g, "
        "nutrition_source) values "
        "(%s, %s, 'food', 'Mystery Co', 'mystery co', %s, 20, null, null, null, null, "
        "null), "
        "(%s, %s, 'food', 'Mystery Block', 'mystery block', %s, 50, 410, 25, 1.3, 33, "
        "'manual')",
        (usual, HOUSEHOLD_ID, MYSTERY, fallback, HOUSEHOLD_ID, MYSTERY),
    )
    seeded.execute(
        "update public.foods set usual_product_id = %s, fallback_product_id = %s "
        "where id = %s",
        (usual, fallback, MYSTERY),
    )
    logged = await call_tool(
        OWNER,
        "log_meal",
        {
            "meal_type": "lunch",
            "description": "Stew",
            "logged_at": AT,
            "items": [{"food_id": MYSTERY, "amount": 1, "unit": "each"}],
        },
    )
    assert logged.get("isError") is not True, text(logged)
    # The fallback's 410 kcal a hundred grams, and its 50 g an item (not the usual's 20).
    assert seeded.rows("select calories::float8 from public.meal_items") == [(205.0,)]


# ---- every date argument read as TypeScript reads it

_TS_ANSWERS = """
const { handleMcp } = await import(src + "/mcp/server.ts");
const out = [];
for (const call of input.calls) {
    const body = JSON.stringify({
        jsonrpc: "2.0", id: 1, method: "tools/call",
        params: { name: call.tool, arguments: call.args },
    });
    const headers = {
        accept: "application/json, text/event-stream",
        "content-type": "application/json",
        "mcp-protocol-version": "2025-11-25",
    };
    const values = { authContext: input.auth };
    const c = {
        req: { method: "POST", raw: new Request("http://x/mcp", { method: "POST", headers, body }) },
        get: (k) => values[k],
        set: (k, v) => { values[k] = v; },
    };
    const text = await (await handleMcp(c)).text();
    const line = text.split("\\n").find((l) => l.startsWith("data: "));
    const parsed = JSON.parse(line ? line.slice(6) : text);
    const result = parsed.result ?? {};
    out.push({ isError: result.isError === true,
               text: result.content?.[0]?.text ?? null });
}
return out;
"""


def _date_corpus() -> list[str]:
    """Days as a caller might type them: padded and not, out of range, rolled
    over, signed, past year 9999, with a time, and not dates at all."""
    rng = random.Random(151)  # noqa: S311 - a reproducible corpus, not a secret
    fixed = ["2026-11-30", "2026-1-5", "2026-11-3", "2026-2-29", "2024-02-29",
             "2026-02-30", "2026-13-01", "2026-00-10", "2026-11-00", "0026-11-30",
             "02026-11-30", "10000-01-01", "275760-09-13", "-271821-04-20",
             "1e3-01-01", " 2026-11-30", "2026-11-30T00:00", "2026/11/30",
             "2026-11", "2026-11-30-1", "garbage", ""]  # fmt: skip
    drawn: list[str] = []
    for _ in range(14):
        y = rng.choice(["2026", "2025", "26", "1999", "9999", "0"])
        m = rng.choice(["1", "01", "11", "12", "13", "007"])
        d = rng.choice(["1", "01", "9", "28", "31", "32"])
        drawn.append(f"{y}-{m}-{d}")
    return fixed + drawn


def _date_calls(day: str) -> list[tuple[str, dict[str, Any]]]:
    return [
        ("get_trends", {"end_date": day}),
        ("get_trends", {"end_date": day, "days": 7}),
        ("get_meal_patterns", {"end_date": day}),
        ("get_weight_trends", {"end_date": day}),
        ("get_nutrition_summary", {"start_date": day, "end_date": "2026-11-30"}),
        ("get_nutrition_summary", {"start_date": "2026-11-01", "end_date": day}),
        ("get_meals", {"date": day}),
        ("get_meals", {"from": day, "to": "2026-11-30"}),
        ("get_meals", {"from": "2026-11-01", "to": day}),
        ("get_goal_progress", {"date": day}),
    ]


def _seed_history(real: RealDb) -> None:
    real.execute(
        "insert into public.nutrition_goals (user_id, daily_calories, "
        "daily_protein_g, target_weight_g) values (%s, 2000, 120, 70000)",
        (OWNER_ID,),
    )
    for i, day in enumerate(("2026-11-02", "2026-11-15", "2026-11-29", "2026-11-30")):
        real.execute(
            "insert into public.meals (id, user_id, description, meal_type, "
            "logged_at, calories, protein_g, fiber_g) values "
            "(gen_random_uuid(), %s, %s, %s, %s, %s, 20.5, %s)",
            (OWNER_ID, f"Meal {i}", ["breakfast", "lunch", "dinner", "snack"][i],
             f"{day}T1{i}:00:00Z", 400 + i * 111, None if i % 2 else 3),
        )  # fmt: skip
        real.execute(
            "insert into public.weight_log (user_id, weight_g, logged_at) "
            "values (%s, %s, %s)",
            (OWNER_ID, 71000 - i * 300, f"{day}T07:00:00Z"),
        )
        real.execute(
            "insert into public.water_log (user_id, amount_ml, logged_at) "
            "values (%s, 500, %s)",
            (OWNER_ID, f"{day}T09:00:00Z"),
        )


def _raced(answer: dict[str, Any]) -> dict[str, Any]:
    """get_nutrition_summary reads meals and water with one ``Promise.all`` in TS:
    when a day Postgres cannot place fails both, which read names the error is a
    race there, so the name is not compared."""
    said = str(answer["text"]).replace("Failed to get water:", "Failed to get meals:")
    return {**answer, "text": said}


def _p7_date_calls(day: str) -> list[tuple[str, dict[str, Any]]]:
    """The day arguments, which read days through the same core."""
    return [
        ("get_water", {"date": day}),
        ("get_weight", {"date": day}),
        ("get_weight", {"from": day, "to": "2026-11-30"}),
    ]


async def _call_any_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    mcp = FastMCP("all")
    for domain in DOMAINS:
        if domain.register_tools:
            domain.register_tools(mcp)
    found = await mcp.get_tool(name)
    assert isinstance(found, RecordedTool)
    with _as(OWNER):
        answered = await found.run(arguments)
    return (
        cast("SentAsRecorded", answered)
        .to_mcp_result()
        .model_dump(mode="json", by_alias=True, exclude_none=True)
    )


@pytest.mark.parametrize(
    "zone", [None, "America/New_York", "Asia/Tokyo"], ids=["utc", "new-york", "tokyo"]
)
async def test_every_date_argument_is_read_as_typescript_reads_it(
    seeded: RealDb, tmp_path: Path, zone: str | None
) -> None:
    """Each read tool's day arguments over a generated corpus: the same answer,
    text and refusal alike, from both servers on the same history, with no
    profile zone (UTC) and in a zone behind UTC."""
    _seed_history(seeded)
    if zone is not None:
        seeded.execute(
            "insert into public.profiles (user_id, timezone) values (%s, %s) "
            "on conflict (user_id) do update set timezone = excluded.timezone",
            (OWNER_ID, zone),
        )
    calls = [
        c for day in _date_corpus() for c in (*_date_calls(day), *_p7_date_calls(day))
    ]
    want = ts(
        seeded, tmp_path, _TS_ANSWERS,
        auth={"kind": "user", "userId": OWNER_ID},
        calls=[{"tool": t, "args": a} for t, a in calls],
    )  # fmt: skip
    got: list[dict[str, Any]] = []
    for tool, args in calls:
        result = await _call_any_tool(tool, args)
        got.append({"isError": result.get("isError") is True, "text": text(result)})
    differ = [
        (tool, args, w, g)
        for (tool, args), w, g in zip(calls, want, got, strict=True)
        if _raced(w) != _raced(g)
    ]
    assert differ == [], f"{len(differ)} of {len(calls)} differ, first: {differ[:3]}"


async def test_every_goal_day_is_read_as_typescript_reads_it(
    seeded: RealDb, tmp_path: Path
) -> None:
    """set_nutrition_goals' day arguments over the same corpus: the same answer
    and the same overrides written, each server from the same start."""
    _seed_history(seeded)
    calls = [
        call
        for day in _date_corpus()
        for call in (
            ("set_nutrition_goals", {"date": day, "daily_calories": 2100}),
            ("set_nutrition_goals", {"from": day, "to": "2026-11-30",
                                     "daily_protein_g": 90}),
            ("set_nutrition_goals", {"date": day, "clear": True}),
        )
    ]  # fmt: skip
    overrides = (
        "select date::text, daily_calories, daily_protein_g "
        "from public.nutrition_goal_days order by date"
    )
    want = ts(
        seeded, tmp_path, _TS_ANSWERS,
        auth={"kind": "user", "userId": OWNER_ID},
        calls=[{"tool": t, "args": a} for t, a in calls],
    )  # fmt: skip
    want_rows = seeded.rows(overrides)
    assert want_rows, "the corpus writes some overrides"
    seeded.execute("delete from public.nutrition_goal_days")
    seeded.execute("delete from public.agent_actions")
    got: list[dict[str, Any]] = []
    for tool, args in calls:
        result = await call_tool(OWNER, tool, args)
        got.append({"isError": result.get("isError") is True, "text": text(result)})
    differ = [
        (tool, args, w, g)
        for (tool, args), w, g in zip(calls, want, got, strict=True)
        if w != g
    ]
    assert differ == [], f"{len(differ)} of {len(calls)} differ, first: {differ[:3]}"
    assert seeded.rows(overrides) == want_rows


async def test_an_item_amount_that_makes_a_total_infinite_answers_typescript_s_text(
    seeded: RealDb,
) -> None:
    """log_meal and update_meal with an item so large a total is infinite: TS sends
    Infinity to the integer column and answers Postgres's words. Nothing is
    written, the edited meal included."""
    items = [{"food_id": EGGS, "amount": 1e306, "unit": "kg"}]
    logged = await _log(OWNER, items=items)
    assert logged.get("isError") is True
    assert text(logged) == "Error: Failed to insert meal: integer out of range"
    assert _meals(seeded, OWNER_ID) == []
    await _log(OWNER)
    meal_id = seeded.scalar("select id::text from public.meals")
    edited = await call_tool(OWNER, "update_meal", {"id": meal_id, "items": items})
    assert edited.get("isError") is True
    assert text(edited) == "Error: Failed to update meal: integer out of range"
    assert seeded.scalar("select calories from public.meals") == 300
    assert seeded.scalar("select count(*) from public.meal_items") == 0


async def test_an_item_with_more_than_999_portions_is_refused_naming_portions(
    seeded: RealDb,
) -> None:
    """F10: log_meal and update_meal refuse a recipe item of 1000 portions as
    log_recipe_portion does, by name, and write nothing."""
    items = [{"recipe_id": "00000000-0000-4000-8000-000000000001", "portions": 1000}]
    logged = await _log(OWNER, items=items)
    assert logged.get("isError") is True
    assert "portions" in text(logged), text(logged)
    assert "<=999" in text(logged), text(logged)
    assert _meals(seeded, OWNER_ID) == []
    await _log(OWNER)
    meal_id = seeded.scalar("select id::text from public.meals")
    edited = await call_tool(OWNER, "update_meal", {"id": meal_id, "items": items})
    assert edited.get("isError") is True
    assert "portions" in text(edited), text(edited)
    assert "<=999" in text(edited), text(edited)
    assert seeded.scalar("select count(*) from public.meal_items") == 0


async def test_foods_a_meal_creates_by_name_stay_when_a_later_item_fails(
    seeded: RealDb,
) -> None:
    """TS creates a named item's food through its autocommit store, so the food
    stays when a later item fails; the meal itself is never written."""
    missing = "00000000-0000-4000-8000-0f00000000ff"

    def named(*names: str) -> list[str]:
        return [
            str(r[0])
            for r in seeded.rows(
                "select name from public.foods where name = any(%s) order by name",
                (list(names),),
            )
        ]

    one = await _log(
        OWNER,
        items=[{"name": "Quark", "amount": 1, "unit": "each"},
               {"food_id": missing, "amount": 1}],
    )  # fmt: skip
    assert (one.get("isError"), text(one)) == (True, "Error: Unknown food.")
    assert named("Quark") == ["Quark"]
    three = await _log(
        OWNER,
        items=[{"name": "Brand new A", "amount": 1, "unit": "each"},
               {"name": "Brand new C", "amount": 1, "unit": "each"},
               {"name": "Brand new F", "amount": 1, "unit": "each"},
               {"food_id": missing, "amount": 1}],
        on_similar="create",
    )  # fmt: skip
    assert (three.get("isError"), text(three)) == (True, "Error: Unknown food.")
    assert named("Brand new A", "Brand new C", "Brand new F") == [
        "Brand new A", "Brand new C", "Brand new F"
    ]  # fmt: skip
    assert _meals(seeded, OWNER_ID) == []


async def _both(
    seeded: RealDb, tmp_path: Path, calls: list[tuple[str, dict[str, Any]]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    want = ts(
        seeded, tmp_path, _TS_ANSWERS,
        auth={"kind": "user", "userId": OWNER_ID},
        calls=[{"tool": t, "args": a} for t, a in calls],
    )  # fmt: skip
    got: list[dict[str, Any]] = []
    for tool, args in calls:
        result = await _call_any_tool(tool, args)
        got.append({"isError": result.get("isError") is True, "text": text(result)})
    return want, got


async def test_trends_over_a_day_too_big_to_square_answer_as_typescript_does(
    seeded: RealDb, tmp_path: Path
) -> None:
    """JS's ``**`` gives Infinity past 1.3e154; Python's raises. A meal that big is
    writable, so get_trends answers as TS does, not with an overflow error."""
    seeded.execute(
        "insert into public.meals (user_id, description, logged_at, protein_g) "
        "values (%s, 'Shake', '2026-11-20T10:00:00Z', 1e200)",
        (OWNER_ID,),
    )
    want, got = await _both(
        seeded, tmp_path, [("get_trends", {"days": 7, "end_date": "2026-11-20"})]
    )
    assert want[0]["isError"] is False
    assert got == want


async def test_search_orders_meals_in_a_second_as_locale_compare_does(
    seeded: RealDb, tmp_path: Path
) -> None:
    """ICU orders '.' before '+': a whole second sorts after a fractional one in
    the same second, where a code-unit compare says the reverse."""
    for description, at in (
        ("Oatmeal whole", "2026-11-20T10:00:00Z"),
        ("Oatmeal frac", "2026-11-20T10:00:00.5Z"),
        ("Oatmeal frac", "2026-11-19T10:00:00.5Z"),
        ("Oatmeal whole", "2026-11-19T10:00:00Z"),
    ):
        seeded.execute(
            "insert into public.meals (user_id, description, logged_at, calories) "
            "values (%s, %s, %s, 300)",
            (OWNER_ID, description, at),
        )
    want, got = await _both(
        seeded,
        tmp_path,
        [
            ("search_meals", {"queries": ["oatmeal"]}),
            ("search_meals", {"queries": ["oatmeal"], "limit": 1}),
        ],
    )
    assert "Oatmeal whole" in str(want[0]["text"])
    assert got == want


async def test_mcp_keyless_later_subrange_with_same_through_writes_its_days(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dec 14-18 then Dec 16-18, no key: 5 + 3 meals, the second is no retry."""
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-12-12T15:00:00.000Z")
    base = {"meal_type": "breakfast", "description": "Oatmeal", "calories": 300}
    await call_tool(
        OWNER, "log_meal", {**base, "logged_at": "2026-12-14", "through": "2026-12-18"}
    )
    second = await call_tool(
        OWNER, "log_meal", {**base, "logged_at": "2026-12-16", "through": "2026-12-18"}
    )
    assert "idempotent retry" not in text(second)
    assert int(seeded.scalar("select count(*) from public.meals")) == 8
