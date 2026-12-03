"""kitchen/tools.py: who may call the kitchen tools, and the guarded ones' capture
and undo (``run_destructive``).

The refusals (the household's switch Off, a role without the right) are recorded
in the parity goldens for every guarded tool; here each guarded kitchen tool's
capture is undone by the api and by the TypeScript server alike, back to the rows
it changed, with the ledger still matching stock.
"""

import re
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, LiteralString, cast

import psycopg
import pytest

from foodable_api.core import db
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.db import Pools
from foodable_api.core.guard import undo_agent_action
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
from tests.domains.kitchen.conftest import (
    DAIRY,
    EGGS,
    FRIDGE,
    MILK,
    OTHER_FRIDGE,
    PANTRY,
    SECOND_STORE,
    STORE,
    Twins,
    call_tool,
    kitchen_rows,
    ledger_holds,
    text,
)
from tests.support.ts_server import run_ts, user_actor

BOT = HouseholdActor(HOUSEHOLD_ID)
OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
ADMIN = UserActor(ADMIN_ID, HOUSEHOLD_ID)
MEMBER = UserActor(MEMBER_ID, HOUSEHOLD_ID)
LONER = UserActor(LONER_ID, None)
OTHER = UserActor(OTHER_OWNER_ID, OTHER_HOUSEHOLD_ID)

EVERYONE = pytest.mark.parametrize(
    "actor",
    [BOT, OWNER, ADMIN, MEMBER],
    ids=["household-token", "owner", "admin", "member"],
)


async def ok(
    actor: UserActor | HouseholdActor, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    result = await call_tool(actor, name, args)
    assert result.get("isError") is not True, f"{name} {args}: {text(result)}"
    return result


async def stocked() -> dict[str, str]:
    """Eggs in the fridge, milk in the pantry, and two lines (one ticked)."""
    eggs = await ok(
        OWNER,
        "add_fridge_item",
        {"kind": "food", "location_id": FRIDGE, "food_id": EGGS, "amount": 6},
    )
    milk = await ok(
        OWNER,
        "add_fridge_item",
        {
            "kind": "food",
            "location_id": PANTRY,
            "food_id": MILK,
            "amount": 1,
            "unit": "l",
        },
    )
    egg_line = await ok(OWNER, "add_grocery_line", {"kind": "food", "food_id": EGGS})
    milk_line = await ok(OWNER, "add_grocery_line", {"kind": "food", "food_id": MILK})
    await ok(OWNER, "check_grocery_line", {"id": milk_line["structuredContent"]["id"]})
    return {
        "eggs": eggs["structuredContent"]["id"],
        "milk": milk["structuredContent"]["id"],
        "egg_line": egg_line["structuredContent"]["id"],
        "milk_line": milk_line["structuredContent"]["id"],
    }


# ---- who may call them


@EVERYONE
async def test_every_member_and_the_household_token_use_the_kitchen(
    kitchen: RealDb, actor: UserActor | HouseholdActor
) -> None:
    added = await ok(
        actor,
        "add_fridge_item",
        {"kind": "food", "location_id": FRIDGE, "food_id": EGGS, "amount": 2},
    )
    fridge = await ok(actor, "get_fridge", {})
    assert [
        (i["display_name"], i["amount"])
        for loc in fridge["structuredContent"]["locations"]
        for i in loc["items"]
    ] == [("Eggs", 2)]
    # The household token names who ate; a person eats as themself.
    eater = {"member_id": OWNER_ID} if isinstance(actor, HouseholdActor) else {}
    await ok(
        actor,
        "eat_fridge_item",
        {"id": added["structuredContent"]["id"], "amount": 1, **eater},
    )
    await ok(actor, "add_grocery_line", {"kind": "food", "food_id": MILK})
    lines = await ok(actor, "list_grocery_lines", {})
    assert [s["name"] for s in lines["structuredContent"]["stores"]] == [
        "Corner shop",
        "Market",
    ]
    stores = await ok(actor, "list_stores", {})
    assert len(stores["structuredContent"]["stores"]) == 2
    assert await ledger_holds() == []


@pytest.mark.parametrize(
    ("actor", "allowed"),
    [(BOT, True), (OWNER, True), (ADMIN, True), (MEMBER, False)],
    ids=["household-token", "owner", "admin", "member"],
)
async def test_only_a_manager_or_the_household_token_changes_the_stores(
    kitchen: RealDb, actor: UserActor | HouseholdActor, allowed: bool
) -> None:
    kitchen.execute("update public.household_members set agents_can_delete = true")
    for name, args in (
        ("update_store", {"id": STORE, "name": "Corner"}),
        ("reorder_stores", {"ordered_ids": [SECOND_STORE, STORE]}),
        ("set_store_sections", {"store_id": STORE, "add": ["Snacks"]}),
        ("delete_store", {"id": SECOND_STORE}),
        ("create_store", {"name": "Bakery Row"}),
    ):
        result = await call_tool(actor, name, args)
        if allowed:
            assert result.get("isError") is not True, (name, text(result))
        else:
            assert text(result) == (
                "Error: only the household owner or an admin may call this"
            ), name
    names = kitchen.rows(
        "select name from public.grocery_stores where household_id = %s order by sort_order",
        (HOUSEHOLD_ID,),
    )
    assert names == (
        [("Corner",), ("Bakery Row",)] if allowed else [("Corner shop",), ("Market",)]
    )


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_fridge", {}),
        (
            "add_fridge_item",
            {"kind": "food", "location_id": FRIDGE, "food_id": EGGS, "amount": 1},
        ),
        ("list_expiring", {}),
        ("list_grocery_lines", {}),
        ("add_grocery_line", {"kind": "food", "food_id": EGGS}),
        ("put_away_grocery_lines", {"line_ids": [DAIRY]}),
        ("list_stores", {}),
        ("create_store", {"name": "Bakery Row"}),
        ("delete_fridge_items", {"ids": [FRIDGE]}),
        ("clear_grocery_list", {}),
    ],
)
async def test_a_person_with_no_household_is_refused(
    kitchen: RealDb, tool: str, args: dict[str, Any]
) -> None:
    result = await call_tool(LONER, tool, args)
    assert result["isError"] is True
    assert text(result) == "Error: not a household member"
    assert kitchen.scalar("select count(*) from public.fridge_items") == 0
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0


async def test_another_household_reaches_none_of_this_one_s_kitchen(
    kitchen: RealDb,
) -> None:
    kitchen.execute("update public.household_members set agents_can_delete = true")
    ids = await stocked()
    before = kitchen_rows(kitchen.owner_url)
    for name, args in (
        ("eat_fridge_item", {"id": ids["eggs"]}),
        ("update_fridge_item", {"id": ids["eggs"], "amount": 1}),
        ("discard_fridge_item", {"id": ids["eggs"]}),
        ("delete_fridge_item", {"id": ids["eggs"]}),
        ("delete_fridge_items", {"ids": [ids["eggs"], ids["milk"]]}),
        ("move_fridge_items", {"ids": [ids["eggs"]], "location_id": OTHER_FRIDGE}),
        ("delete_fridge_location", {"id": FRIDGE}),
        ("check_grocery_line", {"id": ids["egg_line"]}),
        ("delete_grocery_line", {"id": ids["egg_line"]}),
        ("update_grocery_line", {"id": ids["egg_line"], "amount": 3}),
        (
            "put_away_grocery_lines",
            {"line_ids": [ids["egg_line"]], "location_id": OTHER_FRIDGE},
        ),
        ("update_store", {"id": STORE, "name": "Mine"}),
        ("delete_store", {"id": STORE}),
    ):
        await call_tool(OTHER, name, args)
    # Their own kitchen still works, and holds none of this one's rows.
    theirs = await ok(OTHER, "get_fridge", {})
    assert [loc["id"] for loc in theirs["structuredContent"]["locations"]] == [
        OTHER_FRIDGE
    ]
    assert theirs["structuredContent"]["locations"][0]["items"] == []
    assert kitchen_rows(kitchen.owner_url) == before
    assert kitchen.rows(
        "select household_id::text, count(*) from public.grocery_lines group by 1"
    ) == [(HOUSEHOLD_ID, 2)]
    assert kitchen.rows(
        "select name from public.grocery_stores where household_id = %s order by sort_order",
        (HOUSEHOLD_ID,),
    ) == [("Corner shop",), ("Market",)]
    assert kitchen.scalar("select count(*) from public.agent_actions") == 0


# ---- the guarded tools: capture and undo


def _state(url: str) -> dict[str, list[tuple[Any, ...]]]:
    """What a guarded kitchen write changes and its undo must put back: every
    kitchen row but the ledger's (an undo adds the opposite movements)."""
    queries: dict[str, LiteralString] = {
        "locations": "select to_jsonb(t) - 'updated_at' from public.fridge_locations t order by id",
        "items": "select to_jsonb(t) - 'updated_at' from public.fridge_items t order by id",
        "lines": "select to_jsonb(t) - 'updated_at' from public.grocery_lines t order by id",
        "stores": "select to_jsonb(t) - 'updated_at' from public.grocery_stores t order by id",
        "sections": "select to_jsonb(t) - 'updated_at' from public.grocery_sections t order by id",
        "prefs": "select household_preferences from public.households order by id",
    }
    with psycopg.connect(url, autocommit=True) as conn:
        return {k: conn.execute(q).fetchall() for k, q in queries.items()}


GUARDED: list[tuple[str, Callable[[dict[str, str]], dict[str, Any]]]] = [
    ("delete_fridge_location", lambda ids: {"id": PANTRY}),
    ("delete_fridge_item", lambda ids: {"id": ids["eggs"]}),
    ("discard_fridge_item", lambda ids: {"id": ids["eggs"], "amount": 2}),
    ("discard_fridge_item", lambda ids: {"id": ids["milk"]}),
    ("move_fridge_items", lambda ids: {"ids": [ids["eggs"]], "location_id": PANTRY}),
    ("delete_fridge_items", lambda ids: {"ids": [ids["eggs"], ids["milk"]]}),
    ("delete_grocery_line", lambda ids: {"id": ids["egg_line"]}),
    ("clear_checked_grocery_lines", lambda ids: {}),
    ("clear_grocery_list", lambda ids: {}),
    (
        "move_grocery_lines",
        lambda ids: {"line_ids": [ids["egg_line"]], "store_id": SECOND_STORE},
    ),
    (
        "update_grocery_line",
        lambda ids: {"id": ids["egg_line"], "amount": 3, "note": "big"},
    ),
    ("delete_grocery_lines", lambda ids: {"ids": [ids["egg_line"], ids["milk_line"]]}),
    ("update_store", lambda ids: {"id": STORE, "name": "Corner", "is_default": True}),
    (
        "delete_store",
        lambda ids: {"id": STORE, "lines": "move", "move_to": SECOND_STORE},
    ),
    ("reorder_stores", lambda ids: {"ordered_ids": [SECOND_STORE, STORE]}),
    (
        "set_store_sections",
        lambda ids: {
            "store_id": STORE,
            "rename": [{"section": "Dairy", "name": "Milk & eggs"}],
            "hide": ["Produce"],
            "add": ["Snacks"],
        },
    ),
]

_TS_UNDO = """
const { liveAgentActionDeps } = await import(src + "/db/agent-actions.ts");
const { undoAgentAction } = await import(src + "/domain/agent-actions.ts");
return await undoAgentAction(liveAgentActionDeps(), {
    householdId: input.householdId, userId: input.userId, actionId: input.actionId, now: new Date(),
});
"""


@asynccontextmanager
async def _pools_on(owner_url: str, app_url: str) -> AsyncGenerator[None]:
    db.uninstall()
    pools = await Pools.open(owner_url, app_url)
    db.install(pools)
    try:
        yield
    finally:
        db.uninstall()
        await pools.close()


async def _write_and_undo(
    tool: str,
    args_of: Callable[[dict[str, str]], dict[str, Any]],
    urls: tuple[str, str],
    undo_by: str,
    tmp_path: Path,
) -> tuple[dict[str, list[tuple[Any, ...]]], dict[str, list[tuple[Any, ...]]]]:
    owner_url, app_url = urls
    with psycopg.connect(owner_url, autocommit=True) as conn:
        conn.execute("update public.household_members set agents_can_delete = true")
    ids = await stocked()
    before = _state(owner_url)
    result = await call_tool(OWNER, tool, args_of(ids))
    assert result.get("isError") is not True, text(result)
    assert "Undo" in text(result) or "undo" in text(result), text(result)
    changed = _state(owner_url)
    assert changed != before, tool
    with psycopg.connect(owner_url, autocommit=True) as conn:
        row = conn.execute(
            "select id::text from public.agent_actions where tool = %s", (tool,)
        ).fetchone()
    assert row is not None
    if undo_by == "api":
        undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, row[0])
        status = undone.status
    else:
        answer = run_ts(
            owner_url,
            app_url,
            tmp_path,
            _TS_UNDO,
            actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
            householdId=HOUSEHOLD_ID,
            userId=OWNER_ID,
            actionId=row[0],
        )
        status = answer["status"]
    assert status == "undone", (tool, undo_by)
    assert await ledger_holds() == [], (tool, undo_by)
    return before, _state(owner_url)


@pytest.mark.parametrize(
    ("tool", "args_of"), GUARDED, ids=[f"{t}-{i}" for i, (t, _) in enumerate(GUARDED)]
)
async def test_a_guarded_write_is_undone_alike_by_either_server(
    twins: Twins,
    tool: str,
    args_of: Callable[[dict[str, str]], dict[str, Any]],
    tmp_path: Path,
) -> None:
    before, after_api = await _write_and_undo(
        tool, args_of, (twins.mixed.owner_url, twins.mixed.app_url), "api", tmp_path
    )
    assert after_api == before
    api_ledger = kitchen_rows(twins.mixed.owner_url)["movements"]
    async with _pools_on(twins.ts_owner_url, twins.ts_app_url):
        _, after_ts = await _write_and_undo(
            tool, args_of, (twins.ts_owner_url, twins.ts_app_url), "ts", tmp_path
        )
        ts_ledger = kitchen_rows(twins.ts_owner_url)["movements"]
    db.install(twins.mixed.pools)
    # Same rows back (ids aside: each database minted its own), same ledger.
    assert _without_ids(after_ts) == _without_ids(after_api)
    assert ts_ledger == api_ledger


def _without_ids(
    state: dict[str, list[tuple[Any, ...]]],
) -> dict[str, list[Any]]:
    def strip(value: Any) -> Any:
        if isinstance(value, dict):
            row = cast("dict[str, Any]", value)
            return {
                k: strip(v)
                for k, v in row.items()
                if not k.endswith("id") and k not in ("created_at", "checked_at")
            }
        return value

    return {
        k: sorted((strip(r[0]) for r in rows), key=repr) for k, rows in state.items()
    }


# ---- put-away: a line the ledger refuses is reported, and the rest go in

_TS_TOOL = """
const { registerTools } = await import(src + "/mcp/server.ts");
const handlers = {};
const fake = {
    registerTool(name, spec, h) { handlers[name] = { spec, h }; },
    registerResource() {},
};
registerTools(fake, { kind: "user", userId: input.userId }, false, null, "modern");
const { spec, h } = handlers[input.tool];
const r = await h(spec.inputSchema.parse(input.args), {});
return { isError: !!r.isError, text: r.content[0].text, sc: r.structuredContent ?? null };
"""

_MILK_LINE = "00000000-0000-4000-8000-0d00000000a1"
_EGG_LINE = "00000000-0000-4000-8000-0d00000000a2"


def _seed_checked_lines(url: str) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "insert into public.grocery_lines (id, household_id, store_id, section_id, "
            "kind, display_name, amount, unit, food_id, checked, source) values "
            "(%(milk_line)s, %(h)s, %(s)s, %(d)s, 'food', 'Milk', 1, 'l', %(m)s, "
            "true, 'manual'), "
            "(%(egg_line)s, %(h)s, %(s)s, %(d)s, 'food', 'Eggs', 6, 'each', %(e)s, "
            "true, 'manual')",
            {
                "milk_line": _MILK_LINE,
                "egg_line": _EGG_LINE,
                "h": HOUSEHOLD_ID,
                "s": STORE,
                "d": DAIRY,
                "m": MILK,
                "e": EGGS,
            },
        )


def _lines_left(url: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(url, autocommit=True) as conn:
        return conn.execute(
            "select id::text from public.grocery_lines order by id"
        ).fetchall()


_ITEM_TAG = re.compile(r" \[id: [0-9a-f-]{36}\]")


def _no_item_ids(answer: dict[str, Any]) -> dict[str, Any]:
    """The answer without the fridge item ids each database minted."""
    sc: dict[str, Any] = answer["sc"]
    return {
        "isError": answer["isError"],
        "text": _ITEM_TAG.sub("", str(answer["text"])),
        "put_away": [{**r, "fridge_item_id": None} for r in sc["put_away"]],
        "failed": sc["failed"],
    }


async def test_a_line_the_ledger_refuses_is_reported_and_the_rest_go_in(
    twins: Twins, tmp_path: Path
) -> None:
    """The Milk line's unit is blank, which ``applyMovement`` refuses with a
    ``StockInputError``: TypeScript lists it in ``failed`` and puts the Eggs away."""
    args = {
        "line_ids": [_MILK_LINE, _EGG_LINE],
        "location_id": FRIDGE,
        "amounts": [{"line_id": _MILK_LINE, "amount": 1, "unit": "  "}],
    }
    for url in (twins.mixed.owner_url, twins.ts_owner_url):
        _seed_checked_lines(url)
    by_ts = run_ts(
        twins.ts_owner_url,
        twins.ts_app_url,
        tmp_path,
        _TS_TOOL,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        userId=OWNER_ID,
        tool="put_away_grocery_lines",
        args=args,
    )
    result = await call_tool(OWNER, "put_away_grocery_lines", args)
    sc: dict[str, Any] = result["structuredContent"]
    by_api: dict[str, Any] = {
        "isError": result.get("isError") is True,
        "text": text(result),
        "sc": sc,
    }
    assert by_api["isError"] is False, by_api["text"]
    assert sc["failed"] == [{"line_id": _MILK_LINE, "message": "Enter a unit."}]
    assert _no_item_ids(by_api) == _no_item_ids(by_ts)
    assert kitchen_rows(twins.mixed.owner_url) == kitchen_rows(twins.ts_owner_url)
    assert _lines_left(twins.mixed.owner_url) == [(_MILK_LINE,)]
    assert _lines_left(twins.ts_owner_url) == [(_MILK_LINE,)]
    assert await ledger_holds() == []
