"""Apply the files of ``db/migrations`` that the ledger has not recorded (I12, Q14).

The rules are the Bun runner's, kept one for one:

* a recorded version with no file refuses the run ("history diverged");
* a legacy ``supabase_migrations`` history is renamed in place, never replayed;
* ``db/bootstrap.sql`` runs first when the ``auth`` schema is missing;
* a pending file that holds ``begin``, ``commit`` or the like is refused before
  anything runs, since it would end the runner's own transaction early;
* every file runs as one simple query in a transaction of its own, with its ledger
  row inside it, so a file is recorded exactly when it applied.

One rule is new: the whole run holds ``pg_advisory_lock(hashtextextended(
'foodable:migrate', 0))``. A second runner (a rolling deploy, a pre-deploy beside a
local run) waits for it, then finds nothing pending. It reads the ledger only after it
holds the lock, so it never applies a file the first one just recorded.

The wait is not bounded: the holder may be a healthy run with a long backfill, and
timing out would fail the deploy that waits behind it. What is bounded is a holder
that is gone. The session asks the server to probe its client (``tcp_keepalives_*``),
so a runner whose machine vanished without a FIN loses its backend, and so the lock,
in about a minute, not the two hours of the OS default. A backend busy in a statement
does not read its socket, so neither keepalives nor ``tcp_user_timeout`` stop it; the
session also sets ``client_connection_check_interval`` (PG 14+), so a backend whose
runner was killed mid-statement notices the closed client within seconds, cancels the
statement, rolls the file back and frees the lock.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import LiteralString, cast

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from foodable_api.core.db import Pool
from foodable_api.migrate.errors import MigrationError
from foodable_api.migrate.files import (
    MigrationFile,
    bootstrap_path,
    list_migration_files,
    read_sql,
)
from foodable_api.migrate.ledger import (
    HISTORY_SCHEMA,
    LEGACY_HISTORY_SCHEMA,
    Conn,
    ensure_history_table,
    record,
    recorded_versions,
    rename_legacy_schema,
    schema_exists,
    split_applied_pending,
)
from foodable_api.migrate.sql_text import find_transaction_control_statement

logger = logging.getLogger("foodable.migrate")

LOCK_KEY = "foodable:migrate"

# The server's probes toward this session: idle seconds before the first keepalive,
# seconds between them, probes unanswered before the connection is dropped. An idle
# backend finds a dead client after 30 + 3 x 10 = 60 s. ``tcp_user_timeout`` (ms, PG
# 12+) drops the connection when data the backend sent stays unacknowledged that long.
# A backend busy in a statement sends nothing and does not read its socket, so neither
# helps it; ``client_connection_check_interval`` (ms, PG 14+) makes it poll the socket
# while it runs, and end the statement once the client is gone. Session settings;
# ``discard all`` at the end clears them.
SERVER_KEEPALIVES = (
    ("tcp_keepalives_idle", "30"),
    ("tcp_keepalives_interval", "10"),
    ("tcp_keepalives_count", "3"),
    ("tcp_user_timeout", "60000"),
    ("client_connection_check_interval", "2000"),
)
# The same on the runner's own socket (libpq parameters), so a vanished server is
# found too, instead of the wait for the lock hanging on it.
CLIENT_KEEPALIVES = {
    "keepalives": "1",
    "keepalives_idle": "30",
    "keepalives_interval": "10",
    "keepalives_count": "3",
}

type Log = Callable[[str], None]


@dataclass(frozen=True, slots=True)
class Listing:
    """Which files the ledger has (``applied``) and which it has not (``pending``)."""

    applied: list[str]
    pending: list[str]


def _sql(text: str) -> LiteralString:
    """File text as a query. Run with no parameters, so ``%`` and ``$1`` stay text."""
    return cast("LiteralString", text)


async def list_migrations(pool: Pool, directory: Path | None = None) -> Listing:
    """Applied and pending files, changing nothing (no rename, no lock, no bootstrap)."""
    files = list_migration_files(directory)
    async with pool.connection() as conn:
        recorded = await recorded_versions(conn)
    applied, pending = split_applied_pending(files, recorded)
    return Listing(
        applied=[file.label for file in applied],
        pending=[file.label for file in pending],
    )


async def migrate(
    pool: Pool,
    *,
    directory: Path | None = None,
    bootstrap: Path | None = None,
    log: Log | None = None,
) -> list[str]:
    """Apply every pending file in order; the labels it applied (none when up to date)."""
    files = list_migration_files(directory)
    say: Log = log if log is not None else (lambda _line: None)
    async with pool.connection() as conn:
        try:
            await _keep_alive(conn)
            await _acquire_lock(conn, say)
            return await _apply(
                conn,
                files,
                bootstrap if bootstrap is not None else bootstrap_path(),
                say,
            )
        finally:
            await _release(conn)


def with_client_keepalives(url: str) -> str:
    """The connection string with TCP keepalives on, unless the URL already sets them."""
    given = conninfo_to_dict(url)
    return make_conninfo(
        url, **{k: v for k, v in CLIENT_KEEPALIVES.items() if k not in given}
    )


async def _keep_alive(conn: Conn) -> None:
    """Have the server probe this session's client, so a dead one frees the lock soon.

    Before the lock is asked for, so a runner that dies while it waits is covered too.
    A server that refuses a setting (a platform or version without it) only loses
    that shortcut: it is logged and the run goes on.
    """
    for name, value in SERVER_KEEPALIVES:
        try:
            await conn.execute("select set_config(%s, %s, false)", (name, value))
        except psycopg.Error as err:
            logger.warning("[migrate] could not set the server's %s: %s", name, err)


async def _acquire_lock(conn: Conn, say: Log) -> None:
    cur = await conn.execute(
        "select pg_try_advisory_lock(hashtextextended(%s::text, 0)) as locked",
        (LOCK_KEY,),
    )
    row = await cur.fetchone()
    if row is not None and row["locked"]:
        return
    say("waiting for another migration run to finish")
    await conn.execute(
        "select pg_advisory_lock(hashtextextended(%s::text, 0))", (LOCK_KEY,)
    )


async def _release(conn: Conn) -> None:
    """Return the connection clean: a session setting a file made must not outlive it.

    ``discard all`` also drops the session's advisory lock. A connection that cannot
    be reset is closed, which drops the lock too and keeps the pool from reusing it.
    """
    try:
        await conn.execute("discard all")
    except psycopg.Error:
        logger.warning("[migrate] could not reset the connection; closing it")
        await conn.close()


async def _apply(
    conn: Conn, files: list[MigrationFile], bootstrap: Path, say: Log
) -> list[str]:
    if await rename_legacy_schema(conn):
        say(f"ok renamed {LEGACY_HISTORY_SCHEMA} to {HISTORY_SCHEMA}")

    recorded = await recorded_versions(conn)
    _, pending = split_applied_pending(files, recorded)

    # Read and check every pending file first, so a bad one stops the run before the
    # earlier ones have changed anything.
    texts: dict[str, str] = {}
    for file in pending:
        text = _read(file)
        if find_transaction_control_statement(text) is not None:
            raise MigrationError(
                f"Migration {file.label} contains begin/commit; "
                "nested transactions are not supported"
            )
        texts[file.version] = text

    if not await schema_exists(conn, "auth"):
        await conn.execute(_sql(read_sql(bootstrap)))
        say("ok bootstrap")

    await ensure_history_table(conn)

    applied: list[str] = []
    for file in pending:
        text = texts[file.version]
        try:
            async with conn.transaction():
                await conn.execute(_sql(text))
                await record(conn, file, text)
        except Exception as err:
            raise MigrationError(f"Migration {file.label} failed: {err}") from err
        applied.append(file.label)
        say(f"ok {file.label}")
    return applied


def _read(file: MigrationFile) -> str:
    try:
        return file.text()
    except UnicodeDecodeError as err:
        raise MigrationError(
            f"Migration {file.label} is not valid UTF-8: {err}"
        ) from err
