"""core/analytics.py: one ``tool_analytics`` row per tool call, as ``withAnalytics``.

The categories are ``apps/server/src/analytics.test.ts``'s cases, one for one; the rows
are checked against real Postgres, written as the caller (row level security lets a
person write only their own rows, the household token only ``hh:<household>``).
"""

import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastmcp.tools.base import ToolResult

from foodable_api.core import analytics
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.analytics import (
    DELETED_ACCOUNT_ANALYTICS_ID,
    analytics_user_id,
    calculate_date_range_days,
    categorize_error,
    with_analytics,
)
from foodable_api.core.db import OpenTransactionError, run
from foodable_api.core.errors import ApiError, Code
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            'logged_at is invalid ("yesterday evening"): unrecognized format. Use '
            '"YYYY-MM-DD" for a date with no known time.',
            "invalid_date_format",
        ),
        (
            "logged_at is in the future (2026-08-27T16:30:49). Log the time the entry "
            "was actually recorded.",
            "invalid_date_format",
        ),
        (
            'logged_at is in the future (2026-08-27T16:30:49). "2026-08-27T16:30:49" '
            "carries no UTC offset and this account has no timezone set, so it was read "
            "as UTC. Set one with set_timezone.",
            "invalid_date_format",
        ),
        ("Invalid date string: 2026-99-99", "invalid_date_format"),
        (
            "Invalid timezone: Mars/Olympus_Mons. Use an IANA identifier like "
            "'America/Los_Angeles' or 'Europe/London'.",
            "invalid_timezone",
        ),
        (
            "5000 kg is outside the plausible body-weight range (20\u2013500 kg / 44\u20131102 "
            "lb). Double-check the number and unit.",
            "invalid_numeric_value",
        ),
        ("Invalid weight value: NaN", "invalid_numeric_value"),
        ("Invalid drink volume (mL): -50", "invalid_numeric_value"),
        (
            "Invalid ABV (expected a percentage between 0 and 100): 250",
            "invalid_numeric_value",
        ),
        (
            "Invalid weight unit: stone. Use 'kg', 'lb', or null to clear.",
            "invalid_param_value",
        ),
        (
            "No weight unit given and no preference set. Pass unit ('kg' or 'lb'), or "
            "set a default first with set_weight_unit.",
            "missing_required_param",
        ),
        ("Failed to update meal: meal not found", "record_not_found"),
        ("Failed to update weight: entry not found", "record_not_found"),
        ("Missing DATABASE_URL", "service_misconfigured"),
        (
            "OFF_USER_AGENT is not configured — Open Food Facts requires a User-Agent "
            "like 'Foodable (you@example.com)'",
            "service_misconfigured",
        ),
        ("@inlinets source not found: src/missing.ts", "internal_asset_error"),
        ("widget source partial not found: shared/missing.js", "internal_asset_error"),
        ("@include cycle: a.html -> b.html -> a.html", "internal_asset_error"),
        ("unknown widget: not-a-real-widget", "internal_asset_error"),
        (
            "getAllMeals: fetched 5 meals but countMeals reported 10 — export would be "
            "truncated",
            "export_error",
        ),
        ("Failed to insert meal: connection reset", "database_error"),
        ("Failed to store token: duplicate key value", "database_error"),
        ("Failed to delete auth codes: connection reset", "database_error"),
        ("Failed to look up meal: connection reset", "database_error"),
        ("Failed to count water: connection reset", "database_error"),
        ("Failed to check existing meals: connection reset", "database_error"),
        ("Failed to save profile: connection reset", "database_error"),
        ("JWT expired", "auth_expired"),
        ("Auth session missing!", "auth_expired"),
        ("Open Food Facts request failed: 429", "rate_limited"),
        ("Open Food Facts request failed: 500", "unknown"),
        ("fetch failed", "network_error"),
        ("connect ECONNREFUSED 127.0.0.1:5432", "network_error"),
        ("The operation was aborted due to timeout", "network_error"),
        ("Cannot read properties of undefined (reading 'x')", "unknown"),
    ],
)
def test_categorizes_errors_as_the_typescript_server(
    message: str, expected: str
) -> None:
    assert categorize_error(RuntimeError(message)) == expected


def test_non_exceptions_fall_back_to_unknown() -> None:
    assert categorize_error("plain string") == "unknown"
    assert categorize_error(42) == "unknown"
    assert categorize_error(RuntimeError("")) == "unknown"


def test_an_api_error_is_categorized_by_its_message() -> None:
    err = ApiError(Code.not_found, "Failed to load food: gone")
    assert categorize_error(err) == "database_error"


def test_the_date_range_is_whole_days_between_start_and_end() -> None:
    assert calculate_date_range_days(None, None) is None
    assert calculate_date_range_days("2026-11-01", None) == 0
    assert calculate_date_range_days("2026-11-01", "2026-11-08") == 7
    assert calculate_date_range_days("2026-11-08", "2026-11-01") == 7
    assert calculate_date_range_days("nonsense", None) is None
    assert calculate_date_range_days("2026-11-01", "nonsense") is None


def test_the_analytics_id_is_the_person_or_the_household() -> None:
    assert analytics_user_id(UserActor(MEMBER_ID, HOUSEHOLD_ID)) == MEMBER_ID
    assert analytics_user_id(HouseholdActor(HOUSEHOLD_ID)) == f"hh:{HOUSEHOLD_ID}"
    assert DELETED_ACCOUNT_ANALYTICS_ID == "[deleted]"


def analytics_rows(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select user_id, tool_name, success, duration_ms >= 0, error_category, "
        "date_range_days, mcp_session_id, invoked_at <= now() "
        "from public.tool_analytics order by invoked_at, tool_name"
    )


async def test_a_success_writes_one_row_as_the_person(real_db: RealDb) -> None:
    seed_household(real_db)

    async def handler() -> str:
        return "ok"

    out = await with_analytics(
        "get_meals",
        handler,
        actor=UserActor(MEMBER_ID, HOUSEHOLD_ID),
        session_id="session-1",
        args={"start_date": "2026-11-01", "end_date": "2026-11-03"},
    )
    assert out == "ok"
    assert analytics_rows(real_db) == [
        (MEMBER_ID, "get_meals", True, True, None, 2, "session-1", True)
    ]


async def test_the_household_token_writes_under_hh(real_db: RealDb) -> None:
    seed_household(real_db)

    async def handler() -> int:
        return 1

    await with_analytics("get_fridge", handler, actor=HouseholdActor(HOUSEHOLD_ID))
    assert analytics_rows(real_db) == [
        (f"hh:{HOUSEHOLD_ID}", "get_fridge", True, True, None, None, None, True)
    ]


async def test_a_reported_failure_is_a_failure_with_its_category(
    real_db: RealDb,
) -> None:
    seed_household(real_db)

    async def handler() -> dict[str, bool]:
        return {"ok": False}

    out = await with_analytics(
        "bulk_import_meals",
        handler,
        actor=UserActor(MEMBER_ID, HOUSEHOLD_ID),
        outcome=lambda result: (result["ok"], "import_rejected"),
    )
    assert out == {"ok": False}
    assert analytics_rows(real_db)[0][:5] == (
        MEMBER_ID,
        "bulk_import_meals",
        False,
        True,
        "import_rejected",
    )


async def test_a_reported_failure_without_a_category_is_unknown(
    real_db: RealDb,
) -> None:
    seed_household(real_db)

    async def handler() -> None:
        return None

    await with_analytics(
        "x",
        handler,
        actor=UserActor(MEMBER_ID, HOUSEHOLD_ID),
        outcome=lambda _: (False, None),
    )
    assert analytics_rows(real_db)[0][4] == "unknown"


async def test_a_raised_error_is_recorded_and_becomes_the_tool_s_error_text(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    seed_household(real_db)

    async def handler() -> None:
        raise RuntimeError("Failed to insert meal: connection reset")

    with caplog.at_level(logging.WARNING, logger="foodable.analytics"):
        out = await with_analytics(
            "log_meal", handler, actor=UserActor(MEMBER_ID, HOUSEHOLD_ID)
        )
    assert isinstance(out, ToolResult)
    assert out.is_error is True
    assert (
        getattr(out.content[0], "text", None)
        == "Error: Failed to insert meal: connection reset"
    )
    assert analytics_rows(real_db)[0][:5] == (
        MEMBER_ID,
        "log_meal",
        False,
        True,
        "database_error",
    )
    assert "[analytics] log_meal error=database_error" in caplog.text


async def test_an_api_error_reads_as_its_detail(real_db: RealDb) -> None:
    seed_household(real_db)

    async def handler() -> None:
        raise ApiError(Code.not_found, "Meal not found")

    out = await with_analytics(
        "update_meal", handler, actor=UserActor(MEMBER_ID, HOUSEHOLD_ID)
    )
    assert isinstance(out, ToolResult)
    assert getattr(out.content[0], "text", None) == "Error: Meal not found"
    assert analytics_rows(real_db)[0][4] == "record_not_found"


async def test_a_failed_insert_never_fails_the_tool(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    seed_household(real_db)

    async def handler() -> str:
        return "ok"

    # Row level security refuses a row under someone else's id: logged, swallowed.
    with caplog.at_level(logging.WARNING, logger="foodable.analytics"):
        out = await with_analytics(
            "get_meals",
            handler,
            actor=UserActor(MEMBER_ID, HOUSEHOLD_ID),
            user_id="someone",
        )
    assert out == "ok"
    assert analytics_rows(real_db) == []
    assert "Failed to persist analytics for get_meals" in caplog.text


async def test_the_deleted_account_sentinel_is_written_by_the_person(
    real_db: RealDb,
) -> None:
    seed_household(real_db)

    async def handler() -> str:
        return "gone"

    await with_analytics(
        "delete_account",
        handler,
        actor=UserActor(MEMBER_ID, HOUSEHOLD_ID),
        user_id=DELETED_ACCOUNT_ANALYTICS_ID,
    )
    assert analytics_rows(real_db)[0][:2] == ("[deleted]", "delete_account")


async def test_invoked_at_is_stored_at_millisecond_precision_as_typescript_does(
    real_db: RealDb,
) -> None:
    seed_household(real_db)

    async def handler() -> str:
        return "ok"

    for _ in range(5):
        await with_analytics(
            "get_meals", handler, actor=UserActor(MEMBER_ID, HOUSEHOLD_ID)
        )
    # new Date().toISOString() holds whole milliseconds; five wall-clock reads that all
    # land on one by chance would be a one-in-10^15 event.
    assert (
        real_db.rows(
            "select extract(microseconds from invoked_at)::bigint % 1000 "
            "from public.tool_analytics"
        )
        == [(0,)] * 5
    )


async def test_an_empty_reported_category_stays_empty_as_with_typescript_s_nullish_rule(
    real_db: RealDb,
) -> None:
    seed_household(real_db)

    async def handler() -> None:
        return None

    await with_analytics(
        "x",
        handler,
        actor=UserActor(MEMBER_ID, HOUSEHOLD_ID),
        outcome=lambda _: (False, ""),
    )
    assert analytics_rows(real_db)[0][4] == ""


async def test_a_struggling_database_holds_the_answer_only_briefly(
    real_db: RealDb,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_household(real_db)
    monkeypatch.setattr(analytics, "INSERT_TIMEOUT_S", 0.3)

    async def handler() -> str:
        return "ok"

    # Another session holds the table, so the insert waits on its lock.
    with psycopg.connect(real_db.owner_url) as blocker:
        blocker.execute("lock table public.tool_analytics in access exclusive mode")
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="foodable.analytics"):
            out = await with_analytics(
                "get_meals", handler, actor=UserActor(MEMBER_ID, HOUSEHOLD_ID)
            )
        waited = time.monotonic() - started
        blocker.rollback()
    assert out == "ok"
    assert waited < 2
    assert "Failed to persist analytics for get_meals: timed out" in caplog.text
    assert analytics_rows(real_db) == []


async def test_with_analytics_inside_an_open_run_is_refused_and_leaves_the_run_whole(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    actor = UserActor(MEMBER_ID, HOUSEHOLD_ID)
    ran: list[str] = []

    async def handler() -> str:
        ran.append("ran")
        return "ok"

    async with run(actor) as tx:
        with pytest.raises(OpenTransactionError, match="with_analytics"):
            # Recorded under another id, row level security would refuse the insert
            # and abort the caller's transaction.
            await with_analytics("x", handler, actor=actor, user_id=OWNER_ID)
        # The caller's transaction still works.
        assert await tx.rows("select 1 as one") == [{"one": 1}]
    assert ran == []
    assert real_db.scalar("select count(*) from public.tool_analytics") == 0


# What ``new Date(s)`` reads, asked of bun at test time. QA's cases come first; the
# rest are what an agent might send, and edge cases of both of JavaScriptCore's parsers.
QA_READ_AS_A_DATE = ["2026/11/01", "Nov 1, 2026", "2026-11", "2026", "+002026-11-01"]
QA_READ_AS_NAN = ["20261101", "2026-W45-1"]
MORE_DATE_STRINGS = [
    "2026-11-01",
    "2026-11-08",
    "2026-11-01T10:00",
    "2026-11-01T10:00Z",
    "2026-11-01t10:00z",
    "2026-11-01T10:00:00.123456Z",
    "2026-11-01T10:00:00.1234",
    "2026-11-01T23:59:59.1",
    "2026-11-01T10:00+05:30",
    "2026-11-01T10:00+0530",
    "2026-11-01T10:00:00-05:30",
    "2026-11-01T10:00-00:00",
    "2026-11-01T10:00:00+23:59",
    "2026-11-01Z",
    "2026-11-01T24:00",
    "2026-11-01T24:00:00.000",
    "2026-02-29",
    "2026-02-30",
    "2026-02-31",
    "2026-11-31",
    "2027-02-29",
    "+002026",
    "+002026-11",
    "0099-01-01",
    "9999-12-31",
    "9999-12-31T23:59:59.999Z",
    "1970-01-01T00:00:00Z",
    "2026/1/1",
    "2026/11/1",
    "2026/02/30",
    "2026/02/31",
    "2026/11-01",
    "2026-11/01",
    "2026-1-1",
    "2026-1-01",
    "2026-01-1",
    "11/01/2026",
    "11/1/2026",
    "1/1/2026",
    "01/1/2026",
    "11/31/2026",
    "2/29/2027",
    "Nov 1 2026",
    "nov 1, 2026",
    "NOV 1, 2026",
    "Nov. 1, 2026",
    "nov. 1 2026",
    "November 1, 2026",
    "Sept 1, 2026",
    "Sep 1, 2026",
    "Jun 1, 2026",
    "June 1, 2026",
    "Nov 1,2026",
    "Nov  1, 2026",
    "Nov 01, 2026",
    "Nov 31, 2026",
    "Feb 30, 2026",
    "1 Nov 2026",
    "1 November 2026",
    "1 Nov, 2026",
    "1 Jan 2026",
    "Dec 31, 9999",
    # NaN in TypeScript
    "",
    "nonsense",
    "2026-13-01",
    "2026-00-10",
    "2026-11-00",
    "2026-02-32",
    "2026-11-01T10",
    "2026-11-01T1:00",
    "2026-11-01T10:60",
    "2026-11-01T10:00:60",
    "2026-11-01T24:00:01",
    "2026-11-01T24:00:00.001",
    "2026-11-01T23:59:59.",
    "2026-11-01T10:00:00.Z",
    "2026-11-01T10:00:00,5Z",
    "2026-11-01T10:00:00GMT",
    "2026-11-01T10:00:00+24:00",
    "2026-11-01T10:00:00+05:60",
    "2026-11-01T10:00:00.000+05",
    "2026-11-01+05:30",
    "2026-11+05:30",
    "2026-11-01T00:00:00.000+00:00Z",
    "2026-11-01T10:00:00Z junk",
    "2026/13/01",
    "2026/11/00",
    "2026/02/32",
    "13/01/2026",
    "26/11/01",
    "Ju 1, 2026",
    "Nov 0, 2026",
    "Feb 32, 2026",
    "\uff11\uff12",
    # Read by TypeScript in ways the api leaves alone (it answers None).
    "12",
    "1",
    "0",
    "-1",
    " 2026-11-01",
    "2026-11-01 ",
    "2026/11/01 10:00",
    "2026.11.01",
    "01.11.2026",
    "Nov 2026",
    "2026 Nov 1",
    "Sun Nov 01 2026",
    "Tue, 01 Nov 2026 10:00:00 GMT",
    "Jan 1, 0001",
    "1/1/99",
    "99-01-01",
    "-000000-01-01",
    "0000-01-01",
    "+275760-09-13",
    "+010000-01-01",
    "-002026-11-01",
    "Novx 1, 2026",
    "2026/11/01/",
    "001/1/2026",
    "2026/001/1",
]
# A date and a time with a space between them, as a model sends "2026-11-30 00:00":
# the value Bun's ``new Date`` gives in UTC (the zone both containers run in), pinned.
SPACED_FROM_BUN = {
    "2026-11-30 00:00": 1795996800000,
    "2026-11-30 00:00:00": 1795996800000,
    "2026-11-30 10:20:30.5": 1796034030500,
    "2026-11-30 10:20:30.123456": 1796034030123,
    "2026-11-30 10:20:30.9999": 1796034030999,
    "2026-11-30 10:00:00.12345678901234567890": 1796032800123,
    "2026-11-30 10:20Z": 1796034000000,
    "2026-11-30 10:20:30Z": 1796034030000,
    "2026-11-30 10:20:30.3Z": 1796034030300,
    "2026-11-30 10:00z": 1796032800000,
    "2026-11-30 10:00:00.000z": 1796032800000,
    "2000-10-08 19:56-0800": 971063760000,
    "2000-10-08 19:56-08:00": 971063760000,
    "2000-10-08 19:56:07+0530": 971015167000,
    "2000-10-08 19:56:07.25+05:30": 971015167250,
    "2026-11-30 10:00-00:00": 1796032800000,
    "2026-11-30 10:00-0000": 1796032800000,
    "2026-11-30 10:00+2359": 1795946460000,
    "2026-11-30 10:00:00.5+0100": 1796029200500,
    "2026-11-30 10:00:00.5-01:30": 1796038200500,
    "2026-11-30 10:20:30.12+01:00": 1796030430120,
    "  2026-11-30 10:20  ": 1796034000000,
    "\t2026-11-30 10:20:30Z\n": 1796034030000,
    " \t\r\n2026-11-30 10:00 \f\n": 1796032800000,
    " 2026-11-30 10:00+01:00 ": 1796029200000,
    "2026-11-30 10:00Z ": 1796032800000,
    "2026-11-30 24:00": 1796083200000,
    "2026-11-30 24:00:00.000": 1796083200000,
    "2026-02-30 10:00": 1772445600000,
    "2026-02-31 10:00": 1772532000000,
}
# Read as NaN by Bun, None by the api.
SPACED_NAN = [
    "2026-11-30 10:20:30.",
    "2026-11-30 10:00:00.Z",
    "2026-11-30 10:00.5",
    "2026-11-30 23:60",
    "2026-11-30 10:20:60",
    "2026-11-30 10:20:61",
    "2026-11-30 24:01",
    "2026-11-30 24:00:00.001",
    "2026-11-30 24:00:01",
    "2026-02-32 10:00",
    "2026-11-00 10:00",
    "2026-13-01 10:00",
    "2026-00-01 10:00",
    "2026-11-30 10:00UTC",
    "2026-11-30 10:00+01:00:00",
    "2026-11-30 10:00+05:60",
    "2026-11-30 10:00+99:99",
    "2026-11-30 10:00+01000",
    "2026-11-30 10:00Zjunk",
    "\u000b2026-11-30 10:00\u000b",
    "\u20282026-11-30 10:00\u2028",
]
# Read by Bun, left alone (None) by the api: the known gap of the spaced form.
SPACED_LEFT_TO_NONE = [
    "2026-11-30 1:00",
    "2026-11-30 10:0",
    "2026-11-30  10:00",
    "2026-11-30\u00a010:00",
    "2026-1-3 10:00",
    "2026-11-30 10:00+2400",
    "2026-11-30 10:00+24:00",
    "2026-11-30 10:00+0560",
    "2026-11-30 10:00+9999",
    "2026-11-30 10:00+05",
    "2026-11-30 10:00+5",
    "2026-11-30 10:00+01:0",
    "2026-11-30 10:00+010",
    "2026-11-30 10:00 GMT",
    "2000-10-08 19:56 -0800",
    "2000-10-08 19:56 Z",
    "2026-11-30 10:00:00 +0100",
    "2026-11-30 10:00:00.5 Z",
    "2026-11-30 12:00 am",
    "2026-11-30 10:00:00:00",
    "0099-11-30 10:00",
    "0999-12-31 10:00",
    "\u00a02026-11-30 10:00",
    "2026-11-30 10:00\u3000",
    "\ufeff2026-11-30 10:00",
    "\u000b2026-11-30 10:00",
]


def test_spaced_date_times_give_bun_s_number(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        got = {s: analytics.js_date_ms(s) for s in SPACED_FROM_BUN}
        never = [s for s in SPACED_NAN + SPACED_LEFT_TO_NONE if analytics.js_date_ms(s)]
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()
    assert got == SPACED_FROM_BUN
    assert never == []
    assert calculate_date_range_days("2026-11-30 00:00", "2026-12-07 00:00") == 7


LEFT_TO_NONE = {
    "12",
    "1",
    "0",
    "-1",
    " 2026-11-01",
    "2026-11-01 ",
    "2026/11/01 10:00",
    "2026.11.01",
    "01.11.2026",
    "Nov 2026",
    "2026 Nov 1",
    "Sun Nov 01 2026",
    "Tue, 01 Nov 2026 10:00:00 GMT",
    "Jan 1, 0001",
    "1/1/99",
    "99-01-01",
    "-000000-01-01",
    "0000-01-01",
    "+275760-09-13",
    "+010000-01-01",
    "-002026-11-01",
    "Novx 1, 2026",
    "2026/11/01/",
    "001/1/2026",
    "2026/001/1",
}

TS_DATES = """
const strings = JSON.parse(process.env.FOODABLE_DATES);
console.log(JSON.stringify(strings.map((s) => {
    const ms = new Date(s).getTime();
    return Number.isNaN(ms) ? null : ms;
})));
"""


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Kolkata"])
def test_dates_are_read_as_typescript_s_new_date_reads_them(
    zone: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bun = shutil.which("bun")
    if bun is None:
        if os.environ.get("CI"):
            pytest.fail("bun is needed to compare dates with TypeScript")
        pytest.skip("bun is not installed")
    strings = [
        *QA_READ_AS_A_DATE,
        *QA_READ_AS_NAN,
        *MORE_DATE_STRINGS,
        *SPACED_FROM_BUN,
        *SPACED_NAN,
        *SPACED_LEFT_TO_NONE,
    ]
    left_to_none = LEFT_TO_NONE | set(SPACED_LEFT_TO_NONE)
    # A date-time without an offset is local time in both: the same zone for both.
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        done = subprocess.run(
            [bun, "--no-env-file", "-e", TS_DATES],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "TZ": zone,
                "FOODABLE_DATES": json.dumps(strings),
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        ts = dict(
            zip(strings, json.loads(done.stdout.strip().split("\n")[-1]), strict=True)
        )
        api = {s: analytics.js_date_ms(s) for s in strings}
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()
    for s in QA_READ_AS_A_DATE:
        assert ts[s] is not None
    for s in QA_READ_AS_NAN:
        assert ts[s] is None
    # Never a number where TypeScript has none.
    assert [s for s in strings if ts[s] is None and api[s] is not None] == []
    # Everything else the same, but for the forms the api leaves alone.
    assert {s: api[s] for s in strings if s not in left_to_none} == {
        s: ts[s] for s in strings if s not in left_to_none
    }
    assert [s for s in left_to_none if api[s] is not None] == []
    # Each listed gap is one TypeScript does read.
    assert [s for s in left_to_none if ts[s] is None] == []
    for s in SPACED_NAN:
        assert ts[s] is None
    # And the column: the range between two such dates.
    assert calculate_date_range_days("2026/11/01", "Nov 8, 2026") == 7
    assert calculate_date_range_days("20261101", None) is None
