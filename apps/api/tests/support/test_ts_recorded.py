"""The recorded TypeScript answers' own rules: a key holds nothing a checkout or a
machine changes, a replay refuses a database that is not the one TS saw, and an
instant the database held is matched by its value, not its place."""

import json
import shutil
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.support import ts_recorded
from tests.support.ts_recorded import (
    REPO_ROOT,
    Run,
    days_after,
    db_ids,
    digests,
    machine_specific,
    match_by_rows,
    match_by_value,
    moved,
    replay_run,
    row_instants,
    same_database,
)


def test_a_key_naming_this_checkout_a_handed_port_or_a_database_is_refused() -> None:
    for text in (
        f'{{"script": "{REPO_ROOT}/apps/api/tests/fixtures/off/search.json"}}',
        '{"origin": "http://127.0.0.1:43877"}',
        '{"url": "postgresql://postgres@127.0.0.1:5432/kitchen_1"}',
        f'{{"host": "{socket.gethostname()}"}}',
    ):
        assert machine_specific(text), text


def test_what_every_checkout_shares_is_a_fine_key() -> None:
    for text in (
        '{"off": "tests/fixtures/off", "api": "<outside the key>"}',
        '{"origin": "http://localhost:3000"}',
        '{"db": "postgres://unused"}',
        '{"day": "2026-12-05", "logged_at": "2026-12-05T12:00:00.000Z"}',
    ):
        assert machine_specific(text) == [], text


def _run(began: datetime) -> Run:
    return Run(began, began, (began, began), (began, began))


def test_instants_are_matched_by_value_whatever_their_order() -> None:
    recorded = datetime(2026, 12, 5, 12, tzinfo=UTC)
    replay = recorded + timedelta(days=400)
    was = [recorded + timedelta(seconds=s) for s in (1, 30, 90)]
    # This run's database lists them in another order, and holds a fixed instant
    # both runs share.
    fixed = datetime(2026, 7, 1, 8, tzinfo=UTC)
    now = [replay + timedelta(seconds=s) for s in (90, 1, 30)] + [fixed]
    matched = match_by_value([*was, fixed], _run(recorded), now, _run(replay))
    assert matched == {
        was[0]: now[1],
        was[1]: now[2],
        was[2]: now[0],
        fixed: fixed,
    }


def test_an_instant_with_no_match_fails_the_replay() -> None:
    recorded = datetime(2026, 12, 5, 12, tzinfo=UTC)
    replay = recorded + timedelta(days=1)
    with pytest.raises(pytest.fail.Exception, match="holds other times"):
        match_by_value(
            [recorded + timedelta(seconds=5)],
            _run(recorded),
            [replay + timedelta(hours=3)],
            _run(replay),
        )


def test_a_database_that_is_not_the_one_ts_saw_fails_the_replay() -> None:
    ids = ["00000000-0000-4000-8000-000000000001"]
    seen = {
        "water_logs": [
            '{"id": "00000000-0000-4000-8000-000000000001", "amount_ml": 330, '
            '"logged_at": "2026-12-05T12:00:01.5+00:00"}'
        ]
    }
    # The same row on another day, with a fresh id: the same database.
    later = {
        "water_logs": [
            '{"id": "00000000-0000-4000-8000-000000000009", "amount_ml": 330, '
            '"logged_at": "2027-01-09T12:00:01.7+00:00"}'
        ]
    }
    same_database(
        digests(seen, ids), digests(later, ["00000000-0000-4000-8000-000000000009"])
    )
    # The api wrote 331 instead of 330: TS's recorded answer no longer stands.
    wrong = {"water_logs": [later["water_logs"][0].replace("330", "331")]}
    with pytest.raises(pytest.fail.Exception, match="differs from the one TS saw"):
        same_database(
            digests(seen, ids),
            digests(wrong, ["00000000-0000-4000-8000-000000000009"]),
        )


def test_a_recorded_call_off_the_pinned_clock_fails() -> None:
    assert ts_recorded.clock.pinned() is None
    with pytest.raises(pytest.fail.Exception, match="ran on the real clock"):
        ts_recorded.anchors()


def test_typescript_tells_the_pinned_clocks_time_while_recording(
    tmp_path: Path,
) -> None:
    if shutil.which("bun") is None:
        pytest.skip("bun is not installed")
    at = datetime(2026, 12, 5, 12, tzinfo=UTC)
    ts_recorded.clock.pin_for_tests(at)
    try:
        told = json.loads(
            ts_recorded.run_bun(
                "console.log(JSON.stringify([new Date().toISOString(), Date.now(),"
                " new Date(0).toISOString()]))",
                cwd=tmp_path,
                env={},
            )
        )
    finally:
        ts_recorded.clock.pin_for_tests(None)
    close = timedelta(seconds=30)
    assert abs(datetime.fromisoformat(told[0]) - at) < close
    assert abs(datetime.fromtimestamp(told[1] / 1000, UTC) - at) < close
    assert told[2] == "1970-01-01T00:00:00.000Z"


def test_two_times_one_millisecond_apart_may_be_one_time_on_replay() -> None:
    recorded = datetime(2026, 12, 5, 12, tzinfo=UTC)
    replay = recorded + timedelta(days=7)
    was = [recorded + timedelta(milliseconds=40), recorded + timedelta(milliseconds=65)]
    # This run stamped both rows in the same millisecond.
    now = [replay + timedelta(milliseconds=52)]
    matched = match_by_value(was, _run(recorded), now, _run(replay))
    assert matched == {was[0]: now[0], was[1]: now[0]}


def test_how_long_a_call_took_is_not_part_of_the_database_ts_saw() -> None:
    def seen(ms: int) -> dict[str, list[str]]:
        return {
            "tool_analytics": [f'{{"tool_name": "log_water", "duration_ms": {ms}}}']
        }

    same_database(digests(seen(12), []), digests(seen(31), []))


def test_a_password_hash_is_a_random_value_like_any_other() -> None:
    def seen(salted: str) -> dict[str, list[str]]:
        return {"users": [f'{{"email": "a@b.test", "password_hash": "{salted}"}}']}

    same_database(
        digests(
            seen(
                "$argon2id$v=19$m=65536,t=2,p=1$c2FsdHNhbHQ$aGFzaGhhc2hoYXNoaGFzaGhhc2g"
            ),
            [],
        ),
        digests(
            seen(
                "$argon2id$v=19$m=65536,t=2,p=1$b3RoZXJzYWx0$b3RoZXJoYXNob3RoZXJoYXNob3Ro"
            ),
            [],
        ),
    )


def test_calls_a_rate_limiter_counted_across_a_second_boundary_are_the_same_calls() -> (
    None
):
    one_bucket = {
        "rate_limit_buckets": [
            '{"key": "login:1.2.3.4", "window_start": "2026-12-05T12:00:01+00:00", "count": 2}'
        ]
    }
    two_buckets = {
        "rate_limit_buckets": [
            '{"key": "login:1.2.3.4", "window_start": "2026-12-12T12:00:01+00:00", "count": 1}',
            '{"key": "login:1.2.3.4", "window_start": "2026-12-12T12:00:02+00:00", "count": 1}',
        ]
    }
    same_database(digests(one_bucket, []), digests(two_buckets, []))
    three_calls = {
        "rate_limit_buckets": [
            two_buckets["rate_limit_buckets"][0].replace('"count": 1', '"count": 2'),
            two_buckets["rate_limit_buckets"][1],
        ]
    }
    with pytest.raises(pytest.fail.Exception, match="differs from the one TS saw"):
        same_database(digests(one_bucket, []), digests(three_calls, []))


def test_a_date_at_the_end_of_the_calendar_is_no_days_after_a_call() -> None:
    start = datetime(2026, 12, 5, 12, tzinfo=UTC)
    assert days_after(datetime.min.replace(tzinfo=UTC), start, start) is None
    assert days_after(start + timedelta(days=1), start, start) == 1


def test_each_instant_is_matched_by_the_row_that_holds_it() -> None:
    ids = ["00000000-0000-4000-8000-000000000001"]
    recorded = datetime(2026, 12, 5, 12, tzinfo=UTC)
    replay = recorded + timedelta(days=7)

    def at(base: datetime, ms: int) -> str:
        return (base + timedelta(milliseconds=ms)).isoformat()

    # Two rows written a millisecond apart: the undone action and the row it
    # restored. This run stamped them in the other order, closer to the other's
    # time than to its own.
    then = {
        "agent_actions": [
            f'{{"tool": "delete_water", "created_at": "{at(recorded, 10)}"}}'
        ],
        "water_logs": [f'{{"amount_ml": 330, "created_at": "{at(recorded, 11)}"}}'],
    }
    now = {
        "agent_actions": [
            f'{{"tool": "delete_water", "created_at": "{at(replay, 12)}"}}'
        ],
        "water_logs": [f'{{"amount_ml": 330, "created_at": "{at(replay, 9)}"}}'],
    }
    matched = match_by_rows(
        row_instants(then, ids), _run(recorded), row_instants(now, ids), _run(replay)
    )
    assert matched == {
        recorded + timedelta(milliseconds=10): replay + timedelta(milliseconds=12),
        recorded + timedelta(milliseconds=11): replay + timedelta(milliseconds=9),
    }


def test_alike_rows_get_their_labels_in_time_order_whatever_order_postgres_scans() -> (
    None
):
    def carton(id_: str, ms: int) -> str:
        return (
            f'{{"id": "{id_}", "food_id": "{FOOD}", "amount": 1, '
            f'"created_at": "2026-12-05T12:00:00.{ms:03d}+00:00"}}'
        )

    def moved(id_: str, item: str, ms: int) -> str:
        return (
            f'{{"id": "{id_}", "fridge_item_id": "{item}", "delta": 1, '
            f'"created_at": "2026-12-05T12:00:00.{ms:03d}+00:00"}}'
        )

    first, second = (
        "00000000-0000-4000-8000-0000000000a1",
        "00000000-0000-4000-8000-0000000000a2",
    )
    m1, m2 = (
        "00000000-0000-4000-8000-0000000000b1",
        "00000000-0000-4000-8000-0000000000b2",
    )
    recorded = {
        "fridge_items": [carton(first, 10), carton(second, 20)],
        "stock_movements": [moved(m1, first, 11), moved(m2, second, 21)],
    }
    # Another run scans the cartons the other way round, the movements not.
    replayed = {
        "fridge_items": [carton(second, 20), carton(first, 10)],
        "stock_movements": [moved(m1, first, 11), moved(m2, second, 21)],
    }
    same_database(
        digests(recorded, db_ids(recorded, [])),
        digests(replayed, db_ids(replayed, [])),
    )


FOOD = "00000000-0000-4000-8000-0000000000f0"


def test_stamps_a_millisecond_apart_keep_their_order_on_a_fast_replay() -> None:
    """TS took two seconds; a replay reads a file. Rows TS stamped one after
    another (four agent actions) keep their order in the replay's span."""
    began = datetime(2026, 12, 5, 12, tzinfo=UTC)
    recorded = Run(
        began,
        began,
        (began, began + timedelta(seconds=2)),
        (began, began + timedelta(seconds=2)),
    )
    stamps = [began + timedelta(milliseconds=1000 + n) for n in range(4)]
    text = json.dumps([a.isoformat() for a in stamps])
    now = (datetime.now(UTC), ts_recorded.clock.now())
    replay = replay_run(now[0], now[1], now, recorded)
    out = [
        datetime.fromisoformat(a) for a in json.loads(moved(text, recorded, replay, {}))
    ]
    assert out == sorted(out)
    assert len(set(out)) == len(out)


def test_a_row_that_holds_another_time_than_ts_saw_fails_the_replay() -> None:
    """The api stamped an invite's expiry an hour late: the same row, another
    time."""
    ids: list[str] = []
    recorded = datetime(2026, 12, 5, 12, tzinfo=UTC)
    replay = recorded + timedelta(days=7)
    expires = timedelta(days=7)

    def invite(at: datetime) -> dict[str, list[str]]:
        return {
            "household_invites": [f'{{"code": "x", "expires_at": "{at.isoformat()}"}}']
        }

    match_by_rows(
        row_instants(invite(recorded + expires), ids),
        _run(recorded),
        row_instants(invite(replay + expires), ids),
        _run(replay),
    )
    with pytest.raises(pytest.fail.Exception, match="holds other times"):
        match_by_rows(
            row_instants(invite(recorded + expires), ids),
            _run(recorded),
            row_instants(invite(replay + expires + timedelta(hours=1)), ids),
            _run(replay),
        )


def test_a_time_a_minute_and_a_half_off_is_another_instant_but_a_clock_read_gap_is_not() -> (
    None
):
    """A week's snooze stamped 90 s late fails the replay; the second or so a
    test's own steps take more or less on a replay stays the same instant."""
    ids: list[str] = []
    recorded = datetime(2026, 12, 5, 12, tzinfo=UTC)
    week = timedelta(days=7)

    def snooze(at: datetime) -> dict[str, list[str]]:
        return {"notifications": [f'{{"snoozed_until": "{at.isoformat()}"}}']}

    match_by_rows(
        row_instants(snooze(recorded + week), ids),
        _run(recorded),
        row_instants(snooze(recorded + week + timedelta(seconds=1.5)), ids),
        _run(recorded),
    )
    with pytest.raises(pytest.fail.Exception, match="holds other times"):
        match_by_rows(
            row_instants(snooze(recorded + week), ids),
            _run(recorded),
            row_instants(snooze(recorded + week + timedelta(seconds=90)), ids),
            _run(recorded),
        )
