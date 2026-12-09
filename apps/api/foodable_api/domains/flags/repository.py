"""SQL for ``feature_flag_values``, run as the owner's own household (RLS applies)."""

import json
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
