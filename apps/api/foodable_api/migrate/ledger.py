"""The ledger: ``foodable_migrations.schema_migrations(version, statements, name)``.

The same table the Bun runner wrote (and, before it, the Supabase CLI), so a database
migrated by either carries over and nothing runs twice. Applied versions are read from
``foodable_migrations``, or from ``supabase_migrations`` where a database still has the
old name; a real run renames that schema in place, a listing only reads it.
"""

from collections.abc import Mapping, Sequence

from psycopg import AsyncConnection, sql
from psycopg.rows import DictRow

from foodable_api.migrate.errors import MigrationError
from foodable_api.migrate.files import MigrationFile

type Conn = AsyncConnection[DictRow]

HISTORY_SCHEMA = "foodable_migrations"
LEGACY_HISTORY_SCHEMA = "supabase_migrations"


async def schema_exists(conn: Conn, name: str) -> bool:
    cur = await conn.execute(
        "select 1 from pg_namespace where nspname = %s limit 1", (name,)
    )
    return await cur.fetchone() is not None


async def _history_table_exists(conn: Conn, schema: str) -> bool:
    cur = await conn.execute(
        "select 1 from information_schema.tables "
        "where table_schema = %s and table_name = 'schema_migrations' limit 1",
        (schema,),
    )
    return await cur.fetchone() is not None


async def _history_schema(conn: Conn) -> str | None:
    """The schema whose ``schema_migrations`` holds the history, or None.

    A listing reads the legacy schema where it stands.
    """
    for schema in (HISTORY_SCHEMA, LEGACY_HISTORY_SCHEMA):
        if await _history_table_exists(conn, schema):
            return schema
    return None


async def rename_legacy_schema(conn: Conn) -> bool:
    """Rename ``supabase_migrations`` to ``foodable_migrations``; True when it did."""
    if not await schema_exists(conn, LEGACY_HISTORY_SCHEMA):
        return False
    if await schema_exists(conn, HISTORY_SCHEMA):
        raise MigrationError(
            f"Both {LEGACY_HISTORY_SCHEMA} and {HISTORY_SCHEMA} exist; "
            "merge or drop one before migrating"
        )
    await conn.execute("alter schema supabase_migrations rename to foodable_migrations")
    return True


async def ensure_history_table(conn: Conn) -> None:
    await conn.execute("create schema if not exists foodable_migrations")
    await conn.execute(
        "create table if not exists foodable_migrations.schema_migrations ("
        "version text primary key, statements text[], name text)"
    )


async def recorded_versions(conn: Conn) -> dict[str, str]:
    """Applied version -> name, in version order; empty when no history exists yet."""
    schema = await _history_schema(conn)
    if schema is None:
        return {}
    cur = await conn.execute(
        sql.SQL(
            "select version, name from {}.schema_migrations order by version"
        ).format(sql.Identifier(schema))
    )
    return {row["version"]: row["name"] for row in await cur.fetchall()}


def split_applied_pending(
    files: Sequence[MigrationFile], recorded: Mapping[str, str]
) -> tuple[list[MigrationFile], list[MigrationFile]]:
    """The files the ledger has, and the ones it has not, each in apply order.

    A recorded version with no file means the database is ahead of this checkout (or
    a file was deleted): applying anything on top would be a guess, so it refuses.
    """
    on_disk = {file.version for file in files}
    for version in recorded:
        if version not in on_disk:
            raise MigrationError(
                f"Migration history diverged: recorded version {version} "
                "has no file on disk"
            )
    applied = [file for file in files if file.version in recorded]
    pending = [file for file in files if file.version not in recorded]
    return applied, pending


async def record(conn: Conn, file: MigrationFile, text: str) -> None:
    """The ledger row of one applied file: its version, name and exact text."""
    await conn.execute(
        "insert into foodable_migrations.schema_migrations (version, name, statements) "
        "values (%s, %s, ARRAY[%s::text])",
        (file.version, file.name, text),
    )
