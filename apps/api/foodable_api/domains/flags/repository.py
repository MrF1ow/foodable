"""SQL for ``feature_flag_values``, run as the owner's own household (RLS applies)."""

import json
from datetime import datetime
from typing import Any

from foodable_api.core.db import Tx


async def list_values(tx: Tx, household_id: str) -> dict[str, dict[str, Any]]:
    rows = await tx.rows(
        "select name, value, updated_at, updated_by from public.feature_flag_values "
        "where household_id = %s",
        (household_id,),
    )
    return {row["name"]: row for row in rows}


async def upsert_value(
    tx: Tx, household_id: str, name: str, value: bool, user_id: str
) -> None:
    await tx.execute(
        "insert into public.feature_flag_values "
        "(household_id, name, value, updated_by, updated_at) "
        "values (%s, %s, %s::jsonb, %s, now()) "
        "on conflict (household_id, name) do update set value = excluded.value, "
        "updated_by = excluded.updated_by, updated_at = now()",
        (household_id, name, json.dumps(value), user_id),
    )


async def concepts_assigned_at(tx: Tx) -> datetime | None:
    """When the sync last matched products to concepts: null before it has, and also
    where the sync's state row does not exist. The sync's own table, which the
    people's role cannot read, so this runs as the system, in a run of its own."""
    rows = await tx.fetch(
        "select concepts_assigned_at from public.off_sync_state where id = 1"
    )
    return rows[0]["concepts_assigned_at"] if rows else None
