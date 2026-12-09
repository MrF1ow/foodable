"""Tool analytics: one ``tool_analytics`` row per tool call (``withAnalytics``).

A port of ``apps/server/src/analytics.ts`` and ``db/analytics.ts``. ``with_analytics``
times a tool handler, writes one row under the caller's id (the person, ``hh:<household>``
for the household token, or ``[deleted]`` after an account deletion), and answers a
raised error as the TypeScript server does: ``Error: <message>``, ``isError``. The
row is written as the caller, so row level security holds it to those three ids.

One difference: the TypeScript server fires the insert and does not wait for it; here
it is awaited after the handler, so a test (and a caller) sees the row once the call
returns. The wait is capped at ``INSERT_TIMEOUT_S`` (pool wait and statement both), so a
struggling database never holds a tool's answer for long. A failed or timed-out insert
is only a warning: analytics never fails a tool.

``invoked_at`` comes from the clock seam (``core/clock.py``), in whole milliseconds as
``new Date().toISOString()`` stores it.
"""

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastmcp.tools.base import ToolResult

from foodable_api.core import clock, js_date
from foodable_api.core.actor import Actor, HouseholdActor, UserActor
from foodable_api.core.db import run, top_level_only
from foodable_api.core.errors import ApiError, to_tool_result, unexpected_tool_result

logger = logging.getLogger("foodable.analytics")

DELETED_ACCOUNT_ANALYTICS_ID = "[deleted]"

# How long a tool's answer may wait for its analytics row.
INSERT_TIMEOUT_S = 2.0

_DAY_MS = 1000 * 60 * 60 * 24


def categorize_error(error: object) -> str:
    """Bucket a raised error for ``tool_analytics.error_category``.

    The same three tiers, in the same order, as ``categorizeError``: our own fixed
    wording first, then every ``Failed to <verb> <noun>: <cause>`` persistence error,
    then keyword heuristics for third-party text. Only an exception's message is
    lowercased, as only an ``Error``'s is there.
    """
    msg = str(error).lower() if isinstance(error, BaseException) else str(error)

    # Tier 1: our own fixed message wording.
    if (
        "logged_at is invalid" in msg
        or "logged_at is in the future" in msg
        or "carries no utc offset" in msg
    ):
        return "invalid_date_format"
    if "invalid timezone" in msg:
        return "invalid_timezone"
    if (
        "outside the plausible body-weight range" in msg
        or "invalid weight value" in msg
        or "invalid drink volume" in msg
        or "invalid abv" in msg
    ):
        return "invalid_numeric_value"
    if "unsupported language" in msg or "invalid weight unit" in msg:
        return "invalid_param_value"
    if "no weight unit given and no preference set" in msg:
        return "missing_required_param"
    if "meal not found" in msg or "entry not found" in msg:
        return "record_not_found"
    if "missing database_url" in msg or "off_user_agent is not configured" in msg:
        return "service_misconfigured"
    if (
        "@inlinets" in msg
        or "widget source partial not found" in msg
        or "@include cycle" in msg
        or msg.startswith("unknown widget:")
    ):
        return "internal_asset_error"
    if "export would be truncated" in msg:
        return "export_error"

    # Tier 2: every persistence error, before tier 3 reads "token" or "auth" in our
    # own nouns ("Failed to store token").
    if "failed to " in msg:
        return "database_error"

    # Tier 3: keyword heuristics for text we did not write.
    if any(
        word in msg
        for word in (
            "auth",
            "token",
            "jwt",
            "unauthorized",
            "invalid api key",
            "expired",
        )
    ):
        return "auth_expired"
    if "rate" in msg or "limit" in msg or "429" in msg:
        return "rate_limited"
    if "date" in msg or "format" in msg:
        return "invalid_date_format"
    if "required" in msg or "missing" in msg:
        return "missing_required_param"
    if any(
        word in msg
        for word in ("network", "fetch", "econnrefused", "timeout", "timed out")
    ):
        return "network_error"
    return "unknown"


def js_date_ms(value: str) -> int | None:
    """The instant ``new Date(value)`` reads, in ms since the epoch, or None where it
    reads NaN (``core/js_date.parse_ms``, which also leaves a few odd strings Bun still
    reads as None)."""
    return js_date.parse_ms(value)


def calculate_date_range_days(start_date: object, end_date: object) -> int | None:
    """Whole days between a tool's ``start_date`` and ``end_date``; 0 for one date."""
    if not isinstance(start_date, str) or not start_date:
        return None
    start = js_date_ms(start_date)
    if start is None:
        return None
    if not isinstance(end_date, str) or not end_date:
        return 0
    end = js_date_ms(end_date)
    if end is None:
        return None
    days = abs(end - start) / _DAY_MS
    # Math.round: halves go up.
    return math.floor(days + 0.5)


def analytics_user_id(actor: UserActor | HouseholdActor) -> str:
    """The id a call is recorded under: the person, or ``hh:<household>``."""
    match actor:
        case UserActor(user_id=user_id):
            return user_id
        case HouseholdActor(household_id=household_id):
            return f"hh:{household_id}"


@dataclass(frozen=True, slots=True)
class AnalyticsRecord:
    user_id: str
    tool_name: str
    success: bool
    duration_ms: int
    invoked_at: datetime
    error_category: str | None = None
    date_range_days: int | None = None
    mcp_session_id: str | None = None


async def insert_tool_analytics(actor: Actor, record: AnalyticsRecord) -> None:
    """Writes ``record`` as ``actor``; a failure is logged and never raised.

    A column the TypeScript server leaves out (``definedColumns``) has no default, so
    writing it as null stores the same row.
    """
    try:
        async with asyncio.timeout(INSERT_TIMEOUT_S):
            await _insert(actor, record)
    except TimeoutError:
        logger.warning(
            "Failed to persist analytics for %s: timed out after %ss",
            record.tool_name,
            INSERT_TIMEOUT_S,
        )
    except Exception as err:
        logger.warning("Failed to persist analytics for %s: %s", record.tool_name, err)


async def _insert(actor: Actor, record: AnalyticsRecord) -> None:
    async with run(actor) as tx:
        await tx.execute(
            "insert into public.tool_analytics (user_id, tool_name, success, "
            "duration_ms, error_category, date_range_days, mcp_session_id, "
            "invoked_at) values (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                record.user_id,
                record.tool_name,
                record.success,
                record.duration_ms,
                record.error_category,
                record.date_range_days,
                record.mcp_session_id,
                record.invoked_at,
            ),
        )


type Outcome[T] = Callable[[T], tuple[bool, str | None]]


async def with_analytics[T](
    tool_name: str,
    handler: Callable[[], Awaitable[T]],
    *,
    actor: UserActor | HouseholdActor,
    session_id: str | None = None,
    args: Mapping[str, Any] | None = None,
    outcome: Outcome[T] | None = None,
    user_id: str | None = None,
) -> T | ToolResult:
    """Runs ``handler``, records one row, and answers a raised error as a tool error.

    ``outcome`` reads a returned result as ``(success, error_category)``, for a tool
    that reports failure in its payload instead of raising (``bulk_import_meals``).
    ``user_id`` overrides the recorded id (``DELETED_ACCOUNT_ANALYTICS_ID``).

    It is refused inside an open ``run`` (``OpenTransactionError``), before the
    handler runs: the row would join the caller's transaction, where a failed or
    timed-out insert aborts it.
    """
    top_level_only(
        "with_analytics",
        "its row would join the caller's transaction, where a failed or timed-out "
        "insert aborts the caller's work.",
    )
    recorded_as = user_id or analytics_user_id(actor)
    start = time.perf_counter()
    invoked_at = clock.now()
    date_range_days = calculate_date_range_days(
        (args or {}).get("start_date"), (args or {}).get("end_date")
    )

    def elapsed_ms() -> int:
        return math.floor((time.perf_counter() - start) * 1000 + 0.5)

    try:
        result = await handler()
    except Exception as err:
        duration_ms = elapsed_ms()
        category = categorize_error(err)
        # The message has no column: this line is the only place it is kept.
        logger.warning(
            "[analytics] %s error=%s %sms user=%s: %s",
            tool_name,
            category,
            duration_ms,
            recorded_as,
            err,
            exc_info=not isinstance(err, ApiError),
        )
        await insert_tool_analytics(
            actor,
            AnalyticsRecord(
                user_id=recorded_as,
                tool_name=tool_name,
                success=False,
                duration_ms=duration_ms,
                invoked_at=invoked_at,
                error_category=category,
                date_range_days=date_range_days,
                mcp_session_id=session_id,
            ),
        )
        if isinstance(err, ApiError):
            return to_tool_result(err)
        return unexpected_tool_result(err)

    duration_ms = elapsed_ms()
    success, reported = outcome(result) if outcome else (True, None)
    if success:
        logger.info(
            "[analytics] %s success %sms user=%s", tool_name, duration_ms, recorded_as
        )
    else:
        logger.warning(
            "[analytics] %s reported-failure=%s %sms user=%s",
            tool_name,
            "unknown" if reported is None else reported,
            duration_ms,
            recorded_as,
        )
    await insert_tool_analytics(
        actor,
        AnalyticsRecord(
            user_id=recorded_as,
            tool_name=tool_name,
            success=success,
            duration_ms=duration_ms,
            invoked_at=invoked_at,
            # ``??``: only a missing category is "unknown"; an empty one stays empty.
            error_category=None
            if success
            else ("unknown" if reported is None else reported),
            date_range_days=date_range_days,
            mcp_session_id=session_id,
        ),
    )
    return result
