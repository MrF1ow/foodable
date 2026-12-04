"""SQL for ``weight_log``, run as the caller (row level security applies)."""

from typing import Any

from psycopg import sql

from foodable_api.core.db import Tx, failing_as


async def by_key(
    tx: Tx, user_id: str, key: str, context: str = "look up weight"
) -> dict[str, Any] | None:
    """The entry an idempotency key already wrote; ``context`` names the lookup in
    an error (``look up weight``, or ``resolve idempotent weight`` after a race)."""
    with failing_as(context):
        return await tx.maybe_one(
            "select * from public.weight_log "
            "where user_id = %s and idempotency_key = %s",
            (user_id, key),
            context,
        )


async def by_id(tx: Tx, user_id: str, entry_id: str) -> dict[str, Any] | None:
    with failing_as("update weight"):
        return await tx.maybe_one(
            "select * from public.weight_log where id = %s and user_id = %s",
            (entry_id, user_id),
            "update weight",
        )


_INSERTED = ("id", "user_id", "weight_g", "logged_at", "notes", "idempotency_key")


async def insert(tx: Tx, row: dict[str, Any]) -> dict[str, Any]:
    with failing_as("insert weight"):
        return await tx.one(
            "insert into public.weight_log "
            "(id, user_id, weight_g, logged_at, notes, idempotency_key) "
            "values (%s, %s, %s, %s, %s, %s) returning *",
            tuple(row[c] for c in _INSERTED),
            "insert weight",
        )


async def update(
    tx: Tx, user_id: str, entry_id: str, patch: dict[str, Any]
) -> dict[str, Any] | None:
    """Set the patch's columns (``weight_g``, ``logged_at``, ``notes``); the row,
    or ``None`` when no row of this person has the id."""
    with failing_as("update weight"):
        query = sql.SQL(
            "update public.weight_log set {sets} "
            "where id = %s and user_id = %s returning *"
        ).format(
            sets=sql.SQL(", ").join(
                sql.SQL("{} = %s").format(sql.Identifier(c)) for c in patch
            )
        )
        found = await tx.rows(query, (*patch.values(), entry_id, user_id))
        return found[0] if found else None


async def in_window(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[dict[str, Any]]:
    with failing_as("get weight"):
        return await tx.rows(
            "select * from public.weight_log where user_id = %s "
            "and logged_at >= %s and logged_at < %s order by logged_at asc",
            (user_id, start_iso, end_iso),
        )


async def page_in_window(
    tx: Tx,
    user_id: str,
    start_iso: str,
    end_iso: str,
    after: tuple[str, str] | None,
    limit: int,
) -> list[dict[str, Any]]:
    """Up to ``limit`` entries with ``start <= logged_at < end`` after the keyset
    ``after`` (``(logged_at, id)``), ordered by ``logged_at`` then ``id``."""
    with failing_as("get weight"):
        if after is None:
            return await tx.rows(
                "select * from public.weight_log where user_id = %s "
                "and logged_at >= %s and logged_at < %s "
                "order by logged_at asc, id asc limit %s",
                (user_id, start_iso, end_iso, limit),
            )
        return await tx.rows(
            "select * from public.weight_log where user_id = %s "
            "and logged_at >= %s and logged_at < %s "
            "and (logged_at, id) > (%s::timestamptz, %s::uuid) "
            "order by logged_at asc, id asc limit %s",
            (user_id, start_iso, end_iso, *after, limit),
        )


async def delete(tx: Tx, user_id: str, entry_id: str) -> bool:
    with failing_as("delete weight"):
        gone = await tx.rows(
            "delete from public.weight_log where id = %s and user_id = %s returning id",
            (entry_id, user_id),
        )
        return bool(gone)


async def all_entries(tx: Tx, user_id: str) -> list[dict[str, Any]]:
    """Every weigh-in, oldest first (``getAllWeight``)."""
    with failing_as("get weight"):
        return await tx.rows(
            "select * from public.weight_log where user_id = %s "
            "order by logged_at asc, id asc",
            (user_id,),
        )
