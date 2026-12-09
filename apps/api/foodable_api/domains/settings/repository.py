"""SQL for ``notification_prefs``, run as the caller (row level security applies).

A person has a row only for a kind they set away from its default.
"""

from typing import Any

from foodable_api.core.db import Tx, failing_as


async def list_prefs(tx: Tx, household_id: str, user_id: str) -> list[dict[str, Any]]:
    with failing_as("list notification settings"):
        return await tx.rows(
            "select household_id, user_id, kind, enabled, updated_at "
            "from public.notification_prefs "
            "where household_id = %s::uuid and user_id = %s::uuid order by kind",
            (household_id, user_id),
        )


async def upsert_pref(
    tx: Tx, household_id: str, user_id: str, kind: str, enabled: bool, updated_at: str
) -> None:
    with failing_as("save notification setting"):
        await tx.execute(
            "insert into public.notification_prefs "
            "(household_id, user_id, kind, enabled, updated_at) "
            "values (%s::uuid, %s::uuid, %s, %s, %s::timestamptz) "
            "on conflict (user_id, kind) do update "
            "set household_id = excluded.household_id, enabled = excluded.enabled, "
            "updated_at = excluded.updated_at",
            (household_id, user_id, kind, enabled, updated_at),
        )


async def delete_pref(tx: Tx, household_id: str, user_id: str, kind: str) -> None:
    with failing_as("delete notification setting"):
        await tx.execute(
            "delete from public.notification_prefs "
            "where household_id = %s::uuid and user_id = %s::uuid and kind = %s",
            (household_id, user_id, kind),
        )
