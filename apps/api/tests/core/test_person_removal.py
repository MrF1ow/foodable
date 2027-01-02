"""A person leaving: one seed with a row of theirs in every table that names a person,
the api's removal run on it (the owner removing them through the route, or them
deleting their own account through ``delete_account``), then every public table read
back and what moved pinned.

Remove-member is a web route, so no recorded golden checks it, and delete_account's
golden seeds no invites, tokens or foods of the person. Here the person has a row in
every table that references ``public.users`` (read off the catalog, so a new foreign
key fails the seed check until the seed covers it), and the person's meals and meal
items, and their recipe portions (no foreign key; the recipes hook deletes them), are
among them. These cases once ran the same seed on the TypeScript server and compared
the two copies row for row; what that proved stays pinned here as ``OUTCOMES``.
"""

import json
from collections.abc import AsyncIterator
from datetime import datetime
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
from tests.support.pg import APP_ROLE, TempPostgres, copy_database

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


def _database(pg: TempPostgres, template: str) -> str:
    return copy_database(pg, template, "removal")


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
async def seeded(
    pg: TempPostgres, migrated_core_template: str, leaving: str
) -> AsyncIterator[RealDb]:
    """The seed on a database of its own, with the api's pools installed."""
    name = _database(pg, migrated_core_template)
    pools: Pools | None = None
    try:
        owner = pg.url_for("postgres", name)
        # seed_household writes through RealDb.execute, which needs only the URL.
        seed_household(RealDb(owner, "", cast("Pools", None)))
        with psycopg.connect(owner, autocommit=True) as conn:
            _seed(conn, leaving)
        app = pg.url_for(APP_ROLE, name)
        pools = await Pools.open(owner, app)
        db.install(pools)
        yield RealDb(owner_url=owner, app_url=app, pools=pools)
    finally:
        if pools is not None:
            db.uninstall()
            await pools.close()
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


def _moves(
    before: dict[str, list[str]], after: dict[str, list[str]]
) -> dict[str, tuple[int, int, int]]:
    """Every table the removal changed: its rows before, its rows after, and how many
    of the rows after are not any row from before (rewritten, a column set null).
    The delete log is read on its own."""
    moved: dict[str, tuple[int, int, int]] = {}
    for table, rows in before.items():
        if table == "test_removal_log":
            continue
        now = after[table]
        if rows != now:
            moved[table] = (len(rows), len(now), len(set(now) - set(rows)))
    return moved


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


def _deleted_in_order(url: str) -> list[str]:
    """The tables a delete trigger saw, in the order the rows went."""
    with psycopg.connect(url, autocommit=True) as conn:
        return [
            str(t)
            for (t,) in conn.execute(
                "select tbl from public.test_removal_log order by seq"
            ).fetchall()
        ]


async def _remove(
    real: RealDb, leaving: str, since: datetime
) -> tuple[str, dict[str, list[str]]]:
    """The owner removes ``leaving`` through the route; the caller's session and the
    snapshot taken just before."""
    token = await create_session(OWNER_ID, HOUSEHOLD_ID, None)
    caller = session_id_for(token)
    before = _snapshot(real.owner_url, since, caller)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        res = await client.delete(
            f"/api/v1/household/members/{leaving}", params={"confirm": "true"}
        )
    assert res.status_code == 204, res.text
    return caller, before


async def _delete(real: RealDb, leaving: str, since: datetime) -> dict[str, list[str]]:
    """``leaving`` deletes their own account through the tool; the snapshot taken
    just before. Their own "Your agents can delete" is On: the tool refuses an
    agent whose person left it Off."""
    real.execute(
        "update public.household_members set agents_can_delete = true "
        "where user_id = %s",
        (leaving,),
    )
    before = _snapshot(real.owner_url, since, None)
    result = await call_tool(
        UserActor(leaving, HOUSEHOLD_ID), "delete_account", {"confirm": True}
    )
    assert "permanently deleted" in result["content"][0]["text"], result
    return before


# What a removal changes, per table: its rows before, its rows after, and how many of
# the rows after are new text (a column of a row that stays is set null). A table
# missing here was not touched. This is a person with the member role leaving by
# their own account: their rows go (by name or by cascade), the rows of the other
# two people stay, and a column that named them on a row that stays is cleared.
LEAVES: dict[str, tuple[int, int, int]] = {
    "agent_actions": (3, 3, 1),
    "auth_codes": (3, 2, 0),
    "export_archives": (3, 2, 0),
    "flag_assignments": (3, 2, 0),
    "flag_beta_events": (6, 5, 1),
    "flag_beta_members": (3, 2, 0),
    "foods": (4, 4, 1),
    "household_invites": (7, 7, 2),
    "household_mcp_tokens": (1, 1, 1),
    "household_members": (4, 3, 0),
    "meal_items": (3, 2, 0),
    "meals": (3, 2, 0),
    "member_allergens": (3, 2, 0),
    "member_avatars": (3, 2, 0),
    "member_dislikes": (3, 2, 0),
    "member_score_settings": (3, 2, 0),
    "notice_dismissals": (3, 3, 1),
    "notification_prefs": (3, 2, 0),
    "notifications": (6, 5, 1),
    "nutrition_goal_days": (3, 2, 0),
    "nutrition_goals": (3, 2, 0),
    "oauth_tokens": (3, 2, 0),
    "person_rules": (3, 2, 0),
    "profiles": (3, 2, 0),
    "recipe_favourites": (3, 2, 0),
    "recipe_portions": (3, 2, 0),
    "recipe_variant_overrides": (3, 2, 0),
    "refresh_tokens": (3, 2, 0),
    "share_links": (3, 3, 1),
    "site_sessions": (3, 2, 0),
    "stock_movements": (3, 3, 1),
    "tool_analytics": (3, 3, 1),
    "users": (5, 4, 0),
    "water_log": (4, 3, 0),
    "weight_log": (3, 2, 0),
}

# Where a case differs from ``LEAVES``. The admin created invites the member did not
# and got notifications the member did not; the owner leaving hands the household to
# someone else (a member row is rewritten). The owner removing someone through the
# route holds a session of their own (the one extra row before), and the route writes
# no tool analytics row where the ``delete_account`` tool does.
ADMIN_LEAVES: dict[str, tuple[int, int, int]] = {
    "flag_beta_events": (6, 4, 1),
    "household_invites": (7, 7, 3),
    "notifications": (6, 4, 2),
}
BY_THE_OWNER: dict[str, tuple[int, int, int]] = {
    "site_sessions": (4, 3, 0),
    "tool_analytics": (3, 2, 0),
}
OWNER_LEAVES: dict[str, tuple[int, int, int]] = {
    "flag_beta_events": (6, 3, 1),
    "household_invites": (7, 7, 4),
    "household_members": (4, 3, 1),
    "notifications": (6, 3, 3),
}

# The tables a delete trigger saw, in order: ``REMOVAL_ORDER``'s tables one by one, a
# person's meal items with their meals, then the ``users`` row and what cascades from it.
DELETED_IN_ORDER = [
    "tool_analytics",
    "water_log",
    "weight_log",
    "nutrition_goals",
    "profiles",
    "recipe_portions",
    "meals",
    "meal_items",
    "oauth_tokens",
    "refresh_tokens",
    "auth_codes",
    "users",
    "nutrition_goal_days",
]

CASES = [
    pytest.param("remove", MEMBER_ID, {**LEAVES, **BY_THE_OWNER}, id="remove-member"),
    pytest.param(
        "remove",
        ADMIN_ID,
        {**LEAVES, **ADMIN_LEAVES, **BY_THE_OWNER},
        id="remove-admin",
    ),
    pytest.param("delete", MEMBER_ID, LEAVES, id="delete-account-member"),
    pytest.param(
        "delete", ADMIN_ID, {**LEAVES, **ADMIN_LEAVES}, id="delete-account-admin"
    ),
    pytest.param(
        "delete", OWNER_ID, {**LEAVES, **OWNER_LEAVES}, id="delete-account-owner"
    ),
]


@pytest.mark.parametrize(("path", "leaving", "moved"), CASES)
async def test_a_removal_changes_exactly_the_pinned_rows(
    seeded: RealDb,
    path: str,
    leaving: str,
    moved: dict[str, tuple[int, int, int]],
) -> None:
    person_removal.install(APP_HOOKS)
    with psycopg.connect(seeded.owner_url, autocommit=True) as conn:
        keys = _keys_to_users(conn)
        assert sorted(k for k in ACCEPTED_GAPS if k not in keys) == [], (
            "an accepted gap's key is gone: drop it from ACCEPTED_GAPS"
        )
        assert _uncovered(conn, leaving) == [], (
            "a column naming a person has no row of theirs in the seed: seed it"
        )
    since = _now(seeded.owner_url)
    caller: str | None = None
    if path == "remove":
        caller, before = await _remove(seeded, leaving, since)
    else:
        before = await _delete(seeded, leaving, since)
    assert _gone(seeded.owner_url, leaving)
    after = _snapshot(seeded.owner_url, since, caller)
    assert _moves(before, after) == moved
    assert _deleted_in_order(seeded.owner_url) == DELETED_IN_ORDER
    # Nothing in the database names the person any more.
    with psycopg.connect(seeded.owner_url, autocommit=True) as conn:
        assert [
            (t, c)
            for t, c in [*_keys_to_users(conn), *UNKEYED]
            if conn.execute(
                sql.SQL("select count(*) from public.{} where {}::text = %s").format(
                    sql.Identifier(t), sql.Identifier(c)
                ),
                (leaving,),
            ).fetchone()
            != (0,)
        ] == []
