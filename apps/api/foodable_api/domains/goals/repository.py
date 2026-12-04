"""SQL for ``nutrition_goals`` and ``nutrition_goal_days`` (``db/nutrition.ts``,
``db/agent-actions-goal-days.ts``), run as the caller (row level security
applies).
"""

from collections.abc import Sequence
from typing import Any

from psycopg import sql

from foodable_api.core.db import Tx, failing_as
from foodable_api.core.insights import GOAL_DAY_FIELDS

_GOALS_SELECT = (
    "select *, goals_set_on::text as goals_set_on from public.nutrition_goals"
)


async def goals_of(tx: Tx, user_id: str) -> dict[str, Any] | None:
    with failing_as("get goals"):
        return await tx.maybe_one(
            f"{_GOALS_SELECT} where user_id = %s", (user_id,), "get goals"
        )


async def upsert_goals(tx: Tx, payload: dict[str, Any]) -> dict[str, Any]:
    """Insert the person's goals, or set the given columns on their row
    (``upsertNutritionGoals``)."""
    cols = list(payload)
    updates = [c for c in cols if c != "user_id"]
    query = sql.SQL(
        "insert into public.nutrition_goals ({cols}) values ({vals}) "
        "on conflict (user_id) do update set {sets} "
        "returning *, goals_set_on::text as goals_set_on"
    ).format(
        cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
        vals=sql.SQL(", ").join(sql.Placeholder() for _ in cols),
        sets=sql.SQL(", ").join(
            sql.SQL("{c} = excluded.{c}").format(c=sql.Identifier(c)) for c in updates
        ),
    )
    with failing_as("save goals"):
        return await tx.one(query, tuple(payload.values()), "save goals")


async def day_override(tx: Tx, user_id: str, date: str) -> dict[str, Any] | None:
    with failing_as("get goal day"):
        return await tx.maybe_one(
            "select * from public.nutrition_goal_days "
            "where user_id = %s and date = %s::date",
            (user_id, date),
            "get goal day",
        )


async def day_overrides_between(
    tx: Tx, user_id: str, start: str, end: str
) -> list[dict[str, Any]]:
    with failing_as("get goal days"):
        return await tx.rows(
            "select * from public.nutrition_goal_days where user_id = %s "
            "and date between %s::date and %s::date order by date",
            (user_id, start, end),
        )


async def all_day_dates(tx: Tx, user_id: str) -> list[str]:
    """Every date this person has an override on, oldest first (``getAllGoalDays``)."""
    with failing_as("get goal days"):
        found = await tx.rows(
            "select date::text as date from public.nutrition_goal_days "
            "where user_id = %s order by date asc, id asc",
            (user_id,),
        )
    return [str(r["date"]) for r in found]


async def day_rows(
    tx: Tx, user_id: str, household_id: str, dates: Sequence[str]
) -> list[dict[str, Any]]:
    """The overrides on ``dates`` (``goalDayRows().list``)."""
    if not dates:
        return []
    with failing_as("list goal days"):
        return await tx.rows(
            "select * from public.nutrition_goal_days where household_id = %s "
            "and user_id = %s and date::text = any(%s::text[]) order by date",
            (household_id, user_id, list(dates)),
        )


async def remove_days(
    tx: Tx, user_id: str, household_id: str, ids: Sequence[str]
) -> int:
    """Delete exactly these overrides (``goalDayRows().remove``)."""
    if not ids:
        return 0
    with failing_as("delete goal days"):
        gone = await tx.rows(
            "delete from public.nutrition_goal_days where household_id = %s "
            "and user_id = %s and id = any(%s::uuid[]) returning id",
            (household_id, user_id, list(ids)),
        )
    return len(gone)


async def upsert_day(
    tx: Tx, payload: dict[str, Any], provided: Sequence[str]
) -> dict[str, Any]:
    """Insert the day's override, or set only the ``provided`` targets on it."""
    cols = list(payload)
    sets = [*provided, "updated_at"]
    query = sql.SQL(
        "insert into public.nutrition_goal_days ({cols}) values ({vals}) "
        "on conflict (household_id, user_id, date) do update set {sets} returning *"
    ).format(
        cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
        vals=sql.SQL(", ").join(sql.Placeholder() for _ in cols),
        sets=sql.SQL(", ").join(
            sql.SQL("{c} = excluded.{c}").format(c=sql.Identifier(c)) for c in sets
        ),
    )
    with failing_as("upsert goal days"):
        return await tx.one(query, tuple(payload.values()), "upsert goal day")


async def drop_empty_day(tx: Tx, user_id: str, household_id: str, date: str) -> None:
    """Remove the day's override when every target on it is null."""
    all_null = sql.SQL(" and ").join(
        sql.SQL("{} is null").format(sql.Identifier(f)) for f in GOAL_DAY_FIELDS
    )
    with failing_as("upsert goal days"):
        await tx.execute(
            sql.SQL(
                "delete from public.nutrition_goal_days where household_id = %s "
                "and user_id = %s and date = %s::date and {all_null}"
            ).format(all_null=all_null),
            (household_id, user_id, date),
        )


# Borrowed read: SQL on a table another domain owns (I2), read here until the
# weight domain's service offers it (``getLatestWeight``).


async def latest_weight(tx: Tx, user_id: str) -> dict[str, Any] | None:
    """The person's newest weigh-in (``getLatestWeight``). Owner: weight."""
    with failing_as("get latest weight"):
        found = await tx.rows(
            "select * from public.weight_log where user_id = %s "
            "order by logged_at desc limit 1",
            (user_id,),
        )
    return found[0] if found else None


async def all_days(tx: Tx, user_id: str) -> list[dict[str, Any]]:
    """Every per-day override, oldest first (``getAllGoalDays``)."""
    with failing_as("get goal days"):
        return await tx.rows(
            "select * from public.nutrition_goal_days where user_id = %s "
            "order by date asc, id asc",
            (user_id,),
        )
