"""core/db.py: two pools, one transaction per run(actor), advisory locks.

Against a throwaway Postgres: the app pool connects as a role that row level
security binds, the owner pool as the superuser that bypasses it.
"""

import asyncio
import contextlib
import json
import logging
import re
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import errors as pg_errors

from foodable_api.core import db
from foodable_api.core.actor import HouseholdActor, SystemActor, UserActor
from foodable_api.core.db import (
    ABORTED_TRANSACTION_MESSAGE,
    APP_RUN_IN_SYSTEM_TX_MESSAGE,
    NESTED_RUN_ACTOR_MESSAGE,
    NESTED_RUN_TIMEOUT_MESSAGE,
    POOL_MAX_SIZE,
    AbortedTransactionError,
    AppRunInSystemTxError,
    NestedRunMismatchError,
    Pools,
    advisory_xact_lock,
    advisory_xact_lock_id,
    advisory_xact_lock_shared,
    failing_as,
    run,
)
from tests.core.conftest import (
    HOUSEHOLD_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.support.pg import APP_ROLE, TempPostgres

HOUSEHOLD_A = "00000000-0000-4000-8000-020000000001"
HOUSEHOLD_B = "00000000-0000-4000-8000-020000000002"
USER_A = "00000000-0000-4000-8000-010000000001"
FIXTURES = Path(__file__).parent.parent / "fixtures"


@pytest.fixture(scope="session")
def schema(pg: TempPostgres) -> None:
    with pg.admin() as conn:
        conn.execute(
            """
            create table public.meals (
                id serial primary key,
                household_id uuid not null,
                name text not null,
                eaten_at timestamptz not null default now()
            )
            """
        )
        # A zone that is not UTC, so a setting that leaked or never applied shows.
        conn.execute("alter database foodable set timezone = 'America/New_York'")
        conn.execute("alter table public.meals enable row level security")
        conn.execute(
            """
            create policy household_rows on public.meals
                using (household_id = nullif(
                    current_setting('app.household_id', true), '')::uuid)
                with check (household_id = nullif(
                    current_setting('app.household_id', true), '')::uuid)
            """
        )
        conn.execute(
            f"grant select, insert, update, delete on public.meals to {APP_ROLE}"
        )
        conn.execute(
            f"grant usage, select on sequence public.meals_id_seq to {APP_ROLE}"
        )


@pytest.fixture
async def pools(pg: TempPostgres, schema: None) -> AsyncIterator[Pools]:
    with pg.admin() as conn:
        conn.execute("truncate public.meals")
        conn.execute(
            "insert into public.meals (household_id, name, eaten_at) values "
            "(%s, 'oats', '2026-11-30 09:00:00+00'), "
            "(%s, 'rice', '2026-11-30 10:00:00+00')",
            (HOUSEHOLD_A, HOUSEHOLD_B),
        )
    opened = await Pools.open(pg.owner_url, pg.app_url)
    db.install(opened)
    try:
        yield opened
    finally:
        db.uninstall()
        await opened.close()


async def test_a_user_run_sets_the_four_transaction_settings(pools: Pools) -> None:
    async with run(UserActor(USER_A, HOUSEHOLD_A)) as tx:
        row = (
            await tx.fetch(
                "select current_setting('request.jwt.claim.sub') as sub, "
                "current_setting('app.household_id') as household, "
                "current_setting('TimeZone') as tz, "
                "current_setting('statement_timeout') as timeout"
            )
        )[0]
    assert row == {
        "sub": USER_A,
        "household": HOUSEHOLD_A,
        "tz": "UTC",
        "timeout": "15s",
    }


async def test_the_household_token_and_the_system_set_empty_settings(
    pools: Pools,
) -> None:
    query = (
        "select current_setting('request.jwt.claim.sub') as sub, "
        "current_setting('app.household_id') as household"
    )
    async with run(HouseholdActor(HOUSEHOLD_A)) as tx:
        assert (await tx.fetch(query))[0] == {"sub": "", "household": HOUSEHOLD_A}
    async with run(SystemActor()) as tx:
        assert (await tx.fetch(query))[0] == {"sub": "", "household": ""}


async def test_settings_do_not_outlive_the_transaction(pools: Pools) -> None:
    async with run(UserActor(USER_A, HOUSEHOLD_A)):
        pass
    # The very connection the run used goes back to the pool: nothing it set stays.
    async with pools.app.connection() as conn:
        cursor = await conn.execute(
            "select current_setting('request.jwt.claim.sub', true) as sub, "
            "current_setting('app.household_id', true) as household, "
            "current_setting('TimeZone') as tz, "
            "current_setting('statement_timeout') as timeout"
        )
        row = await cursor.fetchone()
    assert row is not None
    assert row["sub"] in ("", None)
    assert row["household"] in ("", None)
    assert row["tz"] == "America/New_York"
    assert row["timeout"] == "0"


async def test_the_session_zone_is_utc_inside_a_run_whatever_the_database_default(
    pools: Pools,
) -> None:
    async with run(SystemActor()) as tx:
        tz = (await tx.fetch("select current_setting('TimeZone') as tz"))[0]["tz"]
        rows = await tx.rows("select timestamptz '2026-11-30 09:00:00+00' as at")
    assert tz == "UTC"
    assert rows == [{"at": "2026-11-30T09:00:00+00:00"}]


async def test_the_timeout_is_per_run(pools: Pools) -> None:
    timeouts: list[str] = []

    async def work() -> None:
        async with run(SystemActor(), timeout_ms=40) as tx:
            got = await tx.fetch("select current_setting('statement_timeout') as t")
            timeouts.append(got[0]["t"])
            await tx.execute("select pg_sleep(2)")

    with pytest.raises(pg_errors.QueryCanceled):
        await work()
    assert timeouts == ["40ms"]


async def test_users_and_households_use_the_app_pool_and_the_system_the_owner_pool(
    pools: Pools,
) -> None:
    async with run(UserActor(USER_A, HOUSEHOLD_A)) as tx:
        assert (await tx.fetch("select current_user as u"))[0]["u"] == APP_ROLE
    async with run(HouseholdActor(HOUSEHOLD_A)) as tx:
        assert (await tx.fetch("select current_user as u"))[0]["u"] == APP_ROLE
    async with run(SystemActor()) as tx:
        assert (await tx.fetch("select current_user as u"))[0]["u"] == "postgres"


async def test_row_level_security_shows_an_app_actor_only_its_household(
    pools: Pools,
) -> None:
    async with run(HouseholdActor(HOUSEHOLD_A)) as tx:
        assert [r["name"] for r in await tx.fetch("select name from public.meals")] == [
            "oats"
        ]
    async with run(HouseholdActor(HOUSEHOLD_B)) as tx:
        assert [r["name"] for r in await tx.fetch("select name from public.meals")] == [
            "rice"
        ]
    async with run(SystemActor()) as tx:
        names = [r["name"] for r in await tx.fetch("select name from public.meals")]
        assert sorted(names) == ["oats", "rice"]


async def test_an_app_actor_cannot_write_another_households_row(pools: Pools) -> None:
    with pytest.raises(pg_errors.InsufficientPrivilege):
        async with run(HouseholdActor(HOUSEHOLD_A)) as tx:
            await tx.execute(
                "insert into public.meals (household_id, name) values (%s, 'nope')",
                (HOUSEHOLD_B,),
            )


async def test_a_nested_run_with_the_same_actor_is_the_same_transaction(
    pools: Pools,
) -> None:
    actor = UserActor(USER_A, HOUSEHOLD_A)
    async with run(actor) as outer:
        await outer.execute(
            "insert into public.meals (household_id, name) values (%s, 'toast')",
            (HOUSEHOLD_A,),
        )
        # An equal actor, built again, is the same identity.
        async with run(UserActor(USER_A, HOUSEHOLD_A)) as inner:
            assert inner is outer
            names = [
                r["name"] for r in await inner.fetch("select name from public.meals")
            ]
            assert "toast" in names
    # So is the household's own token inside the household's own token.
    async with (
        run(HouseholdActor(HOUSEHOLD_A)) as outer_household,
        run(HouseholdActor(HOUSEHOLD_A)) as inner_household,
    ):
        assert inner_household is outer_household


async def test_a_nested_run_as_another_person_is_refused_not_run_as_the_outer_one(
    pools: Pools,
) -> None:
    other_user = "00000000-0000-4000-8000-010000000002"
    async with run(UserActor(USER_A, HOUSEHOLD_A)) as outer:
        with pytest.raises(NestedRunMismatchError) as caught:
            async with run(UserActor(other_user, HOUSEHOLD_A)):
                pass
        assert str(caught.value) == NESTED_RUN_ACTOR_MESSAGE
        # The refusal leaves the outer transaction usable and still its own.
        sub = (await outer.fetch("select current_setting('request.jwt.claim.sub') s"))[
            0
        ]
        assert sub["s"] == USER_A


async def test_a_nested_run_for_another_household_or_kind_of_actor_is_refused(
    pools: Pools,
) -> None:
    async with run(UserActor(USER_A, HOUSEHOLD_A)):
        for other in (
            UserActor(USER_A, HOUSEHOLD_B),
            HouseholdActor(HOUSEHOLD_A),
            HouseholdActor(HOUSEHOLD_B),
        ):
            with pytest.raises(NestedRunMismatchError):
                async with run(other):
                    pass
    async with run(HouseholdActor(HOUSEHOLD_A)):
        with pytest.raises(NestedRunMismatchError):
            async with run(UserActor(USER_A, HOUSEHOLD_A)):
                pass


async def test_a_nested_run_with_another_timeout_is_refused_one_without_inherits(
    pools: Pools,
) -> None:
    actor = HouseholdActor(HOUSEHOLD_A)
    async with run(actor, timeout_ms=100) as outer:
        with pytest.raises(NestedRunMismatchError) as caught:
            async with run(actor, timeout_ms=60_000):
                pass
        assert str(caught.value) == NESTED_RUN_TIMEOUT_MESSAGE
        # The same value, or none (the default), keeps the outer transaction and its 100 ms.
        async with run(actor, timeout_ms=100) as same:
            assert same is outer
        async with run(actor) as unspecified:
            assert unspecified is outer
        shown = (await outer.fetch("select current_setting('statement_timeout') t"))[0]
        assert shown["t"] == "100ms"


async def test_after_a_refused_nested_run_a_new_run_can_use_another_actor(
    pools: Pools,
) -> None:
    async with run(UserActor(USER_A, HOUSEHOLD_A)):
        with pytest.raises(NestedRunMismatchError):
            async with run(HouseholdActor(HOUSEHOLD_B)):
                pass
    async with run(HouseholdActor(HOUSEHOLD_B)) as tx:
        rows = await tx.fetch("select name from public.meals")
    assert [r["name"] for r in rows] == ["rice"]


async def test_a_failure_rolls_back_the_outer_and_the_nested_work(pools: Pools) -> None:
    async def work() -> None:
        async with run(HouseholdActor(HOUSEHOLD_A)) as outer:
            await outer.execute(
                "insert into public.meals (household_id, name) values (%s, 'gone')",
                (HOUSEHOLD_A,),
            )
            async with run(HouseholdActor(HOUSEHOLD_A)):
                raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        await work()
    async with run(SystemActor()) as tx:
        names = [r["name"] for r in await tx.fetch("select name from public.meals")]
    assert "gone" not in names


async def test_a_run_whose_transaction_a_caught_error_aborted_raises_and_keeps_nothing(
    pools: Pools,
) -> None:
    async def swallows() -> None:
        # The body catches the failed statement and returns as if all went well: the
        # commit would silently be a rollback, so run() says so instead.
        async with run(HouseholdActor(HOUSEHOLD_A)) as tx:
            await tx.execute(
                "insert into public.meals (household_id, name) values (%s, 'lost')",
                (HOUSEHOLD_A,),
            )
            with contextlib.suppress(pg_errors.DivisionByZero):
                await tx.execute("select 1/0")

    async def nested_swallows() -> None:
        # A nested run that joined it says so as it ends, before more work goes on.
        async with run(SystemActor()) as outer:
            async with run(SystemActor()) as inner:
                with contextlib.suppress(pg_errors.DivisionByZero):
                    await inner.execute("select 1/0")
            await outer.execute("select 1")

    with pytest.raises(AbortedTransactionError) as caught:
        await swallows()
    assert str(caught.value) == ABORTED_TRANSACTION_MESSAGE
    with pytest.raises(AbortedTransactionError):
        await nested_swallows()
    async with run(SystemActor()) as tx:
        names = [r["name"] for r in await tx.fetch("select name from public.meals")]
    assert "lost" not in names


async def test_a_system_run_inside_a_user_run_gets_its_own_owner_transaction(
    pools: Pools,
) -> None:
    async with run(HouseholdActor(HOUSEHOLD_A)) as outer:
        await outer.execute(
            "insert into public.meals (household_id, name) values (%s, 'pending')",
            (HOUSEHOLD_A,),
        )
        async with run(SystemActor()) as system:
            assert system is not outer
            assert (await system.fetch("select current_user as u"))[0][
                "u"
            ] == "postgres"
            # It does not see the outer transaction's uncommitted row.
            names = [
                r["name"] for r in await system.fetch("select name from public.meals")
            ]
            assert "pending" not in names


async def test_an_app_run_inside_a_system_run_is_refused(pools: Pools) -> None:
    async with run(SystemActor()):
        with pytest.raises(AppRunInSystemTxError) as caught:
            async with run(UserActor(USER_A, HOUSEHOLD_A)):
                pass
    assert str(caught.value) == APP_RUN_IN_SYSTEM_TX_MESSAGE
    assert "system transaction" in APP_RUN_IN_SYSTEM_TX_MESSAGE


async def test_without_an_app_url_a_system_run_in_a_person_run_is_still_its_own_transaction(
    pg: TempPostgres, schema: None
) -> None:
    # No DATABASE_APP_URL: it must behave as with one, not reuse the person's run.
    one = await Pools.open(pg.owner_url, None)
    db.install(one)
    try:
        async with (
            run(HouseholdActor(HOUSEHOLD_A)) as outer,
            run(SystemActor()) as system,
        ):
            assert system is not outer
        async with run(SystemActor()) as outer_system:
            with pytest.raises(AppRunInSystemTxError):
                async with run(HouseholdActor(HOUSEHOLD_A)):
                    pass
            assert outer_system is not None
    finally:
        db.uninstall()
        await one.close()


async def system_run_in_a_person_run(barrier: asyncio.Barrier) -> str:
    async with run(HouseholdActor(HOUSEHOLD_A)) as person:
        await person.execute("select 1")
        # Every request now holds its person connection, so a system run that takes
        # a second one from the same pool would wait for a connection nobody frees.
        await barrier.wait()
        async with run(SystemActor()) as system:
            return str((await system.fetch("select 1 as x"))[0]["x"])


@pytest.mark.parametrize("with_app_url", [True, False], ids=["two urls", "one url"])
async def test_a_pool_full_of_requests_that_each_nest_a_system_run_does_not_deadlock(
    pg: TempPostgres, schema: None, with_app_url: bool
) -> None:
    # No hold-and-wait: POOL_MAX_SIZE requests each hold a person's connection and ask
    # for a system one. With DATABASE_APP_URL unset (docs/self-hosting.md, compose, dev)
    # that used to be one pool, so all ten waited for an eleventh until the pool
    # timeout and then failed.
    pools = await Pools.open(
        pg.owner_url, pg.app_url if with_app_url else None, connect_timeout=3
    )
    db.install(pools)
    try:
        barrier = asyncio.Barrier(POOL_MAX_SIZE)
        started = time.monotonic()
        outcomes = await asyncio.gather(
            *(system_run_in_a_person_run(barrier) for _ in range(POOL_MAX_SIZE)),
            return_exceptions=True,
        )
        assert outcomes == ["1"] * POOL_MAX_SIZE
        assert time.monotonic() - started < 2
        # And it keeps working: the connections went back.
        async with run(SystemActor()) as tx:
            assert (await tx.fetch("select 1 as x"))[0]["x"] == 1
    finally:
        db.uninstall()
        await pools.close()


async def test_run_after_the_block_ends_starts_a_new_transaction(pools: Pools) -> None:
    async with run(SystemActor()) as first:
        pass
    async with run(SystemActor()) as second:
        assert second is not first


async def test_without_installed_pools_run_says_so() -> None:
    db.uninstall()
    with pytest.raises(RuntimeError, match="pools"):
        async with run(SystemActor()):
            pass


async def test_rows_returns_json_agg_shapes_with_utc_timestamps(pools: Pools) -> None:
    async with run(HouseholdActor(HOUSEHOLD_A)) as tx:
        got = await tx.rows("select name, eaten_at from public.meals order by id")
        assert got == [{"name": "oats", "eaten_at": "2026-11-30T09:00:00+00:00"}]
        assert await tx.rows("select 1 as n where false") == []


async def test_one_and_maybe_one_count_their_rows(pools: Pools) -> None:
    async with run(SystemActor()) as tx:
        oats = await tx.one(
            "select name from public.meals where name = %s", ("oats",), "meal"
        )
        assert oats == {"name": "oats"}
        assert (
            await tx.maybe_one(
                "select name from public.meals where false", None, "meal"
            )
            is None
        )
        with pytest.raises(LookupError, match="meal: expected 1 row, got 2"):
            await tx.one("select name from public.meals", None, "meal")
        with pytest.raises(LookupError, match="meal: expected 1 row, got 0"):
            await tx.one("select name from public.meals where false", None, "meal")


async def _fail_as(context: str, query: str, params: Any = None) -> db.DatabaseError:
    async def failing() -> None:
        async with run(SystemActor()) as tx:
            with failing_as(context):
                if query.startswith("insert"):
                    await tx.execute(query, params)  # type: ignore[arg-type]
                else:
                    await tx.one(query, params, "meal")  # type: ignore[arg-type]

    with pytest.raises(db.DatabaseError) as caught:
        await failing()
    return caught.value


async def test_a_failed_statement_is_worded_as_the_bun_adapters_word_it(
    pools: Pools,
) -> None:
    """``Failed to <context>: <primary message>``, without psycopg's CONTEXT and
    DETAIL lines, the original error kept as the cause (its SQLSTATE included)."""
    bad_id = await _fail_as(
        "update weight",
        "select 1 from public.meals where household_id = %s",
        ("nope",),
    )
    assert str(bad_id) == (
        'Failed to update weight: invalid input syntax for type uuid: "nope"'
    )
    assert isinstance(bad_id.__cause__, pg_errors.InvalidTextRepresentation)

    dup = await _fail_as(
        "insert meal",
        "insert into public.meals (id, household_id, name) "
        "select id, household_id, name from public.meals",
    )
    assert "\n" not in str(dup)
    assert str(dup).startswith("Failed to insert meal: duplicate key value")

    counted = await _fail_as("get meal", "select 1 where false")
    assert str(counted) == "Failed to get meal: meal: expected 1 row, got 0"


async def test_connections_do_not_use_prepared_statements(pools: Pools) -> None:
    async with run(SystemActor()) as tx:
        assert tx.connection.prepare_threshold is None
    async with run(HouseholdActor(HOUSEHOLD_A)) as tx:
        assert tx.connection.prepare_threshold is None


async def drop_every_other_backend(pg: TempPostgres) -> int:
    """Terminate the pooled connections, as a Postgres restart or a proxy does."""
    with pg.admin() as conn:
        row = conn.execute(
            "select count(pg_terminate_backend(pid)) from pg_stat_activity "
            "where datname = 'foodable' and pid <> pg_backend_pid()"
        ).fetchone()
        assert row is not None
        killed = int(row[0])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            left = conn.execute(
                "select count(*) from pg_stat_activity "
                "where datname = 'foodable' and pid <> pg_backend_pid()"
            ).fetchone()
            if left is not None and left[0] == 0:
                break
            await asyncio.sleep(0.05)
    return killed


async def test_connections_the_server_dropped_are_replaced_not_handed_out(
    pg: TempPostgres, pools: Pools
) -> None:
    for actor in (HouseholdActor(HOUSEHOLD_A), SystemActor()):
        async with run(actor) as tx:
            assert (await tx.fetch("select 1 as x"))[0]["x"] == 1
    assert await drop_every_other_backend(pg) >= 2
    # Three runs per pool: the first one used to raise AdminShutdown on the dead socket.
    for actor in (HouseholdActor(HOUSEHOLD_A), SystemActor()):
        for _ in range(3):
            async with run(actor) as tx:
                assert (await tx.fetch("select 1 as x"))[0]["x"] == 1
    await pools.ping()


async def hold_and_read(actor: HouseholdActor | SystemActor) -> int:
    async with run(actor) as tx:
        return int((await tx.fetch("select 1 as x"))[0]["x"])


@pytest.mark.parametrize(
    "actor",
    [HouseholdActor(HOUSEHOLD_A), SystemActor()],
    ids=["app pool", "owner pool"],
)
async def test_a_lone_request_after_a_restart_finds_a_working_connection_fast(
    pg: TempPostgres, schema: None, actor: HouseholdActor | SystemActor
) -> None:
    # A Postgres restart or failover kills every pooled connection. psycopg_pool checks
    # a connection when it hands it out and backs off (1 s, 2 s, 4 s, ...) after each
    # one that fails, so a pool that held five or more idle connections used to spend
    # the whole timeout on dead ones and fail the first request with PoolTimeout.
    pools = await Pools.open(pg.owner_url, pg.app_url, connect_timeout=5)
    db.install(pools)
    try:
        barrier = asyncio.Barrier(POOL_MAX_SIZE)

        async def hold() -> None:
            async with run(actor) as tx:
                await tx.execute("select 1")
                await barrier.wait()

        # POOL_MAX_SIZE connections open at once, then all idle in the pool.
        await asyncio.gather(*(hold() for _ in range(POOL_MAX_SIZE)))
        assert await drop_every_other_backend(pg) >= POOL_MAX_SIZE

        started = time.monotonic()
        async with run(actor) as tx:
            assert (await tx.fetch("select 1 as x"))[0]["x"] == 1
        assert time.monotonic() - started < 3
        # The dead ones are gone: ten more at once get a connection each.
        outcomes = await asyncio.gather(
            *(hold_and_read(actor) for _ in range(POOL_MAX_SIZE)),
            return_exceptions=True,
        )
        assert outcomes == [1] * POOL_MAX_SIZE
    finally:
        db.uninstall()
        await pools.close()


async def test_each_pool_holds_at_most_ten_connections(pools: Pools) -> None:
    assert pools.owner.max_size == 10
    assert pools.app.max_size == 10


async def test_without_an_app_url_the_app_pool_is_a_second_pool_on_the_owner_url_and_the_log_says_so(
    pg: TempPostgres, schema: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="foodable.db")
    one_pool = await Pools.open(pg.owner_url, None)
    try:
        # Two pools, so a system run inside a person's run cannot wait on its own pool.
        assert one_pool.app is not one_pool.owner
        assert one_pool.app.conninfo == one_pool.owner.conninfo
        assert one_pool.app.max_size == one_pool.owner.max_size == POOL_MAX_SIZE
        await one_pool.ping()
        assert (
            "[db] DATABASE_APP_URL is unset: app connections use DATABASE_URL, "
            "so row level security is not enforced"
        ) in caplog.messages
    finally:
        await one_pool.close()


async def test_with_an_app_url_the_log_names_the_variable_never_the_url(
    pg: TempPostgres, schema: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="foodable.db")
    two = await Pools.open(pg.owner_url, pg.app_url)
    try:
        assert two.app is not two.owner
        assert (
            "[db] app connections use DATABASE_APP_URL; "
            "system work and migrations use DATABASE_URL"
        ) in caplog.messages
        assert all("postgresql://" not in m for m in caplog.messages)
    finally:
        await two.close()


async def test_ping_reaches_both_pools(pools: Pools) -> None:
    await pools.ping()


async def test_ping_fails_when_the_database_is_down() -> None:
    dead = await Pools.open(
        "postgresql://postgres@127.0.0.1:1/foodable", None, connect_timeout=1
    )
    try:
        with pytest.raises(psycopg.OperationalError):
            await dead.ping()
    finally:
        await dead.close()


# ---- advisory locks: the same key, the same hash, as the Bun app takes ----


def _held_locks(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(r["mode"], str(r["key"])) for r in rows]


HELD = (
    "select mode, ((classid::bigint << 32) | objid::bigint) as key "
    "from pg_locks where locktype = 'advisory' and pid = pg_backend_pid()"
)


async def test_every_hashed_lock_form_takes_the_bigint_the_bun_app_takes(
    pools: Pools,
) -> None:
    fixture = json.loads((FIXTURES / "advisory_locks.json").read_text())
    assert len(fixture["hashed"]) >= 10
    for entry in fixture["hashed"]:
        async with run(SystemActor()) as tx:
            if entry["form"] == "xact":
                await advisory_xact_lock(tx, entry["key"])
                mode = "ExclusiveLock"
            else:
                assert entry["form"] == "xact_shared"
                await advisory_xact_lock_shared(tx, entry["key"])
                mode = "ShareLock"
            assert _held_locks(await tx.fetch(HELD)) == [(mode, entry["hash"])], entry


async def test_the_raw_login_session_lock_is_the_bare_bigint(pools: Pools) -> None:
    fixture = json.loads((FIXTURES / "advisory_locks.json").read_text())
    assert fixture["raw"][0]["bigint"] == 7314002
    async with run(SystemActor()) as tx:
        await advisory_xact_lock_id(tx, fixture["raw"][0]["bigint"])
        assert _held_locks(await tx.fetch(HELD)) == [("ExclusiveLock", "7314002")]


async def test_an_advisory_lock_is_released_when_the_transaction_ends(
    pools: Pools,
) -> None:
    async with run(SystemActor()) as tx:
        await advisory_xact_lock(tx, "bulk:x")
        pid = (await tx.fetch("select pg_backend_pid() as pid"))[0]["pid"]
    async with run(SystemActor()) as tx:
        left = await tx.fetch(
            "select 1 from pg_locks where locktype = 'advisory' and pid = %s", (pid,)
        )
    assert left == []


# ---- the one way to a connection, so no query skips RLS or bypasses the role ----

APP_DIR = Path(__file__).parent.parent.parent / "foodable_api"
RAW_POOL_USE = re.compile(
    r"psycopg_pool|AsyncConnectionPool|psycopg\.(?:AsyncConnection|Connection)\b"
    r"|\.connect\("
)


# The modules allowed to connect, and why.
MAY_CONNECT = {
    "core/db.py": "the pools and run()",
    # A session advisory lock lives as long as its connection, so the scheduler keeps
    # one owner connection of its own for the job locks. It runs only the lock and a
    # liveness ``select 1`` on it; the jobs themselves go through run(SystemActor()).
    "core/jobs.py": "the job scheduler's lock connection",
}


def test_nothing_outside_core_db_opens_a_connection_or_a_pool() -> None:
    offenders: list[str] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        rel = path.relative_to(APP_DIR).as_posix()
        if rel in MAY_CONNECT:
            continue
        if RAW_POOL_USE.search(path.read_text(encoding="utf-8")):
            offenders.append(rel)
    assert offenders == []


def test_the_scan_sees_the_package() -> None:
    assert len(list(APP_DIR.rglob("*.py"))) > 5
    assert (APP_DIR / "core" / "db.py").is_file()


# --- the RLS sweep over the real schema: an app actor reaches its own household
# only. apps/server/src/db/rls-*.test.ts seeds every table; this checks the shape of
# every household table and runs the sign-in tables and the membership tables for real,
# through run(), which is the api's only way to a connection.

# Tables with a household_id that deliberately have no foodable_app policy (the
# system reaches them on the owner connection), as rls-household.test.ts lists them.
SYSTEM_ONLY_HOUSEHOLD_TABLES = {
    "flag_assignments",
    "household_mcp_tokens",
    "site_sessions",
}


async def test_rls_sweep_every_household_table_is_scoped_or_system_only(
    real_db: RealDb,
) -> None:
    rows = real_db.rows(
        """
        select c.relname, c.relrowsecurity,
               coalesce(string_agg(coalesce(p.qual, '') || ' ' ||
                   coalesce(p.with_check, ''), ' ')
                   filter (where 'foodable_app' = any (p.roles)), '') as app_rules
        from pg_class c
        join pg_namespace n on n.oid = c.relnamespace
        join pg_attribute a on a.attrelid = c.oid and a.attname = 'household_id'
            and not a.attisdropped
        left join pg_policies p on p.schemaname = 'public' and p.tablename = c.relname
        where n.nspname = 'public' and c.relkind in ('r', 'p')
        group by c.relname, c.relrowsecurity
        order by 1
        """
    )
    assert len(rows) > 20
    problems: list[str] = []
    for table, rls_on, rules in rows:
        if not rls_on:
            problems.append(f"{table}: row level security is off")
        elif table in SYSTEM_ONLY_HOUSEHOLD_TABLES:
            if rules:
                problems.append(f"{table}: system-only but has a foodable_app policy")
        elif "app.household_id" not in rules and "auth.uid()" not in rules:
            problems.append(f"{table}: no foodable_app policy scoped to a household")
    assert problems == []


async def test_rls_sweep_an_app_actor_reaches_only_its_own_household(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    for household, owner in (
        (HOUSEHOLD_ID, OWNER_ID),
        (OTHER_HOUSEHOLD_ID, OTHER_OWNER_ID),
    ):
        real_db.execute(
            "insert into public.feature_flag_values (household_id, name, value) "
            "values (%s, 'mcp-share-links', 'true')",
            (household,),
        )
        real_db.execute(
            "insert into public.site_sessions (id, user_id, household_id, expires_at) "
            "values (md5(%s::text), %s, %s, now() + interval '1 day')",
            (owner, owner, household),
        )
    for actor in (UserActor(OWNER_ID, HOUSEHOLD_ID), HouseholdActor(HOUSEHOLD_ID)):
        async with run(actor) as tx:
            flags = await tx.fetch(
                "select household_id::text as h from public.feature_flag_values"
            )
            sessions = await tx.fetch("select id from public.site_sessions")
            members = await tx.fetch(
                "select distinct household_id::text as h from public.household_members"
            )
        assert [r["h"] for r in flags] == [HOUSEHOLD_ID], actor
        assert sessions == [], actor
        assert [r["h"] for r in members] == [HOUSEHOLD_ID], actor
    with pytest.raises(pg_errors.InsufficientPrivilege, match="row-level security"):
        async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
            await tx.execute(
                "insert into public.feature_flag_values (household_id, name, value) "
                "values (%s, 'off-lookups', 'false')",
                (OTHER_HOUSEHOLD_ID,),
            )
    async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
        changed = await tx.fetch(
            "update public.feature_flag_values set value = 'false' "
            "where household_id = %s returning 1",
            (OTHER_HOUSEHOLD_ID,),
        )
    assert changed == []


# macOS has no TCP_USER_TIMEOUT, so Postgres reports ``tcp_user_timeout`` as 0 there
# whatever the client asks for; Linux holds the 60000 ms the client sets.
USER_TIMEOUT = "0" if sys.platform == "darwin" else "60000"


# ---- TCP keepalives: a replica cut off mid-run frees its locks ----


async def test_every_pool_connection_has_tcp_keepalives_both_ways(pools: Pools) -> None:
    """A job's transaction runs on a pool connection and may hold a row or advisory
    lock (the restock runner's ``grocery-line`` lock). The server probes the client
    and drops a dead one within about a minute, and the client probes the server, as
    on the jobs' lock connection and the migration runner's."""
    for pool in (pools.owner, pools.app):
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "select current_setting('tcp_keepalives_idle') as idle, "
                "current_setting('tcp_keepalives_interval') as interval, "
                "current_setting('tcp_keepalives_count') as count, "
                "current_setting('tcp_user_timeout') as user_timeout, "
                "current_setting('client_connection_check_interval') as check"
            )
            assert await cursor.fetchone() == {
                "idle": "30",
                "interval": "10",
                "count": "3",
                "user_timeout": USER_TIMEOUT,
                "check": "2s",
            }
            info = conn.info.get_parameters()
            assert (info["keepalives"], info["keepalives_idle"]) == ("1", "30")
