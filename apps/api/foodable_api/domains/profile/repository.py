"""SQL for ``profiles``, run as the caller (row level security applies)."""

from typing import Any

from psycopg import sql

from foodable_api.core.db import Tx, failing_as

# The settings a write may name; ``user_id`` and the timestamps are the writer's.
COLUMNS = (
    "timezone",
    "preferred_weight_unit",
    "widgets_enabled",
    "alcohol_tracking_enabled",
    "preferred_drink_unit",
    "hidden_nutrients",
    "theme",
)


async def get_profile(tx: Tx, user_id: str) -> dict[str, Any] | None:
    with failing_as("get profile"):
        return await tx.maybe_one(
            "select * from public.profiles where user_id = %s",
            (user_id,),
            "get profile",
        )


async def upsert_profile(
    tx: Tx, user_id: str, patch: dict[str, Any], updated_at: str
) -> dict[str, Any]:
    """Insert the row or update only the named columns (``upsertProfile``)."""
    with failing_as("save profile"):
        unknown = set(patch) - set(COLUMNS)
        if unknown:
            raise ValueError(f"not a profile setting: {sorted(unknown)}")
        columns = ["user_id", "updated_at", *patch]
        values: list[Any] = [user_id, updated_at, *patch.values()]
        query = sql.SQL(
            "insert into public.profiles ({columns}) values ({values}) "
            "on conflict (user_id) do update set {updates} returning *"
        ).format(
            columns=sql.SQL(", ").join(sql.Identifier(c) for c in columns),
            values=sql.SQL(", ").join(sql.Placeholder() for _ in columns),
            updates=sql.SQL(", ").join(
                sql.SQL("{c} = excluded.{c}").format(c=sql.Identifier(c))
                for c in columns
                if c != "user_id"
            ),
        )
        return await tx.one(query, values, "save profile")
