"""A person leaving, on two copies of one seed: the TypeScript server's removal on one,
the api's on the other, then every public table compared row for row (council r1,
C111).

Remove-member is a web route, so no recorded golden checks it, and delete_account's
golden seeds no invites, tokens or foods of the person. Here the person has a row in
every table that references ``public.users`` (read off the catalog, so a new foreign
key fails the seed check until the seed covers it), and the removals are TS's own
code (``removeHouseholdMemberAccount``, the ``delete_account`` tool through
``handleMcp``) against the api's route and tool, the person's meals and meal items
among them (the nutrition hook deletes the meals in TS's slot; their items go by
cascade), and their recipe portions (no foreign key; the recipes hook deletes them in
TS's slot, after waiting for any align of a recipe the person has a version of).
"""

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, LiteralString, cast

import psycopg
import pytest
from psycopg import sql

from foodable_api.core import db, person_removal
from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session, session_id_for
from foodable_api.core.db import Pools
from foodable_api.registry import DOMAINS
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)
from tests.domains.household.conftest import call_tool
from tests.support.pg import APP_ROLE, TempPostgres
from tests.support.ts_server import run_ts, user_actor

APP_HOOKS = [
    person_removal.NamedRemoval(d.name, d.person_removal)
    for d in DOMAINS
    if d.person_removal
]

# Foreign keys to public.users the seed leaves empty, each with why.
ACCEPTED_GAPS: dict[tuple[str, str], str] = {}

# The person's tables with no foreign key to public.users, seeded too.
UNKEYED: list[tuple[str, str]] = [
    ("tool_analytics", "user_id"),
    ("member_avatars", "user_id"),
    ("recipe_portions", "user_id"),
]

PEOPLE = {OWNER_ID: 1, ADMIN_ID: 2, MEMBER_ID: 3}
PAST = "2026-11-01T12:00:00Z"
FUTURE = "2099-01-01T00:00:00Z"


def _id(table: int, n: int) -> str:
    return f"00000000-0000-4000-8{table:03d}-{n:012d}"


RECIPE = _id(901, 0)
INGREDIENT = _id(902, 0)
SHARED_FOOD = _id(903, 0)
LOCATION = _id(904, 0)


def _other(person: str) -> str:
    """Someone else in the household, who stays."""
    return ADMIN_ID if person == OWNER_ID else OWNER_ID


def _seed_shared(conn: psycopg.Connection) -> None:
    conn.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "nutrition_source, created_by) values (%s, %s, 'food', 'Rice', 'rice', "
        "'manual', null)",
        (SHARED_FOOD, HOUSEHOLD_ID),
    )
    conn.execute(
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions, verification) values (%s, %s, %s, 'Pilaf', 4, 'verified')",
        (RECIPE, HOUSEHOLD_ID, OWNER_ID),
    )
    conn.execute(
        "insert into public.recipe_ingredients (id, household_id, recipe_id, kind, "
        "display_name, amount, unit, food_id) values "
        "(%s, %s, %s, 'food', 'Rice', 200, 'g', %s)",
        (INGREDIENT, HOUSEHOLD_ID, RECIPE, SHARED_FOOD),
    )
    conn.execute(
        "insert into public.fridge_locations (id, household_id, name) "
        "values (%s, %s, 'Pantry')",
        (LOCATION, HOUSEHOLD_ID),
    )
    # The other household's owner keeps everything.
    conn.execute(
        "insert into public.water_log (id, user_id, amount_ml, logged_at) "
        "values (%s, %s, 300, %s)",
        (_id(905, 0), OTHER_OWNER_ID, PAST),
    )
    conn.execute(
        "insert into public.household_invites (id, household_id, code_hash, "
        "created_by, expires_at) values (%s, %s, 'hash-other', %s, %s)",
        (_id(906, 0), OTHER_HOUSEHOLD_ID, OTHER_OWNER_ID, FUTURE),
    )


def _seed_person(conn: psycopg.Connection, person: str) -> None:
    """A row of ``person``'s in every table that keys on them, the ones that cascade,
    the ones set null and the ones TS deletes by name."""
    n = PEOPLE[person]
    other = _other(person)
    p = {
        "p": person,
        "o": other,
        "h": HOUSEHOLD_ID,
        "n": n,
        "past": PAST,
        "future": FUTURE,
        "recipe": RECIPE,
        "ingredient": INGREDIENT,
        "food": SHARED_FOOD,
    }
    statements: list[tuple[LiteralString, dict[str, Any]]] = [
        ("insert into public.profiles (user_id) values (%(p)s)", {}),
        (
            "insert into public.water_log (id, user_id, amount_ml, logged_at) "
            "values (%(id)s, %(p)s, 250, %(past)s)",
            {"id": _id(1, n)},
        ),
        (
            "insert into public.weight_log (id, user_id, weight_g, logged_at) "
            "values (%(id)s, %(p)s, 70000, %(past)s)",
            {"id": _id(2, n)},
        ),
        (
            "insert into public.nutrition_goals (user_id, daily_calories) "
            "values (%(p)s, 2000)",
            {},
        ),
        (
            "insert into public.nutrition_goal_days (id, household_id, user_id, date, "
            "daily_calories) values (%(id)s, %(h)s, %(p)s, '2026-11-01', 1800)",
            {"id": _id(3, n)},
        ),
        (
            "insert into public.meals (id, user_id, description, logged_at, calories, "
            "idempotency_key) values (%(id)s, %(p)s, 'Eggs', %(past)s, 143, "
            "'k-' || %(n)s)",
            {"id": _id(5, n)},
        ),
        (
            "insert into public.meal_items (id, meal_id, user_id, household_id, "
            "food_id, label, amount, unit, calories, sort_order) values (%(id)s, "
            "%(meal)s, %(p)s, %(h)s, %(food)s, 'Eggs', 2, 'each', 143, 0)",
            {"id": _id(6, n), "meal": _id(5, n)},
        ),
        (
            "insert into public.tool_analytics (id, user_id, tool_name, success, "
            "duration_ms, invoked_at) values (%(id)s, %(p)s, 'get_water', true, 5, "
            "%(past)s)",
            {"id": _id(4, n)},
        ),
        (
            "insert into public.oauth_tokens (token, user_id, expires_at, client_id) "
            "values ('tok-' || %(n)s, %(p)s, %(future)s, 'app')",
            {},
        ),
        (
            "insert into public.refresh_tokens (token, user_id, expires_at, "
            "client_id) values ('ref-' || %(n)s, %(p)s, %(future)s, 'app')",
            {},
        ),
        (
            "insert into public.auth_codes (code, redirect_uri, expires_at, user_id, "
            "client_id) values ('code-' || %(n)s, 'https://app.test/cb', %(future)s, "
            "%(p)s, 'app')",
            {},
        ),
        (
            "insert into public.site_sessions (id, user_id, household_id, "
            "expires_at) values ('seed-session-' || %(n)s, %(p)s, %(h)s, %(future)s)",
            {},
        ),
        (
            "insert into public.export_archives (user_id, archive, expires_at) "
            "values (%(p)s, '\\x00'::bytea, %(future)s)",
            {},
        ),
        (
            "insert into public.flag_assignments (id, subject_kind, user_id, "
            "flag_name, value, reason, assigned_at, expires_at) values (%(id)s, "
            "'user', %(p)s, 'beta.x', 'true'::jsonb, 'test', %(past)s, %(future)s)",
            {"id": _id(5, n)},
        ),
        ("insert into public.flag_beta_members (user_id) values (%(p)s)", {}),
        (
            "insert into public.flag_beta_events (id, user_id, action, actor, at) "
            "overriding system value values (100 + %(n)s, %(p)s, 'joined', %(p)s, %(past)s), "
            "(200 + %(n)s, %(o)s, 'joined', %(p)s, %(past)s)",
            {},
        ),
        (
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "nutrition_source, created_by) values (%(id)s, %(h)s, 'food', "
            "'Food ' || %(n)s, 'food ' || %(n)s, 'manual', %(p)s)",
            {"id": _id(6, n)},
        ),
        (
            "insert into public.household_invites (id, household_id, code_hash, "
            "created_by, expires_at) values (%(id)s, %(h)s, 'hash-created-' || %(n)s, "
            "%(p)s, %(future)s)",
            {"id": _id(7, n)},
        ),
        (
            "insert into public.household_invites (id, household_id, code_hash, "
            "created_by, expires_at, used_at, used_by) values (%(id)s, %(h)s, "
            "'hash-used-' || %(n)s, %(o)s, %(future)s, %(past)s, %(p)s)",
            {"id": _id(8, n)},
        ),
        (
            "insert into public.member_allergens (id, household_id, user_id, "
            "allergen) values (%(id)s, %(h)s, %(p)s, 'peanuts')",
            {"id": _id(9, n)},
        ),
        (
            "insert into public.member_dislikes (id, household_id, user_id, "
            "display_name, food_id) values (%(id)s, %(h)s, %(p)s, 'Rice', %(food)s)",
            {"id": _id(10, n)},
        ),
        (
            "insert into public.member_score_settings (user_id, household_id, preset) "
            "values (%(p)s, %(h)s, 'balanced')",
            {},
        ),
        (
            "insert into public.notification_prefs (household_id, user_id, kind, "
            "enabled) values (%(h)s, %(p)s, 'expiring', true)",
            {},
        ),
        (
            "insert into public.notifications (id, household_id, recipient_user_id, "
            "kind, bucket, source, notice_key, actor_user_id) values (%(id)s, %(h)s, "
            "%(p)s, 'expiring', 'personal', 'event', 'mine-' || %(n)s, %(o)s)",
            {"id": _id(11, n)},
        ),
        (
            "insert into public.notifications (id, household_id, recipient_user_id, "
            "kind, bucket, source, notice_key, actor_user_id, snoozed_until, "
            "snoozed_by, dismissed_at, dismissed_by) values (%(id)s, %(h)s, %(o)s, "
            "'expiring', 'household', 'event', 'theirs-' || %(n)s, %(p)s, "
            "%(future)s, %(p)s, %(past)s, %(p)s)",
            {"id": _id(12, n)},
        ),
        (
            "insert into public.notice_dismissals (id, household_id, code, "
            "subject_kind, subject_id, dismissed_by) values (%(id)s, %(h)s, "
            "'expiring', 'food', %(subject)s, %(p)s)",
            {"id": _id(13, n), "subject": _id(6, n)},
        ),
        (
            "insert into public.person_rules (id, household_id, user_id, body) "
            "values (%(id)s, %(h)s, %(p)s, 'No pork')",
            {"id": _id(14, n)},
        ),
        (
            "insert into public.plan_rules (id, household_id, recipe_id, meal, "
            "starts_on, rule, created_by) values (%(id)s, %(h)s, %(recipe)s, "
            "'dinner', '2026-11-02', 'once', %(p)s)",
            {"id": _id(15, n)},
        ),
        (
            "insert into public.recipe_plans (id, household_id, recipe_id, date, "
            "slot, created_by) values (%(id)s, %(h)s, %(recipe)s, ('2026-11-0' || %(n)s)::date, "
            "'dinner', %(p)s)",
            {"id": _id(16, n)},
        ),
        (
            "insert into public.recipe_portions (recipe_id, household_id, user_id, "
            "portion_count) values (%(recipe)s, %(h)s, %(p)s, 1.5)",
            {},
        ),
        (
            "insert into public.recipe_favourites (household_id, user_id, recipe_id) "
            "values (%(h)s, %(p)s, %(recipe)s)",
            {},
        ),
        (
            "insert into public.recipe_variant_overrides (id, household_id, "
            "recipe_id, user_id, ingredient_id, action) values (%(id)s, %(h)s, "
            "%(recipe)s, %(p)s, %(ingredient)s, 'remove')",
            {"id": _id(17, n)},
        ),
        (
            "insert into public.share_links (id, household_id, kind, token_hash, "
            "created_by) values (%(id)s, %(h)s, 'grocery_list', 'share-' || %(n)s, "
            "%(p)s)",
            {"id": _id(18, n)},
        ),
        (
            "insert into public.stock_movements (id, household_id, food_id, delta, "
            "unit, reason, actor_user_id) values (%(id)s, %(h)s, %(food)s, 1, 'g', "
            "'adjust', %(p)s)",
            {"id": _id(19, n)},
        ),
        (
            "insert into public.agent_actions (id, household_id, member_id, "
            "connection, tool, summary, undo_expires_at, undone_at, undone_by) "
            "values (%(id)s, %(h)s, %(p)s, 'app', 'delete_water', 'Deleted water', "
            "%(future)s, %(past)s, %(p)s)",
            {"id": _id(20, n)},
        ),
        (
            "insert into public.member_avatars (household_id, user_id, content_type, "
            "bytes) values (%(h)s, %(p)s, 'image/png', '\\x89'::bytea)",
            {},
        ),
        (
            "insert into public.recipes (id, household_id, creator_id, name, "
            "yield_portions, verification) values (%(id)s, %(h)s, %(p)s, "
            "'Soup ' || %(n)s, 2, 'verified')",
            {"id": _id(21, n)},
        ),
    ]
    for statement, extra in statements:
        conn.execute(statement, {**p, **extra})


# Every person-keyed table the removal deletes from, by name or by cascade: a
# trigger logs each deleted row's table, in order, so the snapshots compare the
# order the two servers deleted in, not only what is left.
_LOGGED = (*person_removal.REMOVAL_ORDER, "meal_items", "nutrition_goal_days", "users")


def _log_deletes(conn: psycopg.Connection) -> None:
    conn.execute(
        "create table public.test_removal_log (seq bigserial primary key, "
        "tbl text not null)"
    )
    conn.execute(
        "create function public.test_log_delete() returns trigger "
        "language plpgsql security definer as $$ begin "
        "insert into public.test_removal_log (tbl) values (tg_table_name); "
        "return old; end $$"
    )
    for table in _LOGGED:
        conn.execute(
            sql.SQL(
                "create trigger test_log_delete after delete on public.{} "
                "for each row execute function public.test_log_delete()"
            ).format(sql.Identifier(table))
        )


def _seed(conn: psycopg.Connection, leaving: str) -> None:
    _seed_shared(conn)
    for person in PEOPLE:
        _seed_person(conn, person)
    _log_deletes(conn)
    # One token per household: issued by the person who leaves.
    conn.execute(
        "insert into public.household_mcp_tokens (household_id, token_hash, "
        "issued_by) values (%s, %s, %s)",
        (HOUSEHOLD_ID, bytes(range(32)), leaving),
    )


def _keys_to_users(conn: psycopg.Connection) -> list[tuple[str, str]]:
    found = conn.execute(
        "select c.conrelid::regclass::text, a.attname::text "
        "from pg_constraint c "
        "join pg_attribute a on a.attrelid = c.conrelid and a.attnum = any(c.conkey) "
        "where c.contype = 'f' and c.confrelid = 'public.users'::regclass "
        "order by 1, 2"
    ).fetchall()
    return [(str(t).removeprefix("public."), str(c)) for t, c in found]


def _uncovered(conn: psycopg.Connection, person: str) -> list[tuple[str, str]]:
    """Every column that names a person (foreign key or not) the seed left empty
    for ``person``, the accepted gaps aside."""
    missing: list[tuple[str, str]] = []
    for table, column in [*_keys_to_users(conn), *UNKEYED]:
        if (table, column) in ACCEPTED_GAPS:
            continue
        query = sql.SQL("select count(*) from public.{} where {}::text = %s").format(
            sql.Identifier(table), sql.Identifier(column)
        )
        row = conn.execute(query, (person,)).fetchone()
        if not row or not row[0]:
            missing.append((table, column))
    return missing


@dataclass(frozen=True, slots=True)
class Twins:
    api: RealDb
    ts_owner_url: str
    ts_app_url: str
    seed_url: str


def _database(pg: TempPostgres, template: str) -> str:
    name = f"twin_{uuid.uuid4().hex[:10]}"
    with pg.admin() as conn:
        conn.execute(
            sql.SQL("create database {} template {}").format(
                sql.Identifier(name), sql.Identifier(template)
            )
        )
    return name


def _drop(pg: TempPostgres, name: str) -> None:
    with pg.admin() as conn:
        conn.execute(
            sql.SQL("drop database if exists {} with (force)").format(
                sql.Identifier(name)
            )
        )


@pytest.fixture
def leaving() -> str:
    return MEMBER_ID


@pytest.fixture
async def twins(
    pg: TempPostgres, migrated_core_template: str, leaving: str
) -> AsyncIterator[Twins]:
    """One seed, copied twice: the api's copy (its pools installed) and TS's."""
    seed = _database(pg, migrated_core_template)
    names = [seed]
    pools: Pools | None = None
    try:
        seed_url = pg.url_for("postgres", seed)
        # seed_household writes through RealDb.execute, which needs only the URL.
        seed_household(RealDb(seed_url, "", cast("Pools", None)))
        with psycopg.connect(seed_url, autocommit=True) as conn:
            _seed(conn, leaving)
        api_name, ts_name = _database(pg, seed), _database(pg, seed)
        names += [api_name, ts_name]
        api_owner = pg.url_for("postgres", api_name)
        api_app = pg.url_for(APP_ROLE, api_name)
        pools = await Pools.open(api_owner, api_app)
        db.install(pools)
        yield Twins(
            api=RealDb(owner_url=api_owner, app_url=api_app, pools=pools),
            ts_owner_url=pg.url_for("postgres", ts_name),
            ts_app_url=pg.url_for(APP_ROLE, ts_name),
            seed_url=seed_url,
        )
    finally:
        if pools is not None:
            db.uninstall()
            await pools.close()
        for name in reversed(names):
            _drop(pg, name)


def _snapshot(
    url: str, since: datetime, caller_session: str | None
) -> dict[str, list[str]]:
    """Every public table's rows, as sorted JSON. A time written during the removal
    reads ``<during>`` (each server stamps its own clock); the analytics row a call
    writes loses its random id and its duration; the caller's session loses the
    times the route's sign-in slides, and the caller loses the ``last_seen_at`` a
    signed-in request stamps (TS's route does both too, and its removal is called
    below the route here)."""
    out: dict[str, list[str]] = {}
    with psycopg.connect(url, autocommit=True) as conn:
        found = (
            conn.execute(
                "select user_id::text from public.site_sessions where id = %s",
                (caller_session,),
            ).fetchone()
            if caller_session
            else None
        )
        caller_user = found[0] if found else None
        tables = [
            str(t)
            for (t,) in conn.execute(
                "select tablename from pg_tables where schemaname = 'public' order by 1"
            ).fetchall()
        ]
        for table in tables:
            times = {
                str(c)
                for (c,) in conn.execute(
                    "select column_name from information_schema.columns "
                    "where table_schema = 'public' and table_name = %s "
                    "and data_type like 'timestamp%%'",
                    (table,),
                ).fetchall()
            }
            query = sql.SQL("select to_jsonb(t) from public.{} t").format(
                sql.Identifier(table)
            )
            rows: list[str] = []
            for (row,) in conn.execute(query).fetchall():
                record = cast("dict[str, Any]", row)
                fresh = False
                for column in times:
                    value = record.get(column)
                    if value is not None and datetime.fromisoformat(value) >= since:
                        record[column] = "<during>"
                        fresh = True
                if table == "tool_analytics" and fresh:
                    record.pop("id", None)
                    record.pop("duration_ms", None)
                if table == "site_sessions" and record.get("id") == caller_session:
                    record.pop("last_seen_at", None)
                    record.pop("expires_at", None)
                if table == "users" and caller_user and record.get("id") == caller_user:
                    record.pop("last_seen_at", None)
                rows.append(json.dumps(record, sort_keys=True))
            out[table] = sorted(rows)
    return out


def _differences(
    ts: dict[str, list[str]], api: dict[str, list[str]]
) -> dict[str, dict[str, list[str]]]:
    return {
        table: {
            "ts_only": sorted(set(ts[table]) - set(api.get(table, []))),
            "api_only": sorted(set(api.get(table, [])) - set(ts[table])),
        }
        for table in ts
        if ts[table] != api.get(table)
    }


def _now(url: str) -> datetime:
    with psycopg.connect(url, autocommit=True) as conn:
        row = conn.execute("select clock_timestamp()").fetchone()
    assert row is not None
    return cast("datetime", row[0])


def _gone(url: str, person: str) -> bool:
    with psycopg.connect(url, autocommit=True) as conn:
        row = conn.execute(
            "select count(*) from public.users where id = %s", (person,)
        ).fetchone()
    return row is not None and row[0] == 0


_TS_REMOVE = """
const { removeHouseholdMemberAccount } = await import(src + "/db/household.ts");
await removeHouseholdMemberAccount(input.householdId, input.leaving);
return null;
"""

# TS's delete_account tool, as a client calls it over /mcp (withAnalytics and all).
_TS_DELETE = """
const { handleMcp } = await import(src + "/mcp/server.ts");
const body = JSON.stringify({
    jsonrpc: "2.0", id: 1, method: "tools/call",
    params: { name: "delete_account", arguments: { confirm: true } },
});
const headers = {
    accept: "application/json, text/event-stream",
    "content-type": "application/json",
    "mcp-protocol-version": "2025-11-25",
};
const values = { authContext: { kind: "user", userId: input.leaving } };
const c = {
    req: { method: "POST", raw: new Request("http://x/mcp", { method: "POST", headers, body }) },
    get: (k) => values[k],
    set: (k, v) => { values[k] = v; },
};
const res = await handleMcp(c);
return { status: res.status, text: await res.text() };
"""


async def _remove_on_both(twins: Twins, tmp_path: Path, leaving: str) -> str:
    """The owner removes ``leaving`` on each copy; returns the api caller's session."""
    token = await create_session(OWNER_ID, HOUSEHOLD_ID, None)
    caller = session_id_for(token)
    with (
        psycopg.connect(twins.api.owner_url, autocommit=True) as api,
        psycopg.connect(twins.ts_owner_url, autocommit=True) as ts,
    ):
        row = api.execute(
            "select to_jsonb(s) from public.site_sessions s where id = %s", (caller,)
        ).fetchone()
        assert row is not None
        ts.execute(
            "insert into public.site_sessions select * from "
            "jsonb_populate_record(null::public.site_sessions, %s)",
            (json.dumps(row[0]),),
        )
    run_ts(
        twins.ts_owner_url,
        twins.ts_app_url,
        tmp_path,
        _TS_REMOVE,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        leaving=leaving,
    )
    async with served(auth_app(twins.api), twins.api) as client:
        client.cookies.set("nm_session", token)
        res = await client.delete(
            f"/api/v1/household/members/{leaving}", params={"confirm": "true"}
        )
    assert res.status_code == 204, res.text
    return caller


async def _delete_on_both(twins: Twins, tmp_path: Path, leaving: str) -> None:
    """``leaving`` deletes their own account on each copy, through the tool."""
    answered = run_ts(
        twins.ts_owner_url,
        twins.ts_app_url,
        tmp_path,
        _TS_DELETE,
        actor=user_actor(leaving, HOUSEHOLD_ID),
        leaving=leaving,
    )
    assert answered["status"] == 200, answered
    assert "permanently deleted" in answered["text"], answered
    result = await call_tool(
        UserActor(leaving, HOUSEHOLD_ID), "delete_account", {"confirm": True}
    )
    assert "permanently deleted" in result["content"][0]["text"], result


@pytest.mark.parametrize(
    ("path", "leaving"),
    [
        pytest.param("remove", MEMBER_ID, id="remove-member"),
        pytest.param("remove", ADMIN_ID, id="remove-admin"),
        pytest.param("delete", MEMBER_ID, id="delete-account-member"),
        pytest.param("delete", ADMIN_ID, id="delete-account-admin"),
        pytest.param("delete", OWNER_ID, id="delete-account-owner"),
    ],
)
async def test_a_removal_leaves_the_same_rows_on_both_servers(
    twins: Twins,
    tmp_path: Path,
    path: str,
    leaving: str,
) -> None:
    person_removal.install(APP_HOOKS)
    with psycopg.connect(twins.seed_url, autocommit=True) as conn:
        keys = _keys_to_users(conn)
        assert sorted(k for k in ACCEPTED_GAPS if k not in keys) == [], (
            "an accepted gap's key is gone: drop it from ACCEPTED_GAPS"
        )
        assert _uncovered(conn, leaving) == [], (
            "a column naming a person has no row of theirs in the seed: seed it"
        )
    since = _now(twins.api.owner_url)
    caller: str | None = None
    if path == "remove":
        caller = await _remove_on_both(twins, tmp_path, leaving)
    else:
        await _delete_on_both(twins, tmp_path, leaving)
    assert _gone(twins.ts_owner_url, leaving)
    assert _gone(twins.api.owner_url, leaving)
    ts = _snapshot(twins.ts_owner_url, since, caller)
    api = _snapshot(twins.api.owner_url, since, caller)
    assert _differences(ts, api) == {}
