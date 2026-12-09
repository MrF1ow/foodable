"""SQL for ``water_log``, run as the caller (row level security applies)."""

from typing import Any

from foodable_api.core.db import Tx, failing_as


async def by_key(
    tx: Tx, user_id: str, key: str, context: str = "look up water"
) -> dict[str, Any] | None:
    """The entry an idempotency key already wrote; ``context`` names the lookup in
    an error (``look up water``, or ``resolve idempotent water`` after a race)."""
    with failing_as(context):
        return await tx.maybe_one(
            "select * from public.water_log "
            "where user_id = %s and idempotency_key = %s",
            (user_id, key),
            context,
        )


_INSERTED = ("id", "user_id", "amount_ml", "logged_at", "notes", "idempotency_key")


async def insert(tx: Tx, row: dict[str, Any]) -> dict[str, Any]:
    with failing_as("insert water"):
        return await tx.one(
            "insert into public.water_log "
            "(id, user_id, amount_ml, logged_at, notes, idempotency_key) "
            "values (%s, %s, %s, %s, %s, %s) returning *",
            tuple(row[c] for c in _INSERTED),
            "insert water",
        )


async def in_window(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[dict[str, Any]]:
    """Entries with ``start <= logged_at < end``, oldest first."""
    with failing_as("get water"):
        return await tx.rows(
            "select * from public.water_log where user_id = %s "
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
    with failing_as("get water"):
        if after is None:
            return await tx.rows(
                "select * from public.water_log where user_id = %s "
                "and logged_at >= %s and logged_at < %s "
                "order by logged_at asc, id asc limit %s",
                (user_id, start_iso, end_iso, limit),
            )
        return await tx.rows(
            "select * from public.water_log where user_id = %s "
            "and logged_at >= %s and logged_at < %s "
            "and (logged_at, id) > (%s::timestamptz, %s::uuid) "
            "order by logged_at asc, id asc limit %s",
            (user_id, start_iso, end_iso, *after, limit),
        )


async def total_in_window(tx: Tx, user_id: str, start_iso: str, end_iso: str) -> int:
    with failing_as("get water"):
        found = await tx.one(
            "select coalesce(sum(amount_ml), 0)::bigint as total "
            "from public.water_log where user_id = %s "
            "and logged_at >= %s and logged_at < %s",
            (user_id, start_iso, end_iso),
            "get water",
        )
    return int(found["total"])


async def delete(tx: Tx, user_id: str, entry_id: str) -> bool:
    with failing_as("delete water"):
        gone = await tx.rows(
            "delete from public.water_log where id = %s and user_id = %s returning id",
            (entry_id, user_id),
        )
        return bool(gone)


async def all_entries(tx: Tx, user_id: str) -> list[dict[str, Any]]:
    """Every entry, oldest first (``getAllWater``)."""
    with failing_as("get water"):
        return await tx.rows(
            "select * from public.water_log where user_id = %s "
            "order by logged_at asc, id asc",
            (user_id,),
        )


async def logged_at_between(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[str]:
    """When each of a person's water entries in ``[start, end)`` was logged
    (``getWaterLoggedLocalDatesInRange``)."""
    with failing_as("list water log dates"):
        found = await tx.rows(
            "select logged_at from public.water_log where user_id = %s "
            "and logged_at >= %s and logged_at < %s",
            (user_id, start_iso, end_iso),
        )
    return [str(r["logged_at"]) for r in found]
