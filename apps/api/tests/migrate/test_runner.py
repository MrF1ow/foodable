"""migrate/runner.py: the runner against a real Postgres.

The cases are ported from ``apps/server/src/db/migrate.test.ts``: its expectations are
the spec, so a case that passes there must pass here. The extras are what the Python
runner adds: the whole-run advisory lock, and the ledger bytes the Bun runner wrote.
"""

import asyncio
import re
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, LiteralString, cast

import psycopg
import pytest
from psycopg import errors as pg_errors
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from foodable_api.core.db import Pool, Pools
from foodable_api.migrate import runner
from foodable_api.migrate.errors import MigrationError
from foodable_api.migrate.files import (
    bootstrap_path,
    list_migration_files,
    migrations_dir,
)
from foodable_api.migrate.runner import (
    LOCK_KEY,
    list_migrations,
    migrate,
    with_client_keepalives,
)
from tests.migrate.conftest import (
    create_database,
    drop_database,
    execute,
    rows,
    scalar,
)
from tests.support.pg import APP_ROLE, TempPostgres, find_pg_bin, temp_postgres

LEDGER = "select version, name, statements from foodable_migrations.schema_migrations"
ROLES = (
    "select coalesce(string_agg(rolname, ',' order by rolname), '') from pg_roles "
    "where rolname in ('anon', 'authenticated', 'service_role')"
)
# The advisory lock this session holds on the migration key (see LOCK_KEY).
HOLDS_THE_LOCK = (
    "exists (select 1 from pg_locks where locktype = 'advisory' and granted "
    "and pid = pg_backend_pid() "
    "and ((classid::bigint << 32) | objid::bigint) = hashtextextended('foodable:migrate', 0))"
)


def write(folder: Path, name: str, text: str) -> None:
    (folder / f"{name}.sql").write_text(text, encoding="utf-8", newline="")


async def until(check: Callable[[], bool], what: str, limit_s: float = 15) -> None:
    deadline = time.monotonic() + limit_s
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.05)


# ---- the real migrations --------------------------------------------------------


async def test_a_fresh_database_applies_every_migration_file(
    migrated_url: str,
) -> None:
    files = list_migration_files()
    recorded = rows(migrated_url, f"{LEDGER} order by version")
    assert [(r[0], r[1]) for r in recorded] == [(f.version, f.name) for f in files]


async def test_a_second_run_applies_nothing(migrated_url: str) -> None:
    pools = await Pools.open(migrated_url, None)
    try:
        assert await migrate(pools.owner) == []
        listing = await list_migrations(pools.owner)
    finally:
        await pools.close()
    assert listing.pending == []
    assert listing.applied == [f.label for f in list_migration_files()]


async def test_bootstrap_is_idempotent_after_migrations(migrated_url: str) -> None:
    bootstrap = bootstrap_path().read_text(encoding="utf-8")
    uid = "select pg_get_functiondef('auth.uid()'::regprocedure)"
    roles_before, uid_before = scalar(migrated_url, ROLES), scalar(migrated_url, uid)
    execute(migrated_url, bootstrap)
    assert scalar(migrated_url, ROLES) == roles_before
    assert scalar(migrated_url, uid) == uid_before


async def test_bootstrap_creates_the_supabase_roles_a_new_cluster_has_none_of() -> None:
    # Roles are cluster-wide, so only a cluster of its own shows bootstrap creating
    # them, the way a first deploy does.
    pg_bin = find_pg_bin()
    assert pg_bin is not None
    with temp_postgres(pg_bin) as cluster:
        url = cluster.owner_url
        assert scalar(url, ROLES) == ""
        pools = await Pools.open(url, None)
        try:
            applied = await migrate(pools.owner)
        finally:
            await pools.close()
        assert len(applied) == len(list_migration_files())
        assert scalar(url, ROLES) == "anon,authenticated,service_role"


# ---- failure and refusal --------------------------------------------------------


async def test_a_failing_migration_leaves_earlier_files_recorded_and_rolls_back(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_ok", "select 1;")
    write(
        migrations,
        "20260101130000_bad",
        "create table public.should_roll_back (id int);\n"
        "select * from table_does_not_exist;",
    )
    with pytest.raises(MigrationError, match="20260101130000_bad"):
        await migrate(pool, directory=migrations)
    assert [r[0] for r in rows(empty_url, LEDGER)] == ["20260101120000"]
    assert scalar(empty_url, "select to_regclass('public.should_roll_back') is null")


async def test_a_file_failing_after_the_batch_columns_keeps_them_and_rolls_itself_back(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    # The real file that adds meals.log_batch_id, on stand-in tables, then a file that
    # fails: the deploy stops with the columns recorded and the failing file's own
    # change undone. Running the same file again changes nothing.
    batch = next(
        f for f in list_migration_files() if f.name == "add_meals_log_batch_id"
    )
    write(
        migrations,
        "20260101120000_stand_ins",
        "create table public.meals (id uuid primary key, user_id uuid);\n"
        "create table public.meal_items (id uuid primary key);",
    )
    write(migrations, "20260101130000_batch_columns", batch.text())
    write(
        migrations,
        "20260101140000_bad",
        "create table public.should_roll_back (id int);\n"
        "select * from table_does_not_exist;",
    )
    with pytest.raises(MigrationError, match="20260101140000_bad"):
        await migrate(pool, directory=migrations)
    assert [r[0] for r in rows(empty_url, LEDGER)] == [
        "20260101120000",
        "20260101130000",
    ]
    columns = (
        "select table_name || '.' || column_name || ':' || data_type "
        "from information_schema.columns where table_schema = 'public' "
        "and column_name in ('log_batch_id', 'recipe_version') order by 1"
    )
    assert [r[0] for r in rows(empty_url, columns)] == [
        "meal_items.recipe_version:text",
        "meals.log_batch_id:uuid",
    ]
    assert scalar(empty_url, "select to_regclass('public.should_roll_back') is null")
    execute(empty_url, batch.text())
    assert [r[0] for r in rows(empty_url, columns)] == [
        "meal_items.recipe_version:text",
        "meals.log_batch_id:uuid",
    ]


async def test_the_ledger_row_is_inside_the_files_transaction(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    # The file writes the ledger row itself, so the runner's own insert collides with
    # it: the whole file, table included, must roll back, not just the insert.
    write(
        migrations,
        "20260101120000_collides",
        "create table public.inside_tx (id int);\n"
        "insert into foodable_migrations.schema_migrations (version, name)"
        " values ('20260101120000', 'collides');",
    )
    with pytest.raises(MigrationError, match="20260101120000_collides"):
        await migrate(pool, directory=migrations)
    assert rows(empty_url, LEDGER) == []
    assert scalar(empty_url, "select to_regclass('public.inside_tx') is null")


async def test_a_recorded_version_with_no_file_refuses_to_run(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_first", "create table public.first_t(id int);")
    await migrate(pool, directory=migrations)
    execute(
        empty_url,
        "insert into foodable_migrations.schema_migrations "
        "(version, name, statements) values ('20990101120000', 'ghost', array['select 1'])",
    )
    write(migrations, "20260101130000_second", "create table public.second_t(id int);")
    expected = (
        "Migration history diverged: recorded version 20990101120000 "
        "has no file on disk"
    )
    with pytest.raises(MigrationError) as applying:
        await migrate(pool, directory=migrations)
    assert str(applying.value) == expected
    with pytest.raises(MigrationError) as listing:
        await list_migrations(pool, directory=migrations)
    assert str(listing.value) == expected
    # Nothing was applied on the way to the refusal.
    assert scalar(empty_url, "select to_regclass('public.second_t') is null")
    assert [r[0] for r in rows(empty_url, LEDGER + " order by version")] == [
        "20260101120000",
        "20990101120000",
    ]


async def test_listing_changes_nothing_on_an_empty_database(
    pool: Pool, empty_url: str
) -> None:
    listing = await list_migrations(pool)
    assert listing.applied == []
    assert len(listing.pending) == len(list_migration_files())
    schemas = scalar(
        empty_url,
        "select count(*) from information_schema.schemata "
        "where schema_name in ('foodable_migrations', 'auth')",
    )
    assert schemas == 0


async def test_a_legacy_supabase_history_is_renamed_not_replayed(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(
        migrations, "20260101120000_first", "create table public.legacy_first(id int);"
    )
    write(
        migrations,
        "20260101130000_second",
        "create table public.legacy_second(id int);",
    )
    # A database the Supabase CLI migrated: the first file already ran and is
    # recorded under the old schema name.
    execute(
        empty_url,
        """
        create schema supabase_migrations;
        create table supabase_migrations.schema_migrations (
            version text primary key, statements text[], name text);
        insert into supabase_migrations.schema_migrations (version, name)
            values ('20260101120000', 'first');
        create table public.legacy_first(id int);
        """,
    )

    listing = await list_migrations(pool, directory=migrations)
    assert listing.applied == ["20260101120000_first"]
    assert listing.pending == ["20260101130000_second"]
    # Listing never renames.
    assert scalar(
        empty_url,
        "select to_regnamespace('supabase_migrations') is not null "
        "and to_regnamespace('foodable_migrations') is null",
    )

    lines: list[str] = []
    assert await migrate(pool, directory=migrations, log=lines.append) == [
        "20260101130000_second"
    ]
    assert "ok renamed supabase_migrations to foodable_migrations" in lines
    assert [r[0] for r in rows(empty_url, LEDGER + " order by version")] == [
        "20260101120000",
        "20260101130000",
    ]
    assert scalar(empty_url, "select to_regnamespace('supabase_migrations') is null")
    assert await migrate(pool, directory=migrations) == []


async def test_it_refuses_to_run_when_both_history_schemas_exist(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    execute(
        empty_url,
        "create schema supabase_migrations; create schema foodable_migrations;",
    )
    write(migrations, "20260101120000_ok", "select 1;")
    with pytest.raises(
        MigrationError, match="Both supabase_migrations and foodable_migrations exist"
    ):
        await migrate(pool, directory=migrations)


async def test_a_nested_transaction_is_rejected_before_anything_runs(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(
        migrations,
        "20260101120000_nested",
        "begin work;\ncreate table public.work_row(id int);\ncommit work;\n"
        "select * from missing_relation;",
    )
    with pytest.raises(MigrationError, match="nested transactions"):
        await migrate(pool, directory=migrations)
    assert scalar(
        empty_url,
        "select to_regclass('public.work_row') is null "
        "and to_regclass('foodable_migrations.schema_migrations') is null "
        "and to_regnamespace('auth') is null",
    )


async def test_two_pending_files_with_one_version_are_refused_before_anything_runs(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_good", "create table public.good_first(id int);")
    write(
        migrations,
        "29990101000000_create_qa_one",
        "create table public.qa_one (id int);",
    )
    write(
        migrations,
        "29990101000000_create_qa_two",
        "create table if not exists public.qa_two (id int);",
    )
    with pytest.raises(MigrationError) as raised:
        await migrate(pool, directory=migrations)
    message = str(raised.value)
    assert "29990101000000_create_qa_one.sql" in message
    assert "29990101000000_create_qa_two.sql" in message
    # Nothing ran: no earlier file, no bootstrap, no ledger, and listing refuses too.
    assert scalar(
        empty_url,
        "select to_regclass('public.good_first') is null "
        "and to_regclass('public.qa_one') is null "
        "and to_regclass('public.qa_two') is null "
        "and to_regclass('foodable_migrations.schema_migrations') is null "
        "and to_regnamespace('auth') is null",
    )
    with pytest.raises(MigrationError, match="share version 29990101000000"):
        await list_migrations(pool, migrations)


async def test_a_bad_pending_file_is_rejected_before_any_earlier_one_applies(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_good", "create table public.good_first(id int);")
    write(
        migrations,
        "20260101120100_bad",
        "create table public.bad_second(id int); commit;",
    )
    with pytest.raises(MigrationError, match="nested transactions"):
        await migrate(pool, directory=migrations)
    assert scalar(empty_url, "select to_regclass('public.good_first') is null")


async def test_begin_and_end_inside_a_dollar_quoted_function_body_are_allowed(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(
        migrations,
        "20260101120000_fn",
        "create or replace function public.tx_guard_probe()\nreturns int\n"
        "language plpgsql\nas $$\nbegin\n  return 1;\nend;\n$$;",
    )
    await migrate(pool, directory=migrations)
    assert [r[0] for r in rows(empty_url, LEDGER)] == ["20260101120000"]
    assert scalar(
        empty_url, "select to_regprocedure('public.tx_guard_probe()') is not null"
    )


# ---- the connection the caller gets back ----------------------------------------

CLEAN = {"search_path": '"$user", public', "row_security": "on"}


async def settings_of_the_next_connection(pool: Pool) -> dict[str, str]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "select current_setting('search_path') as search_path, "
            "current_setting('row_security') as row_security, "
            "(select count(*) from pg_locks where locktype = 'advisory' "
            " and pid = pg_backend_pid())::text as locks"
        )
        row = await cur.fetchone()
    assert row is not None
    return {
        "search_path": row["search_path"],
        "row_security": row["row_security"],
        "locks": row["locks"],
    }


async def test_a_run_does_not_leak_session_state_to_the_pool(
    pool: Pool, migrations: Path
) -> None:
    # Session-level settings, like the pg_dump preamble: they outlive the file's
    # commit, so only a discard at the end clears them.
    write(
        migrations,
        "20260101120000_session",
        "select set_config('search_path', '', false); set row_security = off;",
    )
    await migrate(pool, directory=migrations)
    after = await settings_of_the_next_connection(pool)
    assert after == {**CLEAN, "locks": "0"}


async def test_a_failing_run_still_leaves_the_pool_connection_clean(
    pool: Pool, migrations: Path
) -> None:
    write(
        migrations,
        "20260101120000_ok",
        "select set_config('search_path', '', false); set row_security = off;",
    )
    write(
        migrations,
        "20260101130000_bad",
        "create table public.leak_probe (id int);\nselect * from table_does_not_exist;",
    )
    with pytest.raises(MigrationError, match="20260101130000_bad"):
        await migrate(pool, directory=migrations)
    after = await settings_of_the_next_connection(pool)
    assert after == {**CLEAN, "locks": "0"}


# ---- what the Python runner adds or must keep --------------------------------------


async def test_a_file_runs_as_one_simple_query_with_percent_and_dollar_text(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    # Several statements in one file only run as a simple query, and a ``%`` or ``$1``
    # inside a literal must not be read as a parameter marker.
    write(
        migrations,
        "20260101120000_simple",
        "create table public.simple_t (v text);\n"
        "insert into public.simple_t values ('100% %s %(x)s $1 {braces}');\n"
        "create index simple_i on public.simple_t (v) where v like 'a%';",
    )
    await migrate(pool, directory=migrations)
    assert (
        scalar(empty_url, "select v from public.simple_t")
        == "100% %s %(x)s $1 {braces}"
    )


async def test_the_ledger_holds_the_file_bytes(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    bodies = {
        "20260101120000_unix": "-- café ✓\ncreate table public.a_t(id int);\n",
        "20260101130000_dos": "create table public.b_t(id int);\r\n-- end\r\n",
        "20260101140000_bare": "select 1",
    }
    for name, body in bodies.items():
        (migrations / f"{name}.sql").write_bytes(body.encode("utf-8"))
    await migrate(pool, directory=migrations)
    recorded = {r[0]: (r[1], r[2]) for r in rows(empty_url, LEDGER)}
    assert recorded == {name[:14]: (name[15:], [body]) for name, body in bodies.items()}


async def test_the_run_holds_the_advisory_lock_the_whole_time(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    check = (
        "do $$ begin if not " + HOLDS_THE_LOCK + " then "
        "raise exception 'the migrate lock is not held'; end if; end $$;"
    )
    write(migrations, "20260101120000_first", check)
    write(migrations, "20260101130000_second", check)
    await migrate(pool, directory=migrations)
    assert [r[0] for r in rows(empty_url, LEDGER + " order by version")] == [
        "20260101120000",
        "20260101130000",
    ]
    # And it is gone afterwards: a held lock would block the next deploy.
    assert (
        scalar(empty_url, "select count(*) from pg_locks where locktype = 'advisory'")
        == 0
    )


def test_the_lock_key_is_the_one_the_plan_names() -> None:
    assert LOCK_KEY == "foodable:migrate"


async def test_a_held_lock_gates_everything_including_bootstrap_and_the_ledger(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_first", "create table public.gated_t(id int);")
    lines: list[str] = []
    other = await psycopg.AsyncConnection.connect(empty_url, autocommit=True)
    try:
        await other.execute(
            "select pg_advisory_lock(hashtextextended('foodable:migrate', 0))"
        )
        task = asyncio.create_task(
            migrate(pool, directory=migrations, log=lines.append)
        )
        await until(lambda: any("waiting" in line for line in lines), "the wait line")
        await asyncio.sleep(0.3)
        assert not task.done()
        # Nothing at all happened: no bootstrap, no ledger, no rename.
        assert scalar(
            empty_url,
            "select to_regnamespace('auth') is null "
            "and to_regnamespace('foodable_migrations') is null",
        )
        listing = await asyncio.wait_for(list_migrations(pool, directory=migrations), 5)
        assert listing.pending == ["20260101120000_first"]
        await other.execute(
            "select pg_advisory_unlock(hashtextextended('foodable:migrate', 0))"
        )
        assert await asyncio.wait_for(task, 30) == ["20260101120000_first"]
    finally:
        await other.close()


async def drain(tasks: list[asyncio.Task[list[str]]]) -> list[list[str]]:
    return [await t for t in tasks]


async def test_two_runners_race_one_waits_and_one_applies(
    pg: TempPostgres, empty_url: str, migrations: Path
) -> None:
    # Not idempotent on purpose: a second apply would fail on the existing table.
    write(
        migrations,
        "20260101120000_race",
        "create table public.race_probe (id int);\nselect pg_sleep(1.5);",
    )
    lines_a: list[str] = []
    lines_b: list[str] = []
    pools_a = await Pools.open(empty_url, None)
    pools_b = await Pools.open(empty_url, None)
    try:
        first = asyncio.create_task(
            migrate(pools_a.owner, directory=migrations, log=lines_a.append)
        )
        await until(
            lambda: bool(
                scalar(
                    empty_url,
                    "select count(*) from pg_locks where locktype = 'advisory' and granted",
                )
            ),
            "the first runner to take the lock",
        )
        second = asyncio.create_task(
            migrate(pools_b.owner, directory=migrations, log=lines_b.append)
        )
        await until(
            lambda: (
                scalar(
                    empty_url,
                    "select count(*) from pg_locks where locktype = 'advisory' and not granted",
                )
                == 1
            ),
            "the second runner to queue on the lock",
        )
        assert not first.done()
        assert not second.done()
        applied_first, applied_second = await drain([first, second])
    finally:
        await pools_a.close()
        await pools_b.close()
    assert applied_first == ["20260101120000_race"]
    assert applied_second == []
    assert not any("waiting" in line for line in lines_a)
    assert any("waiting" in line for line in lines_b)
    assert (
        scalar(empty_url, "select count(*) from foodable_migrations.schema_migrations")
        == 1
    )


async def test_many_runners_from_a_cold_start_apply_each_file_once(
    empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_a", "create table public.cold_a (id int);")
    write(migrations, "20260101130000_b", "create table public.cold_b (id int);")
    all_pools = [await Pools.open(empty_url, None) for _ in range(4)]
    try:
        results = await asyncio.gather(
            *(migrate(p.owner, directory=migrations) for p in all_pools)
        )
    finally:
        for p in all_pools:
            await p.close()
    assert sorted(len(r) for r in results) == [0, 0, 0, 2]
    assert (
        scalar(empty_url, "select count(*) from foodable_migrations.schema_migrations")
        == 2
    )


# ---- The rollback path ------------------------------------------------------------

IDEMPOTENT_A = (
    "create table if not exists public.rerun_a (id int primary key);\n"
    "alter table public.rerun_a enable row level security;\n"
    "do $$ begin\n"
    "  if not exists (select 1 from pg_policies where tablename = 'rerun_a'"
    " and policyname = 'rerun_a_all') then\n"
    "    create policy rerun_a_all on public.rerun_a using (true);\n"
    "  end if;\nend $$;\n"
    "grant select on public.rerun_a to service_role;"
)
IDEMPOTENT_B = (
    "create table if not exists public.rerun_b (id int primary key, a int);\n"
    "grant select on public.rerun_b to service_role;"
)


async def test_after_dropping_two_ledger_rows_a_re_run_re_applies_them_cleanly(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_base", "create table public.base_t (id int);")
    write(migrations, "20260101130000_create_rerun_a", IDEMPOTENT_A)
    write(migrations, "20260101140000_create_rerun_b", IDEMPOTENT_B)
    await migrate(pool, directory=migrations)
    execute(empty_url, "insert into public.rerun_a values (1)")
    execute(
        empty_url,
        "delete from foodable_migrations.schema_migrations "
        "where version in ('20260101130000', '20260101140000')",
    )
    listing = await list_migrations(pool, directory=migrations)
    assert listing.pending == [
        "20260101130000_create_rerun_a",
        "20260101140000_create_rerun_b",
    ]
    assert await migrate(pool, directory=migrations) == listing.pending
    assert [r[0] for r in rows(empty_url, LEDGER + " order by version")] == [
        "20260101120000",
        "20260101130000",
        "20260101140000",
    ]
    # The re-run kept the data, and made neither a second policy nor a second table.
    assert scalar(empty_url, "select count(*) from public.rerun_a") == 1
    assert (
        scalar(
            empty_url, "select count(*) from pg_policies where tablename = 'rerun_a'"
        )
        == 1
    )


# ---- keepalives: a runner that vanished must not hold the lock for hours -----------

# macOS has no TCP_USER_TIMEOUT, so Postgres reports ``tcp_user_timeout`` as 0 there
# whatever the client asks for; Linux holds the 60000 ms the client sets.
USER_TIMEOUT = "0" if sys.platform == "darwin" else "60000"


SETTINGS_FILE = (
    "create table public.keepalive_probe as select "
    "current_setting('tcp_keepalives_idle') as idle, "
    "current_setting('tcp_keepalives_interval') as every, "
    "current_setting('tcp_keepalives_count') as count, "
    "current_setting('tcp_user_timeout') as user_timeout, "
    "current_setting('client_connection_check_interval') as check_every;"
)


async def test_the_run_asks_the_server_to_probe_its_client(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_probe", SETTINGS_FILE)
    await migrate(pool, directory=migrations)
    # tcp_user_timeout is 60000 ms, client_connection_check_interval 2000 ms.
    assert rows(
        empty_url,
        "select idle, every, count, user_timeout, check_every"
        " from public.keepalive_probe",
    ) == [("30", "10", "3", USER_TIMEOUT, "2s")]


async def test_a_setting_the_server_refuses_is_logged_and_the_rest_still_apply(
    pool: Pool,
    empty_url: str,
    migrations: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A server without tcp_user_timeout (before PG 12) refuses it the same way.
    monkeypatch.setattr(
        runner,
        "SERVER_KEEPALIVES",
        (("tcp_no_such_setting", "1"), *runner.SERVER_KEEPALIVES),
    )
    write(migrations, "20260101120000_probe", SETTINGS_FILE)
    with caplog.at_level("WARNING", logger="foodable.migrate"):
        assert await migrate(pool, directory=migrations) == ["20260101120000_probe"]
    assert "tcp_no_such_setting" in caplog.text
    assert rows(
        empty_url, "select idle, every, count, user_timeout from public.keepalive_probe"
    ) == [("30", "10", "3", USER_TIMEOUT)]


async def test_a_run_does_not_leave_the_keepalives_on_the_pool_connection(
    pool: Pool, empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_probe", SETTINGS_FILE)
    await migrate(pool, directory=migrations)
    async with pool.connection() as conn:
        cur = await conn.execute("select current_setting('tcp_keepalives_idle') as v")
        row = await cur.fetchone()
    assert row is not None
    # What a brand new session gets (the server's default), not the runner's 30.
    assert row["v"] == scalar(
        empty_url, "select current_setting('tcp_keepalives_idle')"
    )
    assert row["v"] != "30"


def test_the_client_side_keepalives_are_added_to_the_url() -> None:
    info = conninfo_to_dict(with_client_keepalives("postgres://u:p%40ss@h:5433/db"))
    assert info["keepalives"] == "1"
    assert info["keepalives_idle"] == "30"
    assert info["keepalives_interval"] == "10"
    assert info["keepalives_count"] == "3"
    # The rest of the URL survives, the password with its special character.
    assert (info["user"], info["password"], info["host"], info["port"]) == (
        "u",
        "p@ss",
        "h",
        "5433",
    )
    assert info["dbname"] == "db"


def test_keepalives_the_url_already_sets_are_kept() -> None:
    info = conninfo_to_dict(
        with_client_keepalives("postgres://u@h/db?keepalives_idle=5&sslmode=require")
    )
    assert info["keepalives_idle"] == "5"
    assert info["keepalives_interval"] == "10"
    assert info["sslmode"] == "require"


# ---- 20261213120000_drop_recipe_plans.sql ------------------------------------------
#
# The week plan's tables go, with the plans and repeats they still hold, and the
# week-plan notifications go first. Every case runs on a database at the state the
# release before this one left: every earlier migration applied, then a household with
# a plan, a repeat, stored ``week_plan_changes`` notifications and preferences, and a
# grocery line the plan added.

DROP_FILE = "drop_recipe_plans"
DROP_LEDGER = "select version from foodable_migrations.schema_migrations order by 1"

SEED = """
insert into public.users (id, email) values ('00000000-0000-4000-8000-0000000000b1', 'p@example.invalid');
insert into public.households (id, name) values ('00000000-0000-4000-8000-0000000000a1', 'Home');
insert into public.household_members (household_id, user_id, role, display_name)
    values ('00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000b1', 'owner', 'Pat');
insert into public.recipes (id, household_id, creator_id, name, yield_portions, verification)
    values ('00000000-0000-4000-8000-0000000000c1', '00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000b1', 'Pilaf', 4, 'verified');
insert into public.recipe_plans (household_id, recipe_id, date, slot, created_by)
    values ('00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000c1', '2026-12-14', 'dinner', '00000000-0000-4000-8000-0000000000b1');
insert into public.plan_rules (household_id, recipe_id, meal, starts_on, rule, created_by)
    values ('00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000c1', 'dinner', '2026-12-14', 'weekly', '00000000-0000-4000-8000-0000000000b1');
insert into public.notifications
    (household_id, recipient_user_id, kind, bucket, source, notice_key)
    values
    ('00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000b1', 'week_plan_changes', 'household', 'event', 'event:plan-1'),
    ('00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000b1', 'week_plan_changes', 'household', 'event', 'event:plan-2'),
    ('00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000b1', 'recipe_changes', 'household', 'event', 'event:recipe-1');
insert into public.notification_prefs (household_id, user_id, kind, enabled)
    values
    ('00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000b1', 'week_plan_changes', true),
    ('00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000b1', 'recipe_changes', true);
insert into public.grocery_stores (id, household_id, name) values ('00000000-0000-4000-8000-0000000000d1', '00000000-0000-4000-8000-0000000000a1', 'Main');
insert into public.grocery_sections (id, household_id, store_id, name)
    values ('00000000-0000-4000-8000-0000000000d2', '00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000d1', 'Produce');
insert into public.foods (id, household_id, kind, name, normalized_name)
    values ('00000000-0000-4000-8000-0000000000e1', '00000000-0000-4000-8000-0000000000a1', 'food', 'Rice', 'rice');
insert into public.grocery_lines
    (household_id, store_id, section_id, kind, display_name, amount, unit, food_id, source)
    values ('00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000d1', '00000000-0000-4000-8000-0000000000d2', 'food', 'Rice', 1, 'kg', '00000000-0000-4000-8000-0000000000e1', 'plan');
"""


@pytest.fixture(scope="module")
async def before_the_drop(
    pg: TempPostgres, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[str]:
    """A database holding every migration but the drop, with plans and week-plan
    notifications in it (never connected to by a test: each makes its own copy)."""
    folder = tmp_path_factory.mktemp("before_the_drop")
    for file in list_migration_files():
        if file.name != DROP_FILE:
            (folder / f"{file.label}.sql").write_text(
                file.text(), encoding="utf-8", newline=""
            )
    name = create_database(pg)
    pools = await Pools.open(pg.url_for("postgres", name), None)
    try:
        await migrate(pools.owner, directory=folder)
    finally:
        await pools.close()
    execute(pg.url_for("postgres", name), SEED)
    try:
        yield name
    finally:
        drop_database(pg, name)


@pytest.fixture
def plans_url(pg: TempPostgres, before_the_drop: str) -> Iterator[str]:
    name = create_database(pg, template=before_the_drop)
    try:
        yield pg.url_for("postgres", name)
    finally:
        drop_database(pg, name)


def drop_file_text() -> str:
    return next(f for f in list_migration_files() if f.name == DROP_FILE).text()


async def run(url: str, directory: Path | None = None) -> list[str]:
    pools = await Pools.open(url, None)
    try:
        return await migrate(pools.owner, directory=directory)
    finally:
        await pools.close()


KINDS = "select kind, count(*) from public.notifications group by 1 order by 1"
PREFS = "select kind from public.notification_prefs order by 1"


async def test_the_drop_takes_the_plan_tables_and_the_week_plan_notifications_only(
    plans_url: str,
) -> None:
    assert scalar(plans_url, "select count(*) from public.recipe_plans") == 1
    assert scalar(plans_url, "select count(*) from public.plan_rules") == 1
    assert rows(plans_url, KINDS) == [("recipe_changes", 1), ("week_plan_changes", 2)]
    assert [r[0] for r in rows(plans_url, PREFS)] == [
        "recipe_changes",
        "week_plan_changes",
    ]

    applied = await run(plans_url)

    assert [label.split("_", 1)[1] for label in applied] == [DROP_FILE]
    # The two tables are gone, with their plans and repeats.
    assert scalar(plans_url, "select to_regclass('public.recipe_plans') is null")
    assert scalar(plans_url, "select to_regclass('public.plan_rules') is null")
    # Only the week-plan kind left the notifications and preferences.
    assert rows(plans_url, KINDS) == [("recipe_changes", 1)]
    assert [r[0] for r in rows(plans_url, PREFS)] == ["recipe_changes"]
    # A grocery line the plan added keeps its source, and the source still admits it.
    assert rows(plans_url, "select display_name, source from public.grocery_lines") == [
        ("Rice", "plan")
    ]
    execute(
        plans_url,
        "insert into public.grocery_lines (household_id, store_id, section_id, kind, "
        "display_name, amount, unit, food_id, source) select household_id, store_id, "
        "section_id, kind, 'Beans', amount, unit, food_id, source "
        "from public.grocery_lines",
    )
    assert scalar(plans_url, "select count(*) from public.grocery_lines") == 2
    # A second run finds nothing to do.
    assert await run(plans_url) == []


async def test_a_drop_that_fails_stops_the_deploy_and_changes_nothing(
    plans_url: str,
) -> None:
    # Something that depends on a plan table (a view, here) makes the plain drop
    # refuse. The file is one transaction, so the notifications it deleted first come
    # back with the tables, and the ledger does not record it.
    execute(
        plans_url,
        "create view public.zz_plan_dates as select date from public.recipe_plans",
    )
    ledger_before = rows(plans_url, DROP_LEDGER)

    with pytest.raises(MigrationError, match=f"_{DROP_FILE}"):
        await run(plans_url)

    assert rows(plans_url, DROP_LEDGER) == ledger_before
    assert scalar(plans_url, "select count(*) from public.recipe_plans") == 1
    assert scalar(plans_url, "select count(*) from public.plan_rules") == 1
    assert rows(plans_url, KINDS) == [("recipe_changes", 1), ("week_plan_changes", 2)]
    assert [r[0] for r in rows(plans_url, PREFS)] == [
        "recipe_changes",
        "week_plan_changes",
    ]


# ---- the forms the file may hold -------------------------------------------------

# The contract step holds exactly these statements, in this order: the notification
# deletes (each with a WHERE), then the two drops (each marked, none cascading).
DELETE_FORM = re.compile(
    r"delete\s+from\s+public\.(notifications|notification_prefs)"
    r"\s+where\s+kind\s*=\s*'week_plan_changes'",
    re.IGNORECASE,
)
DROP_FORM = re.compile(
    r"drop\s+table\s+(?:if\s+exists\s+)?public\.(plan_rules|recipe_plans)",
    re.IGNORECASE,
)
MARKER = re.compile(r"--[ \t]*foodable:contract[ \t]+\S")


def judge(text: str) -> list[str]:
    """What is wrong with a contract file, in words (empty when it holds only the
    listed forms): its statements, each one's marker line and their order."""
    problems: list[str] = []
    lines = text.splitlines()
    statements: list[tuple[int, str]] = []
    pending: list[str] = []
    start = 0
    for number, line in enumerate(lines):
        code = line.split("--", 1)[0]
        if code.strip() and not pending:
            start = number
        if code.strip():
            pending.append(code.strip())
        if code.rstrip().endswith(";"):
            statements.append((start, " ".join(pending).rstrip(";")))
            pending = []
    seen_drop = False
    for start, statement in statements:
        if DELETE_FORM.fullmatch(statement):
            if seen_drop:
                problems.append(f"delete after a drop: {statement}")
        elif DROP_FORM.fullmatch(statement):
            seen_drop = True
            if not MARKER.search(lines[start - 1] if start else ""):
                problems.append(f"drop without its marker line: {statement}")
        else:
            problems.append(f"a form the file may not hold: {statement}")
    deleted = [s for _, s in statements if DELETE_FORM.fullmatch(s)]
    dropped = [s for _, s in statements if DROP_FORM.fullmatch(s)]
    if len(deleted) != 2:
        problems.append("it deletes from both notification tables, once each")
    if len(dropped) != 2:
        problems.append("it drops both plan tables, once each")
    return problems


DELETES = (
    "delete from public.notifications where kind = 'week_plan_changes';\n"
    "delete from public.notification_prefs where kind = 'week_plan_changes';\n"
)
DROPS = (
    "-- foodable:contract retired\ndrop table if exists public.plan_rules;\n"
    "-- foodable:contract retired\ndrop table if exists public.recipe_plans;\n"
)
GOOD = DELETES + DROPS


@pytest.mark.parametrize(
    ("label", "text", "expected"),
    [
        pytest.param("the file as written", drop_file_text(), "", id="real-file"),
        pytest.param("a minimal good file", GOOD, "", id="good"),
        pytest.param(
            "other case and spacing, no if exists",
            GOOD.replace("drop table if exists", "DROP   TABLE").replace(
                "delete from", "DELETE FROM"
            ),
            "",
            id="equivalent-spelling",
        ),
        pytest.param(
            "a drop without its marker",
            GOOD.replace("-- foodable:contract retired\n", "", 1),
            "drop without its marker line",
            id="no-marker",
        ),
        pytest.param(
            "a marker with no reason",
            GOOD.replace("foodable:contract retired", "foodable:contract"),
            "drop without its marker line",
            id="empty-reason",
        ),
        pytest.param(
            "a cascading drop",
            GOOD.replace("plan_rules;", "plan_rules cascade;"),
            "a form the file may not hold",
            id="cascade",
        ),
        pytest.param(
            "a delete with no where",
            GOOD.replace(" where kind = 'week_plan_changes'", "", 1),
            "a form the file may not hold",
            id="delete-without-where",
        ),
        pytest.param(
            "a delete of another kind",
            GOOD.replace("'week_plan_changes'", "'recipe_changes'", 1),
            "a form the file may not hold",
            id="other-kind",
        ),
        pytest.param(
            "a backfill beside the drop",
            GOOD + "update public.grocery_lines set source = 'manual';\n",  # noqa: S608 - text the guard must refuse, never run
            "a form the file may not hold",
            id="backfill",
        ),
        pytest.param(
            "a delete after a drop",
            DROPS + DELETES,
            "delete after a drop",
            id="late-delete",
        ),
        pytest.param(
            "a third table",
            GOOD + "-- foodable:contract more\ndrop table if exists public.meals;\n",
            "a form the file may not hold",
            id="third-table",
        ),
    ],
)
def test_the_contract_file_holds_only_the_listed_forms(
    label: str, text: str, expected: str
) -> None:
    problems = judge(text)
    if expected:
        assert any(expected in p for p in problems), (label, problems)
    else:
        assert problems == [], label


# ---- the migration that gives the Open Food Facts copy its concepts ----------------

CONCEPTS_FILE = "add_off_concepts"
CONCEPTS_SEED = """
insert into public.off_products (code, product, last_modified_t)
    values ('0012345678905', '{"product_name": "Rolled oats"}', 10);
insert into public.off_sync_state (id, region, ready, row_count)
    values (1, 'us', true, 1);
"""


@pytest.fixture(scope="module")
async def before_the_concepts(
    pg: TempPostgres, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[str]:
    """A database holding every migration but this one, with a product in the copy
    (never connected to by a test: each makes its own copy)."""
    folder = tmp_path_factory.mktemp("before_the_concepts")
    for file in list_migration_files():
        if file.name != CONCEPTS_FILE:
            (folder / f"{file.label}.sql").write_text(
                file.text(), encoding="utf-8", newline=""
            )
    name = create_database(pg)
    pools = await Pools.open(pg.url_for("postgres", name), None)
    try:
        await migrate(pools.owner, directory=folder)
    finally:
        await pools.close()
    execute(pg.url_for("postgres", name), CONCEPTS_SEED)
    try:
        yield name
    finally:
        drop_database(pg, name)


@pytest.fixture
def concepts_url(pg: TempPostgres, before_the_concepts: str) -> Iterator[str]:
    name = create_database(pg, template=before_the_concepts)
    try:
        yield pg.url_for("postgres", name)
    finally:
        drop_database(pg, name)


def concepts_file_text() -> str:
    return next(f for f in list_migration_files() if f.name == CONCEPTS_FILE).text()


def as_app(url: str) -> str:
    return url.replace("postgres@", f"{APP_ROLE}@", 1)


CONCEPTS_COLUMNS = (
    "select column_name, data_type, is_nullable, column_default "
    "from information_schema.columns where table_schema = 'public' "
    "and table_name = %s order by ordinal_position"
)


def column_rows(url: str, table: str) -> list[tuple[object, ...]]:
    with psycopg.connect(url, autocommit=True) as conn:
        return conn.execute(CONCEPTS_COLUMNS, (table,)).fetchall()  # pyright: ignore[reportArgumentType]


async def test_the_migration_adds_columns_a_table_and_indexes_and_keeps_every_row(
    concepts_url: str,
) -> None:
    assert scalar(concepts_url, "select to_regclass('public.off_concepts') is null")

    applied = await run(concepts_url)

    assert [label.split("_", 1)[1] for label in applied] == [CONCEPTS_FILE]
    # The taxonomy table: the id, its English name, the two folded keys and the parents.
    assert column_rows(concepts_url, "off_concepts") == [
        ("id", "text", "NO", None),
        ("name_en", "text", "YES", None),
        ("folded", "text", "NO", None),
        ("folded_slug", "text", "NO", None),
        ("parents", "ARRAY", "NO", "'{}'::text[]"),
    ]
    assert scalar(
        concepts_url,
        "select pg_get_constraintdef(oid) from pg_constraint "
        "where conrelid = 'public.off_concepts'::regclass and contype = 'p'",
    ) == ("PRIMARY KEY (id)")
    # A product's concept and the sync's kept version, with the rows already there.
    assert [
        r for r in column_rows(concepts_url, "off_products") if r[0] == "concept"
    ] == [("concept", "text", "YES", None)]
    assert [
        r for r in column_rows(concepts_url, "off_sync_state") if r[0] == "kept_version"
    ] == [("kept_version", "integer", "NO", "0")]
    assert rows(concepts_url, "select code, concept from public.off_products") == [
        ("0012345678905", None)
    ]
    assert scalar(concepts_url, "select kept_version from public.off_sync_state") == 0
    # One index on each of the lookups the name match and the concept routes make.
    indexes = {
        r[0]
        for r in rows(
            concepts_url,
            "select indexname from pg_indexes where schemaname = 'public' "
            "and tablename in ('off_concepts', 'off_products')",
        )
    }
    assert {
        "off_concepts_folded_idx",
        "off_concepts_folded_slug_idx",
        "off_products_concept_idx",
    } <= indexes
    # Row level security is on, and the sync's role may write the table.
    assert scalar(
        concepts_url,
        "select relrowsecurity from pg_class where oid = 'public.off_concepts'::regclass",
    )
    for privilege in ("select", "insert", "update", "delete"):
        assert scalar(
            concepts_url,
            "select has_table_privilege('service_role', 'public.off_concepts', "
            f"'{privilege}')",
        ), privilege
    # A second run finds nothing to do, and the file itself can be applied again.
    assert await run(concepts_url) == []
    execute(concepts_url, concepts_file_text())
    assert scalar(concepts_url, "select count(*) from public.off_products") == 1


async def test_a_person_reads_the_copy_and_its_taxonomy_but_writes_neither(
    concepts_url: str,
) -> None:
    await run(concepts_url)
    execute(
        concepts_url,
        "insert into public.off_concepts (id, name_en, folded, folded_slug) "
        "values ('en:oat', 'oat', 'oat', 'oat')",
    )
    with psycopg.connect(as_app(concepts_url), autocommit=True) as app:
        assert app.execute("select count(*) from public.off_concepts").fetchone() == (
            1,
        )
        assert app.execute("select count(*) from public.off_products").fetchone() == (
            1,
        )
        assert app.execute("select count(*) from public.off_sync_state").fetchone() == (
            0,
        )
        with pytest.raises(pg_errors.InsufficientPrivilege):
            app.execute(
                "insert into public.off_concepts (id, folded, folded_slug) "
                "values ('en:rye', 'rye', 'rye')"
            )
        with pytest.raises(pg_errors.InsufficientPrivilege):
            app.execute("insert into public.off_products values ('1', '{}', 1)")
        assert app.execute("update public.off_concepts set folded = 'x'").rowcount == 0
        assert app.execute("delete from public.off_products").rowcount == 0
    assert scalar(concepts_url, "select count(*) from public.off_products") == 1


async def test_a_failing_statement_stops_the_deploy_and_changes_nothing(
    concepts_url: str,
) -> None:
    # A table of that name already stands without the columns the file indexes. The
    # file is one transaction, so the columns it added first go with it, and the
    # ledger does not record it.
    execute(concepts_url, "create table public.off_concepts (id text primary key)")
    ledger_before = rows(concepts_url, DROP_LEDGER)

    with pytest.raises(MigrationError, match=f"_{CONCEPTS_FILE}"):
        await run(concepts_url)

    assert rows(concepts_url, DROP_LEDGER) == ledger_before
    assert column_rows(concepts_url, "off_concepts") == [("id", "text", "NO", None)]
    assert not [
        r for r in column_rows(concepts_url, "off_products") if r[0] == "concept"
    ]
    assert not [
        r for r in column_rows(concepts_url, "off_sync_state") if r[0] == "kept_version"
    ]
    assert scalar(concepts_url, "select count(*) from public.off_products") == 1


async def test_a_lookup_under_way_finishes_while_the_migration_waits(
    concepts_url: str,
) -> None:
    waiting = (
        "select count(*) from pg_locks where not granted and database = "
        "(select oid from pg_database where datname = current_database())"
    )
    # A lookup reads whether the copy is ready and then the product, in one
    # transaction. The migration must not hold the second table while it waits for
    # the first.
    with psycopg.connect(concepts_url) as lookup:
        lookup.execute("select ready from public.off_sync_state where id = 1")
        deploy = asyncio.create_task(run(concepts_url))
        await until(lambda: scalar(concepts_url, waiting) == 1, "the migration to wait")
        lookup.execute("set local lock_timeout = '2s'")
        found = lookup.execute("select code from public.off_products").fetchall()
        assert found == [("0012345678905",)]
    assert len(await deploy) == 1


# ---- the migrations that add the columns of the product model ------------------------

# One file per table the model adds columns to, in the order they apply: a file that
# locked a second table while it waited for the first could close a cycle with a
# request that takes the two the other way round.
MODEL_FILES = (
    "add_product_model_columns",
    "add_off_concepts_assigned_at",
    "add_meal_item_typed_totals",
    "add_recipe_ai_made",
    "add_profile_show_ai",
)
MODEL_TABLES = ("foods", "off_sync_state", "meal_items", "recipes", "profiles")
# The file that fills the columns of the first, after all five have applied.
BACKFILL_FILE = "backfill_product_model"
MODEL_TABLE_OF: dict[str, str] = dict(zip(MODEL_FILES, MODEL_TABLES, strict=True))
MODEL_LEDGER = "select version from foodable_migrations.schema_migrations order by 1"

MODEL_BASMATI = "00000000-0000-4000-8000-0000000000e2"
MODEL_OATS = "00000000-0000-4000-8000-0000000000e3"

MODEL_SEED = """
insert into public.users (id, email) values ('00000000-0000-4000-8000-0000000000b1', 'p@example.invalid');
insert into public.households (id, name) values ('00000000-0000-4000-8000-0000000000a1', 'Home');
insert into public.household_members (household_id, user_id, role, display_name)
    values ('00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000b1', 'owner', 'Pat');
insert into public.profiles (user_id) values ('00000000-0000-4000-8000-0000000000b1');
insert into public.foods (id, household_id, kind, name, normalized_name, calories)
    values ('00000000-0000-4000-8000-0000000000e1', '00000000-0000-4000-8000-0000000000a1', 'food', 'Rice', 'rice', 130),
           ('00000000-0000-4000-8000-0000000000e3', '00000000-0000-4000-8000-0000000000a1', 'food', 'Oats', 'oats', null);
insert into public.foods (id, household_id, kind, name, normalized_name, generic_food_id)
    values ('00000000-0000-4000-8000-0000000000e2', '00000000-0000-4000-8000-0000000000a1', 'food', 'Basmati', 'basmati', '00000000-0000-4000-8000-0000000000e1');
insert into public.recipes (id, household_id, creator_id, name, yield_portions, verification)
    values ('00000000-0000-4000-8000-0000000000c1', '00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000b1', 'Pilaf', 4, 'verified');
insert into public.meals (id, user_id, description)
    values ('00000000-0000-4000-8000-0000000000d1', '00000000-0000-4000-8000-0000000000b1', 'Lunch');
insert into public.meal_items (meal_id, user_id, household_id, food_id, label)
    values ('00000000-0000-4000-8000-0000000000d1', '00000000-0000-4000-8000-0000000000b1', '00000000-0000-4000-8000-0000000000a1', '00000000-0000-4000-8000-0000000000e1', 'Rice');
insert into public.off_products (code, product, last_modified_t)
    values ('0012345678905', '{"product_name": "Rolled oats"}', 10);
insert into public.off_sync_state (id, region, ready, row_count)
    values (1, 'us', true, 1);
"""

MODEL_NEW_COLUMNS = {
    "foods": [
        ("concept", "text", "YES", None),
        ("concept_source", "text", "YES", None),
        ("fallback_product_id", "uuid", "YES", None),
        ("fallback_off_code", "text", "YES", None),
        ("fallback_off", "jsonb", "YES", None),
        ("ai_made", "boolean", "NO", "false"),
        ("quick_logged", "boolean", "NO", "false"),
    ],
    "meal_items": [("typed_totals", "boolean", "NO", "false")],
    "recipes": [("ai_made", "boolean", "NO", "false")],
    "profiles": [("show_ai", "boolean", "NO", "false")],
    "off_sync_state": [
        ("concepts_assigned_at", "timestamp with time zone", "YES", None)
    ],
}
MODEL_COLUMNS_SQL = (
    "select column_name, data_type, is_nullable, column_default "
    "from information_schema.columns where table_schema = 'public' "
    "and table_name = %s order by ordinal_position"
)


def model_columns(url: str, table: str) -> list[tuple[object, ...]]:
    with psycopg.connect(url, autocommit=True) as conn:
        return conn.execute(MODEL_COLUMNS_SQL, (table,)).fetchall()  # pyright: ignore[reportArgumentType]


def model_new_columns(url: str, table: str) -> list[tuple[object, ...]]:
    wanted = {name for name, *_ in MODEL_NEW_COLUMNS[table]}
    return [row for row in model_columns(url, table) if row[0] in wanted]


async def model_run(url: str) -> list[str]:
    pools = await Pools.open(url, None)
    try:
        return await migrate(pools.owner)
    finally:
        await pools.close()


def model_file_text(name: str) -> str:
    return next(f for f in list_migration_files() if f.name == name).text()


def model_names(applied: list[str]) -> list[str]:
    return [label.split("_", 1)[1] for label in applied]


@pytest.fixture(scope="module")
async def before_the_model_columns(
    pg: TempPostgres, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[str]:
    """A database holding every migration but these, with a household's rows in it
    (never connected to by a test: each makes its own copy)."""
    folder: Path = tmp_path_factory.mktemp("before_the_model_columns")
    for file in list_migration_files():
        if file.name not in (*MODEL_FILES, BACKFILL_FILE):
            (folder / f"{file.label}.sql").write_text(
                file.text(), encoding="utf-8", newline=""
            )
    name = create_database(pg)
    pools = await Pools.open(pg.url_for("postgres", name), None)
    try:
        await migrate(pools.owner, directory=folder)
    finally:
        await pools.close()
    execute(pg.url_for("postgres", name), MODEL_SEED)
    try:
        yield name
    finally:
        drop_database(pg, name)


@pytest.fixture
def model_columns_url(pg: TempPostgres, before_the_model_columns: str) -> Iterator[str]:
    name = create_database(pg, template=before_the_model_columns)
    try:
        yield pg.url_for("postgres", name)
    finally:
        drop_database(pg, name)


async def test_the_files_add_every_column_and_keep_every_row_as_it_was(
    model_columns_url: str,
) -> None:
    before = {
        table: model_columns(model_columns_url, table) for table in MODEL_NEW_COLUMNS
    }
    for table in MODEL_NEW_COLUMNS:
        assert model_new_columns(model_columns_url, table) == [], table
    rows_before = rows(model_columns_url, "select * from public.foods order by id")

    applied = await model_run(model_columns_url)

    assert model_names(applied) == [*MODEL_FILES, BACKFILL_FILE]
    for table, wanted in MODEL_NEW_COLUMNS.items():
        assert model_new_columns(model_columns_url, table) == wanted, table
        # Additive only: every column that stood is still there, in its place.
        assert (
            model_columns(model_columns_url, table)[: len(before[table])]
            == before[table]
        )
    # Rows that stood read as they did: nothing is filled in, flags are off.
    after = rows(model_columns_url, "select * from public.foods order by id")
    assert [r[: len(rows_before[0])] for r in after] == rows_before
    assert (
        rows(
            model_columns_url,
            "select concept, concept_source, fallback_product_id, fallback_off_code, "
            "fallback_off, ai_made, quick_logged from public.foods",
        )
        == [(None, None, None, None, None, False, False)] * 3
    )
    assert rows(model_columns_url, "select typed_totals from public.meal_items") == [
        (False,)
    ]
    assert rows(model_columns_url, "select ai_made from public.recipes") == [(False,)]
    assert rows(model_columns_url, "select show_ai from public.profiles") == [(False,)]
    assert (
        scalar(
            model_columns_url, "select concepts_assigned_at from public.off_sync_state"
        )
        is None
    )
    assert scalar(model_columns_url, "select count(*) from public.off_products") == 1


@pytest.mark.parametrize("name", MODEL_FILES)
async def test_each_file_adds_the_columns_of_its_own_table_and_names_no_other(
    model_columns_url: str, name: str
) -> None:
    table = MODEL_TABLE_OF[name]
    text = model_file_text(name)
    code = "\n".join(line for line in text.splitlines() if not line.startswith("--"))
    assert set(re.findall(r"public\.(\w+)", code)) == {table}

    execute(model_columns_url, text)

    for other in MODEL_TABLES:
        found = model_new_columns(model_columns_url, other)
        assert found == (MODEL_NEW_COLUMNS[other] if other == table else []), other


async def test_the_indexes_hold_only_the_foods_that_have_the_column_set(
    model_columns_url: str,
) -> None:
    await model_run(model_columns_url)
    found = dict(
        rows(
            model_columns_url,
            "select indexname, indexdef from pg_indexes where schemaname = 'public' "
            "and tablename = 'foods' and indexname in ('foods_fallback_product_idx', "
            "'foods_fallback_off_code_idx', 'foods_concept_idx')",
        )
    )
    assert set(found) == {
        "foods_fallback_product_idx",
        "foods_fallback_off_code_idx",
        "foods_concept_idx",
    }
    assert "(household_id, fallback_product_id)" in found["foods_fallback_product_idx"]
    assert (
        "WHERE (fallback_product_id IS NOT NULL)" in found["foods_fallback_product_idx"]
    )
    assert "(household_id, fallback_off_code)" in found["foods_fallback_off_code_idx"]
    assert (
        "WHERE (fallback_off_code IS NOT NULL)" in found["foods_fallback_off_code_idx"]
    )
    assert "(household_id, concept)" in found["foods_concept_idx"]
    assert "WHERE (concept IS NOT NULL)" in found["foods_concept_idx"]


async def test_a_rerun_finds_nothing_to_do_and_every_file_applies_over_itself(
    model_columns_url: str,
) -> None:
    await model_run(model_columns_url)
    ledger = rows(model_columns_url, MODEL_LEDGER)
    assert await model_run(model_columns_url) == []
    for name in (*MODEL_FILES, BACKFILL_FILE):
        execute(model_columns_url, model_file_text(name))
    assert rows(model_columns_url, MODEL_LEDGER) == ledger
    for table, wanted in MODEL_NEW_COLUMNS.items():
        assert model_new_columns(model_columns_url, table) == wanted, table
    assert scalar(model_columns_url, "select count(*) from public.foods") == 3
    constraints = rows(
        model_columns_url,
        "select conname from pg_constraint where conrelid = 'public.foods'::regclass "
        "and conname in ('foods_concept_source_check', 'foods_fallback_one_source', "
        "'foods_fallback_off_pair') order by 1",
    )
    assert constraints == [
        ("foods_concept_source_check",),
        ("foods_fallback_off_pair",),
        ("foods_fallback_one_source",),
    ]


async def test_a_food_keeps_its_fallback_to_one_source_and_its_pair_together(
    model_columns_url: str,
) -> None:
    await model_run(model_columns_url)
    with psycopg.connect(model_columns_url, autocommit=True) as conn:
        for sets in (
            "fallback_product_id = %(product)s, fallback_off_code = '1', "
            "fallback_off = '{}'",
            "fallback_off_code = '1'",
            "fallback_off = '{}'",
            "concept_source = 'robot'",
        ):
            with pytest.raises(pg_errors.CheckViolation):
                conn.execute(
                    f"update public.foods set {sets} where id = %(food)s",  # noqa: S608 - fixed text
                    {"product": MODEL_BASMATI, "food": MODEL_OATS},
                )
        # What each allows: a product alone, an OFF product with its row, a concept
        # said by the name or by a person, and nothing at all.
        conn.execute(
            "update public.foods set fallback_product_id = %s where id = %s",
            (MODEL_BASMATI, MODEL_OATS),
        )
        conn.execute(
            "update public.foods set fallback_product_id = null, "
            "fallback_off_code = '0012345678905', fallback_off = '{}' where id = %s",
            (MODEL_OATS,),
        )
        for source in ("name", "person", None):
            conn.execute(
                "update public.foods set concept = 'en:oat', concept_source = %s "
                "where id = %s",
                (source, MODEL_OATS),
            )
        conn.execute(
            "update public.foods set fallback_off_code = null, fallback_off = null "
            "where id = %s",
            (MODEL_OATS,),
        )


async def test_a_fallback_product_that_goes_leaves_the_food_with_none(
    model_columns_url: str,
) -> None:
    await model_run(model_columns_url)
    execute(
        model_columns_url,
        "update public.foods set fallback_product_id = "
        "'00000000-0000-4000-8000-0000000000e2' "
        "where id = '00000000-0000-4000-8000-0000000000e3'",
    )
    # Never a row in another table to join: the food's own id is the only link.
    assert (
        scalar(
            model_columns_url,
            "select pg_get_constraintdef(oid) from pg_constraint "
            "where conrelid = 'public.foods'::regclass and contype = 'f' "
            "and conkey = (select array[attnum] from pg_attribute "
            "where attrelid = 'public.foods'::regclass and attname = 'fallback_product_id')",
        )
        == "FOREIGN KEY (fallback_product_id) REFERENCES foods(id) ON DELETE SET NULL"
    )
    execute(
        model_columns_url,
        "delete from public.foods where id = '00000000-0000-4000-8000-0000000000e2'",
    )
    assert (
        scalar(
            model_columns_url,
            "select fallback_product_id from public.foods "
            "where id = '00000000-0000-4000-8000-0000000000e3'",
        )
        is None
    )


async def test_a_failing_statement_in_the_foods_file_stops_the_deploy_and_changes_nothing(
    model_columns_url: str,
) -> None:
    # An index the file builds is refused after its columns and checks are in. The file
    # is one transaction, so they go with it, the ledger does not record it, and no
    # later file runs.
    execute(
        model_columns_url,
        "create function public.refuse_the_index() returns event_trigger "
        "language plpgsql as $$ begin raise exception 'no index today'; end $$; "
        "create event trigger refuse_the_index on ddl_command_end "
        "when tag in ('CREATE INDEX') execute function public.refuse_the_index()",
    )
    ledger = rows(model_columns_url, MODEL_LEDGER)

    with pytest.raises(MigrationError, match=f"_{MODEL_FILES[0]}"):
        await model_run(model_columns_url)

    assert rows(model_columns_url, MODEL_LEDGER) == ledger
    for table in MODEL_TABLES:
        assert model_new_columns(model_columns_url, table) == [], table
    assert not rows(
        model_columns_url,
        "select 1 from pg_constraint where conname in ('foods_fallback_one_source', "
        "'foods_fallback_off_pair', 'foods_concept_source_check')",
    )
    assert scalar(model_columns_url, "select count(*) from public.foods") == 3


async def test_a_failing_last_file_keeps_the_files_before_it_and_changes_nothing_more(
    model_columns_url: str,
) -> None:
    # Each file is its own transaction: the profiles file fails, the four before it
    # stay applied and recorded, and a re-run starts again at the one that failed.
    execute(
        model_columns_url,
        "drop table public.profiles cascade; "
        "create view public.profiles as select 1 as user_id",
    )
    ledger = rows(model_columns_url, MODEL_LEDGER)

    with pytest.raises(MigrationError, match=f"_{MODEL_FILES[-1]}"):
        await model_run(model_columns_url)

    # What this run recorded: a migration made later sorts after these.
    recorded = [r for r in rows(model_columns_url, MODEL_LEDGER) if r not in ledger]
    assert [v.split("_")[0] for (v,) in recorded] == [
        label.split("_", 1)[0]
        for label in (f.label for f in list_migration_files() if f.name in MODEL_FILES)
    ][:-1]
    for table in MODEL_TABLES[:-1]:
        assert model_new_columns(model_columns_url, table) == MODEL_NEW_COLUMNS[table]


def _count_of(table: str) -> sql.Composed:
    """A read of one table, which takes the table's lock as a request does."""
    return sql.SQL("select count(*) from public.{}").format(sql.Identifier(table))


@pytest.mark.parametrize("held", MODEL_TABLES)
async def test_a_request_holding_a_table_takes_every_other_while_its_file_waits(
    model_columns_url: str, held: str
) -> None:
    waiting = (
        "select count(*) from pg_locks where not granted and database = "
        "(select oid from pg_database where datname = current_database())"
    )
    # The request has the table and the file that alters it waits for the request. Then
    # the request goes on to the other four, one at a time, as a request that touches
    # several tables does. The file must hold none of them while it waits, or the
    # request would wait for the file and the file for the request.
    with psycopg.connect(model_columns_url) as request:
        request.execute(_count_of(held))
        deploy = asyncio.create_task(model_run(model_columns_url))
        await until(
            lambda: scalar(model_columns_url, waiting) == 1, "the migration to wait"
        )
        request.execute("set local lock_timeout = '2s'")
        for other in MODEL_TABLES:
            if other != held:
                request.execute(_count_of(other))
    assert model_names(await deploy) == [*MODEL_FILES, BACKFILL_FILE]
    for table, wanted in MODEL_NEW_COLUMNS.items():
        assert model_new_columns(model_columns_url, table) == wanted, table


# ---------------------------------------------------------------------------
# The backfill of the product model.
#
# The migrated template has already applied the file to an empty catalog, so each case
# seeds foods, products and purchases and applies the file's text again: what a deploy
# does to the foods it finds. A fallback is stored for each plain food without custom
# numbers from its newest bought product with all four macros; an ``estimate`` source
# becomes ``manual``; nothing else about a food changes; a second run changes nothing.
# ---------------------------------------------------------------------------

FILE = "20261223090000_backfill_product_model.sql"
HH = "00000000-0000-4000-8000-0b0000000001"
MACROS: dict[str, Any] = {"calories": 100, "protein_g": 5, "carbs_g": 10, "fat_g": 2}
# Every column the backfill must leave alone (all but the source and the fallback).
UNTOUCHED = (
    "select md5(string_agg(to_jsonb(f)::text, '|' order by f.id)) from ("
    "select id, household_id, kind, name, brand, calories, protein_g, carbs_g, fat_g, "
    "fiber_g, sugar_g, saturated_fat_g, alcohol_g, caffeine_mg, nutrition_basis, "
    "serving_amount, serving_unit, grams_per_each, grams_per_ml, off_source_id, "
    "generic_food_id, usual_product_id, archived_at, created_at, updated_at, "
    "concept, quick_logged from public.foods) f"
)


def _text() -> str:
    return (Path(str(migrations_dir())) / FILE).read_text()


def _insert(
    conn: psycopg.Connection[Any],
    name: str,
    *,
    kind: str = "food",
    plain: str | None = None,
    source: str | None = "manual",
    made: datetime | None = None,
    archived: bool = False,
    food_id: str | None = None,
    **numbers: Any,
) -> str:
    """One food row; ``numbers`` are its columns. Returns its id."""
    new = food_id or str(uuid.uuid4())
    cols: dict[str, Any] = {
        "id": new,
        "household_id": HH,
        "kind": kind,
        "name": name,
        "normalized_name": f"{name.lower()}-{new}",
        "generic_food_id": plain,
        "nutrition_source": source,
        **numbers,
    }
    if made is not None:
        cols["created_at"] = made
    if archived:
        cols["archived_at"] = datetime(2026, 12, 1, tzinfo=UTC)
    conn.execute(
        cast(
            "LiteralString",
            f"insert into public.foods ({', '.join(cols)}) "  # noqa: S608 - fixed names
            f"values ({', '.join(['%s'] * len(cols))})",
        ),
        list(cols.values()),
    )
    return new


def _bought(
    conn: psycopg.Connection[Any],
    food_id: str,
    when: datetime,
    reason: str = "purchase",
) -> None:
    conn.execute(
        "insert into public.stock_movements "
        "(household_id, food_id, delta, unit, reason, created_at) "
        "values (%s, %s, 1, 'each', %s, %s)",
        (HH, food_id, reason, when),
    )


def _pick(url: str, food_id: str) -> tuple[str | None, str | None]:
    found = rows(
        url,
        "select fallback_product_id::text, fallback_off_code "  # noqa: S608
        f"from public.foods where id = '{food_id}'",
    )[0]
    return found[0], found[1]


DAY = datetime(2026, 12, 10, 12, tzinfo=UTC)


@pytest.fixture
def seeded(migrated_url: str) -> dict[str, str]:
    """Foods covering every case of the pick, none with a fallback yet."""
    ids: dict[str, str] = {}
    with psycopg.connect(migrated_url, autocommit=True) as conn:
        conn.execute("drop index if exists public.households_singleton")
        conn.execute(
            "insert into public.households (id, name) values (%s, 'Home')", (HH,)
        )

        def product(plain: str, name: str, **over: Any) -> str:
            return _insert(
                conn,
                name,
                plain=plain,
                made=over.pop("made", DAY),
                **{**MACROS, **over},
            )

        # Two products bought at different times: the newer purchase wins, over a
        # product made later and over one never bought.
        eggs = ids["eggs"] = _insert(conn, "Eggs", source=None)
        ids["eggs_old"] = product(eggs, "Old eggs", made=DAY)
        ids["eggs_new"] = product(eggs, "New eggs", made=DAY - timedelta(days=9))
        ids["eggs_never"] = product(eggs, "Never eggs", made=DAY + timedelta(days=9))
        _bought(conn, ids["eggs_old"], DAY - timedelta(days=3))
        _bought(conn, ids["eggs_new"], DAY - timedelta(days=1))
        # A movement that is not a purchase is no purchase.
        _bought(conn, ids["eggs_never"], DAY + timedelta(days=30), "adjust")

        # No purchase anywhere: the newest made.
        milk = ids["milk"] = _insert(conn, "Milk", source=None)
        ids["milk_old"] = product(milk, "Old milk", made=DAY - timedelta(days=5))
        ids["milk_new"] = product(milk, "New milk", made=DAY)

        # Equal dates and no purchases: the lowest id.
        rice = ids["rice"] = _insert(conn, "Rice", source=None)
        ids["rice_b"] = product(
            rice, "Rice b", food_id="00000000-0000-4000-8000-0b00000000b2"
        )
        ids["rice_a"] = product(
            rice, "Rice a", food_id="00000000-0000-4000-8000-0b00000000a1"
        )

        # An archived product and one with three macros are not candidates.
        oats = ids["oats"] = _insert(conn, "Oats", source=None)
        product(oats, "Archived oats", archived=True)
        product(oats, "Short oats", fat_g=None)
        ids["oats_live"] = product(oats, "Live oats", made=DAY - timedelta(days=40))
        short = ids["short"] = _insert(conn, "Short", source=None)
        product(short, "Short only", carbs_g=None)

        # Numbers typed on the food (a manual one, a guessed one, one with no source)
        # keep it from a fallback, a bought product beside them or not.
        for key in ("typed", "guessed", "unsourced"):
            plain = ids[key] = _insert(
                conn,
                key.title(),
                source={"typed": "manual", "guessed": "estimate"}.get(key),
                **MACROS,
            )
            product(plain, f"{key} product")
        # Numbers that came from OFF are no custom numbers: the bought product is read.
        off = ids["off"] = _insert(conn, "Off", source="openfoodfacts", **MACROS)
        ids["off_product"] = product(off, "Off product")
        # One to three macros are no custom numbers either.
        part = ids["part"] = _insert(conn, "Part", source="manual", calories=50)
        ids["part_product"] = product(part, "Part product")
        # An estimate with no macros is turned manual too, whatever is under it.
        ids["bare_guess"] = _insert(conn, "Bare guess", source="estimate")

        # Not plain foods: a supply, an archived food, a food with no product.
        supply = ids["supply"] = _insert(conn, "Foil", kind="supply", source=None)
        product(supply, "Foil roll")
        gone = ids["gone"] = _insert(conn, "Gone", source=None, archived=True)
        product(gone, "Gone product")
        ids["none"] = _insert(conn, "None", source=None)

        # A plain food that holds an OFF pick swaps to the product it can now read,
        # and the pair clears (a pick is a product or an OFF code, never both).
        held = ids["held"] = _insert(conn, "Held", source=None)
        ids["held_product"] = product(held, "Held product")
        conn.execute(
            "update public.foods set fallback_off_code = '0000000000001', "
            "fallback_off = '{}'::jsonb where id = %s",
            (held,),
        )
    return ids


def test_each_plain_food_stores_its_newest_bought_product(
    migrated_url: str, seeded: dict[str, str]
) -> None:
    execute(migrated_url, _text())
    picks = {k: _pick(migrated_url, v)[0] for k, v in seeded.items()}
    assert picks["eggs"] == seeded["eggs_new"]
    assert picks["milk"] == seeded["milk_new"]
    assert picks["rice"] == seeded["rice_a"]
    assert picks["oats"] == seeded["oats_live"]
    assert picks["off"] == seeded["off_product"]
    assert picks["part"] == seeded["part_product"]
    assert picks["held"] == seeded["held_product"]
    assert _pick(migrated_url, seeded["held"]) == (seeded["held_product"], None)
    # No complete product, custom numbers, a supply, an archived food: none.
    for key in ("short", "typed", "guessed", "unsourced", "supply", "gone", "none"):
        assert picks[key] is None, key
    # Only plain foods hold one: no product has a fallback.
    assert (
        scalar(
            migrated_url,
            "select count(*) from public.foods "
            "where generic_food_id is not null and fallback_product_id is not null",
        )
        == 0
    )


def test_it_turns_an_estimate_into_manual_and_changes_no_number(
    migrated_url: str, seeded: dict[str, str]
) -> None:
    before = scalar(migrated_url, UNTOUCHED)
    assert (
        scalar(
            migrated_url,
            "select count(*) from public.foods where nutrition_source = 'estimate'",
        )
        == 2
    )
    execute(migrated_url, _text())
    assert scalar(migrated_url, UNTOUCHED) == before
    assert (
        scalar(
            migrated_url,
            "select count(*) from public.foods where nutrition_source = 'estimate'",
        )
        == 0
    )
    assert (
        scalar(
            migrated_url,
            f"select nutrition_source from public.foods where id = '{seeded['guessed']}'",  # noqa: S608
        )
        == "manual"
    )
    assert (
        scalar(
            migrated_url,
            f"select nutrition_source from public.foods where id = '{seeded['bare_guess']}'",  # noqa: S608
        )
        == "manual"
    )


def test_a_second_run_changes_nothing(
    migrated_url: str, seeded: dict[str, str]
) -> None:
    # The rows and the transaction that last wrote each (``xmin``): a second run
    # leaves the same values and writes no row at all.
    state = "select to_jsonb(f), f.xmin::text from public.foods f order by f.id"
    execute(migrated_url, _text())
    after_one = rows(migrated_url, state)
    execute(migrated_url, _text())
    assert rows(migrated_url, state) == after_one


def test_it_writes_no_row_and_reads_no_open_food_facts_row(
    migrated_url: str, seeded: dict[str, str]
) -> None:
    counts = (
        "select (select count(*) from public.foods) || '/' || "
        "(select count(*) from public.stock_movements) || '/' || "
        "(select count(*) from public.off_products)"
    )
    # No column, table, index, policy or constraint is added or dropped.
    shape = (
        "select md5(coalesce((select string_agg(table_name || '.' || column_name || "
        "':' || data_type || ':' || is_nullable, ',' order by table_name, column_name) "
        "from information_schema.columns where table_schema = 'public'), '') || "
        "coalesce((select string_agg(indexdef, ',' order by indexname) from pg_indexes "
        "where schemaname = 'public'), '') || "
        "coalesce((select string_agg(tablename || policyname, ',' order by tablename, "
        "policyname) from pg_policies where schemaname = 'public'), '') || "
        "coalesce((select string_agg(conname, ',' order by conname) from pg_constraint "
        "where connamespace = 'public'::regnamespace), ''))"
    )
    before = (scalar(migrated_url, counts), scalar(migrated_url, shape))
    execute(migrated_url, _text())
    assert (scalar(migrated_url, counts), scalar(migrated_url, shape)) == before
    # ... and it did its work: picks stored, no estimate left
    assert (
        scalar(
            migrated_url,
            "select count(*) from public.foods where fallback_product_id is not null",
        )
        == 7
    )
    assert (
        scalar(
            migrated_url,
            "select count(*) from public.foods where nutrition_source = 'estimate'",
        )
        == 0
    )
    assert "off_products" not in _text().replace("off_products' copy", "")
    assert "off_sync_state" not in _text()


@pytest.mark.parametrize(
    "change",
    [
        "archived_at = now()",
        "calories = null",
        "fat_g = null",
        "generic_food_id = null",
    ],
    ids=["archived", "short of calories", "short of fat", "refiled"],
)
def test_a_product_changed_while_the_backfill_waited_is_not_stored(
    migrated_url: str, seeded: dict[str, str], change: str
) -> None:
    """The picks are read first and the rows locked after, one lock at a time: a
    request that changes the picked product while the backfill waits for a lock
    commits first, and the product is then left out, never stored as the pick."""
    pick, food = seeded["eggs_new"], seeded["eggs"]
    done: list[BaseException | None] = []

    def backfill() -> None:
        try:
            execute(migrated_url, _text())
            done.append(None)
        except BaseException as err:  # pragma: no cover - surfaced below
            done.append(err)

    with psycopg.connect(migrated_url) as holder:
        holder.execute(
            "select 1 from public.foods where id = %s for update",
            (food,),
        )
        thread = threading.Thread(target=backfill)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while not rows(
                migrated_url,
                "select 1 from pg_stat_activity where wait_event_type = 'Lock'",
            ):
                assert time.monotonic() < deadline, "the backfill never waited"
                time.sleep(0.05)
            execute(
                migrated_url,
                f"update public.foods set {change} where id = '{pick}'",  # noqa: S608
            )
        finally:
            holder.commit()
            thread.join(60)
    assert done == [None]
    assert _pick(migrated_url, food)[0] != pick


def test_a_request_that_holds_the_picked_product_first_does_not_deadlock_with_the_backfill(
    migrated_url: str,
) -> None:
    """A request takes foods in id order. The picked product's id sorts before the
    plain food's here, so a request that archives it holds it and then takes the
    food; the backfill key-shares the product in the same pass, before it writes the
    food, and waits for the request without holding the food. A backfill that wrote
    the food first and reached the product only through the foreign key would wait
    for it holding the food, and the request would wait for the food."""
    product, food = (
        "00000000-0000-4000-8000-0b00000000a1",
        "00000000-0000-4000-8000-0b00000000f1",
    )
    with psycopg.connect(migrated_url, autocommit=True) as conn:
        conn.execute("drop index if exists public.households_singleton")
        conn.execute(
            "insert into public.households (id, name) values (%s, 'Home')", (HH,)
        )
        _insert(conn, "Eggs", source=None, food_id=food)
        _insert(conn, "Kirkland eggs", plain=food, food_id=product, **MACROS)
    done: list[BaseException | None] = []

    def backfill() -> None:
        try:
            execute(migrated_url, _text())
            done.append(None)
        except BaseException as err:  # pragma: no cover - surfaced below
            done.append(err)

    with psycopg.connect(migrated_url) as request:
        request.execute(
            "select 1 from public.foods where id = %s for update", (product,)
        )
        thread = threading.Thread(target=backfill)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while not rows(
                migrated_url,
                "select 1 from pg_stat_activity where wait_event_type = 'Lock'",
            ):
                assert time.monotonic() < deadline, "the backfill never waited"
                time.sleep(0.05)
            # The backfill waits on the product and holds nothing the request needs.
            request.execute("set lock_timeout = '10s'")
            request.execute(
                "select 1 from public.foods where id = %s for no key update", (food,)
            )
        finally:
            request.commit()
            thread.join(60)
    assert done == [None]
    assert _pick(migrated_url, food)[0] == product


def test_it_locks_only_foods_and_takes_them_in_id_order() -> None:
    """The file names no table but foods and the ledger it reads, and it takes every
    row it writes or key-shares in one id-ordered pass before the first update."""
    text = _text()
    written = {
        word
        for line in text.splitlines()
        if not line.lstrip().startswith("--")
        for word in line.replace(",", " ").split()
        if word.startswith("public.")
    }
    assert written == {"public.foods", "public.stock_movements"}
    assert text.index("order by t.id") < text.index("update public.foods")
    assert "for no key update" in text
    assert "for key share" in text


def test_five_thousand_foods_take_a_moment(migrated_url: str) -> None:
    """The statements that find the picks and write them, on 5,000 foods with a
    product each and a purchase ledger."""
    with psycopg.connect(migrated_url, autocommit=True) as conn:
        conn.execute("drop index if exists public.households_singleton")
        conn.execute(
            "insert into public.households (id, name) values (%s, 'Home')", (HH,)
        )
        conn.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "nutrition_source) select gen_random_uuid(), %s, 'food', 'F' || n, "
            "'f' || n, case when mod(n, 7) = 0 then 'estimate' end "
            "from generate_series(1, 5000) n",
            (HH,),
        )
        conn.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source) "
            "select gen_random_uuid(), %s, 'food', 'P' || f.name || k, "
            "'p' || f.normalized_name || k, f.id, 100, 5, 10, 2, 'manual' "
            "from public.foods f, generate_series(1, 2) k where f.generic_food_id is null",
            (HH,),
        )
        conn.execute(
            "insert into public.stock_movements "
            "(household_id, food_id, delta, unit, reason, created_at) "
            "select %s, p.id, 1, 'each', 'purchase', now() - (random() * 100) * interval '1 day' "
            "from public.foods p, generate_series(1, 3) where p.generic_food_id is not null",
            (HH,),
        )
    started = time.perf_counter()
    execute(migrated_url, _text())
    took = time.perf_counter() - started
    print(f"backfill of 5000 foods, 10000 products, 30000 purchases: {took:.2f}s")
    assert took < 10
    assert (
        scalar(
            migrated_url,
            "select count(*) from public.foods "
            "where generic_food_id is null and fallback_product_id is not null",
        )
        == 5000
    )


VERSION = FILE.split("_", 1)[0]


async def test_a_backfill_that_fails_rolls_back_and_the_runner_stops(
    migrated_url: str, seeded: dict[str, str]
) -> None:
    """The deploy's migrate step: the file runs in one transaction with its ledger row,
    so a statement of it that fails leaves every food as it was, the ledger without the
    file, and the runner raising (the pre-deploy stops the deploy); once what failed is
    gone, the next run applies it."""
    # as the database was before the deploy: the file not yet recorded or applied
    execute(
        migrated_url,
        "update public.foods set fallback_product_id = null, "  # noqa: S608 - a fixed version
        "fallback_off_code = null, fallback_off = null; "
        f"delete from foodable_migrations.schema_migrations where version = '{VERSION}'",
    )
    before = rows(migrated_url, "select to_jsonb(f) from public.foods f order by f.id")
    assert scalar(
        migrated_url,
        "select count(*) from public.foods where nutrition_source = 'estimate'",
    )
    # the last statement of the file fails: a write the database refuses
    execute(
        migrated_url,
        "create function public.refuse_the_backfill() returns trigger "
        "language plpgsql as $$ begin "
        "if new.fallback_product_id is not null then "
        "raise exception 'the backfill failed'; end if; return new; end $$; "
        "create trigger refuse_the_backfill before update on public.foods "
        "for each row execute function public.refuse_the_backfill()",
    )
    pools = await Pools.open(migrated_url, None)
    try:
        with pytest.raises(MigrationError, match="the backfill failed"):
            await migrate(pools.owner)
        assert (
            rows(migrated_url, "select to_jsonb(f) from public.foods f order by f.id")
            == before
        )
        assert (
            scalar(
                migrated_url,
                "select count(*) from foodable_migrations.schema_migrations "  # noqa: S608 - a fixed version
                f"where version = '{VERSION}'",
            )
            == 0
        )
        execute(
            migrated_url,
            "drop trigger refuse_the_backfill on public.foods; "
            "drop function public.refuse_the_backfill()",
        )
        assert [name for name in await migrate(pools.owner) if VERSION in name]
    finally:
        await pools.close()
    assert (
        scalar(
            migrated_url,
            "select count(*) from public.foods where nutrition_source = 'estimate'",
        )
        == 0
    )
    assert _pick(migrated_url, seeded["eggs"])[0] == seeded["eggs_new"]
