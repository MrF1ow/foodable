"""core/clock.py: the wall clock, the frozen parity instant, and where the seams apply."""

import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg import sql

from foodable_api.core.clock import (
    PARITY_IDS_ENV,
    PARITY_NOW_ENV,
    PARITY_RUN_ENV,
    TEST_SHIFT_ENV,
    ParitySeamError,
    assert_parity_seams_allowed,
    frozen_now,
    now,
    now_ms,
    parity_allowed,
    pin_for_tests,
    pinned,
)
from tests.support.pg import TempPostgres, copy_database


@pytest.fixture(autouse=True)
def _no_parity_instant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PARITY_NOW_ENV, raising=False)


def test_with_no_parity_env_set_it_is_the_wall_clock_at_millisecond_precision() -> None:
    before = int(time.time() * 1000)
    read = now()
    read_ms = now_ms()
    after = int(time.time() * 1000) + 1
    assert read.tzinfo is UTC
    assert read.microsecond % 1000 == 0
    assert before <= int(read.timestamp() * 1000) <= after
    assert before <= read_ms <= after


def test_a_parity_instant_freezes_every_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-11-30T09:00:00.000Z")
    first = now()
    time.sleep(0.005)
    assert first == datetime(2026, 11, 30, 9, tzinfo=UTC)
    assert now() == first
    # Date.parse("2026-11-30T09:00:00.000Z") in bun.
    assert now_ms() == 1_796_029_200_000


def test_frozen_now_is_the_parity_instant_and_none_on_the_wall_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert frozen_now() is None
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-11-30T09:00:00.000Z")
    assert frozen_now() == datetime(2026, 11, 30, 9, tzinfo=UTC)


def test_the_instant_is_read_at_each_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-11-30T09:00:00.000Z")
    assert now() == datetime(2026, 11, 30, 9, tzinfo=UTC)
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-12-07T09:00:00.000Z")
    assert now() == datetime(2026, 12, 7, 9, tzinfo=UTC)


def test_an_instant_with_an_offset_is_the_same_moment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-11-30T04:00:00.123-05:00")
    assert now() == datetime(2026, 11, 30, 9, 0, 0, 123_000, tzinfo=UTC)


@pytest.mark.parametrize("value", ["next monday", "2026-11-30T09:00:00"])
def test_a_value_that_is_not_an_instant_fails_loudly(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, value)
    with pytest.raises(ValueError, match=PARITY_NOW_ENV):
        now()


def test_an_empty_value_is_the_same_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, "")
    assert abs(now_ms() - time.time() * 1000) < 1000


def test_the_seams_are_ignored_outside_a_test_or_a_parity_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-11-30T09:00:00.000Z")
    monkeypatch.delenv("PYTEST_VERSION", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv(PARITY_RUN_ENV, raising=False)
    assert abs(now_ms() - time.time() * 1000) < 1000


@pytest.mark.parametrize(
    ("env", "allowed"),
    [
        ({}, False),
        ({"APP_ENV": "local"}, False),
        ({"APP_ENV": "test"}, True),
        ({"PYTEST_VERSION": "9.2.0"}, True),
        ({PARITY_RUN_ENV: "1"}, True),
        ({PARITY_RUN_ENV: "true"}, False),
        ({"APP_ENV": "production", PARITY_RUN_ENV: "1"}, False),
        ({"NODE_ENV": "production", "APP_ENV": "test"}, False),
        ({"APP_ENV": "production", "PYTEST_VERSION": "9.2.0"}, False),
        # Only APP_ENV says where the process runs (I18): no platform variable.
        ({"APP_ENV": "test", "PLATFORM_ENVIRONMENT": "production"}, True),
    ],
)
def test_where_the_seams_may_take_effect(env: dict[str, str], allowed: bool) -> None:
    assert parity_allowed(env) is allowed


def test_a_parity_variable_where_the_seams_may_not_apply_stops_the_boot() -> None:
    assert_parity_seams_allowed({"APP_ENV": "production"})
    assert_parity_seams_allowed({"APP_ENV": "test", PARITY_IDS_ENV: "1"})
    with pytest.raises(ParitySeamError, match=f"{PARITY_NOW_ENV} is set"):
        assert_parity_seams_allowed(
            {"APP_ENV": "production", PARITY_NOW_ENV: "2026-11-30T09:00:00Z"}
        )
    with pytest.raises(
        ParitySeamError, match=f"{PARITY_IDS_ENV} and {PARITY_RUN_ENV} are set"
    ):
        assert_parity_seams_allowed(
            {"APP_ENV": "production", PARITY_IDS_ENV: "0", PARITY_RUN_ENV: "1"}
        )


def test_a_test_clock_shift_moves_the_wall_clock_by_whole_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TEST_SHIFT_ENV, "400")
    ahead = now() - datetime.now(UTC)
    assert timedelta(days=400) - timedelta(seconds=1) < ahead <= timedelta(days=400)
    monkeypatch.setenv(TEST_SHIFT_ENV, "next week")
    with pytest.raises(ValueError, match=TEST_SHIFT_ENV):
        now()


def test_a_pinned_clock_starts_at_its_instant_and_ticks_whatever_the_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TEST_SHIFT_ENV, "7")
    at = datetime(2026, 12, 5, 12, tzinfo=UTC)
    pin_for_tests(at)
    try:
        first = now()
        time.sleep(0.02)
        second = now()
        assert pinned() == at
        assert at <= first < second < at + timedelta(seconds=5)
    finally:
        pin_for_tests(None)
    assert pinned() is None
    assert now() - datetime.now(UTC) > timedelta(days=6)


def test_the_test_seams_are_refused_outside_a_test() -> None:
    with pytest.raises(ParitySeamError, match=TEST_SHIFT_ENV):
        assert_parity_seams_allowed({"APP_ENV": "production", TEST_SHIFT_ENV: "1"})


# ---- A test database tells the time the api's clock tells (``follow_test_clock``):
# the api and TypeScript stamp rows with SQL ``now()`` as well as with that clock
# and compare the two, so a test pinned to a recorded day must find that day in
# Postgres too, and a test moved by ``FOODABLE_TEST_CLOCK_SHIFT`` the moved day.

CLOSE = timedelta(seconds=30)


def _database_now(pg: TempPostgres, template: str) -> tuple[datetime, datetime, str]:
    name = copy_database(pg, template, "clock")
    try:
        with psycopg.connect(pg.url_for("postgres", name), autocommit=True) as conn:
            conn.execute(
                "create table public.stamped (n int, at timestamptz default now())"
            )
            conn.execute("insert into public.stamped (n) values (1)")
            row = conn.execute(
                "select now(), (select at from public.stamped)"
            ).fetchone()
            assert row is not None
            conn.execute("set search_path = pg_catalog")
            default = conn.execute(
                "select pg_get_expr(d.adbin, d.adrelid) from pg_attrdef d "
                "join pg_class c on c.oid = d.adrelid "
                "where c.relname = 'agent_actions' "
                "and pg_get_expr(d.adbin, d.adrelid) like '%now()%'"
            ).fetchone()
            assert default is not None
            return row[0], row[1], str(default[0])
    finally:
        with pg.admin() as conn:
            conn.execute(
                sql.SQL("drop database if exists {} with (force)").format(
                    sql.Identifier(name)
                )
            )


@pytest.fixture
def unpinned() -> Iterator[None]:
    was = pinned()
    pin_for_tests(None)
    try:
        yield
    finally:
        if was is not None:
            pin_for_tests(was)


def test_a_pinned_test_finds_the_pinned_day_in_its_database(
    pg: TempPostgres, migrated_core_template: str, unpinned: None
) -> None:
    pin_for_tests(datetime(2026, 12, 5, 12, tzinfo=UTC))
    try:
        db_now, stamped, default = _database_now(pg, migrated_core_template)
        assert abs(db_now - now()) < CLOSE
        # a row the database stamps itself, through a column default
        assert abs(stamped - now()) < CLOSE
        assert default == "public.now()"
    finally:
        pin_for_tests(None)


def test_a_test_moved_by_days_finds_the_moved_day_in_its_database(
    pg: TempPostgres,
    migrated_core_template: str,
    unpinned: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TEST_SHIFT_ENV, "400")
    db_now, stamped, _ = _database_now(pg, migrated_core_template)
    later = datetime.now(UTC) + timedelta(days=400)
    assert abs(db_now - later) < CLOSE
    assert abs(stamped - later) < CLOSE
