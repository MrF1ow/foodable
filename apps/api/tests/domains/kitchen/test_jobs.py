"""kitchen/jobs.py: the restock runner, a domain job (``restock-runner.ts``).

Two schedulers on one database stand in for two api replicas: the job runs on the one
that holds its lock, and the day's run is claimed by ``lastRunOn`` in the same
transaction that writes the lines, so a second run that day (on any replica, or on
the TypeScript server) adds nothing.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from foodable_api.core import clock, flags
from foodable_api.core.clock import PARITY_NOW_ENV
from foodable_api.core.jobs import Scheduler
from foodable_api.domains.kitchen import jobs
from foodable_api.registry import DOMAINS
from tests.core.conftest import HOUSEHOLD_ID, OTHER_HOUSEHOLD_ID, RealDb
from tests.domains.kitchen.conftest import (
    DAIRY,
    EGGS,
    FRIDGE,
    MILK,
    STORE,
    ts,
)

# A Monday at noon, UTC: the household's restock day (1) has started.
MONDAY_NOON = "2026-11-30T12:00:00.000Z"


def enable_restock(
    real: RealDb, household_id: str = HOUSEHOLD_ID, **restock: object
) -> None:
    prefs = {"enabled": True, "weekday": 1, "time": "08:00", **restock}
    real.execute(
        "update public.households set household_preferences = "
        "coalesce(household_preferences, '{}'::jsonb) || jsonb_build_object("
        "'restock', %s::jsonb) where id = %s",
        (json.dumps(prefs), household_id),
    )


def due_usual_and_expiring_milk(real: RealDb) -> None:
    """Eggs: a weekly usual never bought (due on the restock day). Milk: 500 ml in
    the fridge that expires in two days."""
    real.execute(
        "update public.foods set restock_schedule = 'weekly', usual_amount = 12, "
        "usual_unit = 'each' where id = %s",
        (EGGS,),
    )
    real.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id, expires_on) values "
        "('00000000-0000-4000-8000-0c0000000001', %s, %s, 'food', 'Milk', 500, 'ml', "
        "%s, '2026-12-02')",
        (HOUSEHOLD_ID, FRIDGE, MILK),
    )


def restock_lines(real: RealDb) -> list[tuple[object, ...]]:
    return real.rows(
        "select display_name, amount::float8, unit, store_id::text, section_id::text, "
        "source, source_fridge_item_id is not null from public.grocery_lines "
        "order by display_name"
    )


def last_run(real: RealDb) -> tuple[object, object]:
    found = real.rows(
        "select household_preferences->'restock'->>'lastRunOn', "
        "household_preferences->'restock'->>'lastRunAdded' from public.households "
        "where id = %s",
        (HOUSEHOLD_ID,),
    )
    return found[0][0], found[0][1]


def test_the_kitchen_domain_schedules_the_restock_runner() -> None:
    kitchen = next(d for d in DOMAINS if d.name == "kitchen")
    (job,) = kitchen.jobs
    assert job.name == "restock-runner"
    assert job.every.total_seconds() == 15 * 60
    # setInterval with no first run: the first check comes one interval after boot.
    assert job.first_after.total_seconds() == 15 * 60


async def test_the_restock_job_runs_once_with_two_schedulers(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, MONDAY_NOON)
    enable_restock(kitchen)
    enable_restock(kitchen, OTHER_HOUSEHOLD_ID, enabled=False)
    due_usual_and_expiring_milk(kitchen)
    first = Scheduler([jobs.RESTOCK_JOB], kitchen.owner_url)
    second = Scheduler([jobs.RESTOCK_JOB], kitchen.owner_url)
    try:
        outcomes = [
            await first.tick("restock-runner"),
            await second.tick("restock-runner"),
            # The next interval, the same day: the run is claimed, nothing more.
            await first.tick("restock-runner"),
            await second.tick("restock-runner"),
        ]
    finally:
        await first.stop()
        await second.stop()
    assert outcomes == ["ran", "skipped", "ran", "skipped"]
    assert restock_lines(kitchen) == [
        ("Eggs", 12.0, "each", STORE, DAIRY, "restock", False),
        ("Milk", 500.0, "ml", STORE, DAIRY, "restock", True),
    ]
    assert last_run(kitchen) == ("2026-11-30", "2")


async def test_a_run_the_typescript_server_made_that_day_holds_the_api_back(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, MONDAY_NOON)
    enable_restock(kitchen)
    due_usual_and_expiring_milk(kitchen)
    ts(kitchen, tmp_path, _TS_RESTOCK, now=MONDAY_NOON)
    by_ts = restock_lines(kitchen)
    assert [r[0] for r in by_ts] == ["Eggs", "Milk"]
    await jobs.run_restock_check()
    assert restock_lines(kitchen) == by_ts
    assert last_run(kitchen) == ("2026-11-30", "2")


async def test_the_api_plans_the_lines_the_typescript_server_plans(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, MONDAY_NOON)
    enable_restock(kitchen)
    due_usual_and_expiring_milk(kitchen)
    await jobs.run_restock_check()
    by_api = restock_lines(kitchen)
    kitchen.execute("delete from public.grocery_lines")
    kitchen.execute(
        "update public.households set household_preferences = "
        "household_preferences #- '{restock,lastRunOn}' where id = %s",
        (HOUSEHOLD_ID,),
    )
    ts(kitchen, tmp_path, _TS_RESTOCK, now=MONDAY_NOON)
    assert restock_lines(kitchen) == by_api


async def test_the_kill_switch_skips_the_household(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, MONDAY_NOON)
    enable_restock(kitchen)
    due_usual_and_expiring_milk(kitchen)
    kitchen.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'restock-runner', 'false'::jsonb)",
        (HOUSEHOLD_ID,),
    )
    await jobs.run_restock_check()
    assert restock_lines(kitchen) == []
    assert last_run(kitchen) == (None, None)


async def test_each_run_reads_the_owners_switch_again(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Council C301: the api's runner is the only one (Q15; the web starts none),
    and it follows Settings > Flags per run, not once at boot: off skips, and the
    owner switching it back on makes the next run add the lines."""
    monkeypatch.setenv(PARITY_NOW_ENV, MONDAY_NOON)
    enable_restock(kitchen)
    due_usual_and_expiring_milk(kitchen)
    kitchen.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'restock-runner', 'false'::jsonb)",
        (HOUSEHOLD_ID,),
    )
    await jobs.run_restock_check()
    assert restock_lines(kitchen) == []
    kitchen.execute(
        "update public.feature_flag_values set value = 'true'::jsonb "
        "where household_id = %s and name = 'restock-runner'",
        (HOUSEHOLD_ID,),
    )
    flags.CACHE.invalidate()
    await jobs.run_restock_check()
    assert restock_lines(kitchen) != []


async def test_before_the_restock_time_nothing_runs(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, MONDAY_NOON)
    enable_restock(kitchen, time="13:00")
    due_usual_and_expiring_milk(kitchen)
    await jobs.run_restock_check()
    assert restock_lines(kitchen) == []


_TS_RESTOCK = """
const { runRestockCheck } = await import(src + "/domain/restock.ts");
const { liveRestockCheckDeps } = await import(src + "/restock-runner.ts");
await runRestockCheck(liveRestockCheckDeps(), new Date(input.now));
return null;
"""


async def test_a_run_s_lines_share_one_created_at_as_typescript_s_do(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``commitRestockRun`` inserts every line in one transaction, so TS's lines tie
    on ``created_at``, and the list (ordered by ``created_at`` alone) reads them in
    the order the table holds them. The api's run stamps its lines with the
    transaction's time too, on the wall clock, not one time per row."""
    monkeypatch.delenv(PARITY_NOW_ENV, raising=False)
    # The api's wall clock (moved by FOODABLE_TEST_CLOCK_SHIFT), which the job reads.
    now = clock.wall()
    today = now.date()
    if now.hour >= 23:
        pytest.skip("the household's day turns over during the run")
    enable_restock(kitchen, weekday=(today.weekday() + 1) % 7, time="00:00")
    due_usual_and_expiring_milk(kitchen)
    kitchen.execute(
        "update public.fridge_items set expires_on = %s",
        ((today + timedelta(days=2)).isoformat(),),
    )
    await jobs.run_restock_check()
    stamps = kitchen.rows("select created_at from public.grocery_lines")
    assert len(stamps) == 2
    assert len({s[0] for s in stamps}) == 1


def notifications(real: RealDb) -> list[tuple[object, ...]]:
    return real.rows(
        "select household_id::text, recipient_user_id::text, kind, source, notice_key, "
        "resolved_at is null from public.notifications "
        "order by household_id, recipient_user_id, notice_key"
    )


async def test_each_run_brings_the_households_notifications_up_to_date_as_ts_does(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``trySyncHouseholdNotifications`` in the runner's ``finally``: every enabled
    household is synced on each tick, before its restock time too, so a condition's
    row appears with no one on the page; a household with restock off is not."""
    monkeypatch.setenv(PARITY_NOW_ENV, MONDAY_NOON)
    enable_restock(kitchen, time="13:00")
    enable_restock(kitchen, OTHER_HOUSEHOLD_ID, enabled=False)
    due_usual_and_expiring_milk(kitchen)
    assert notifications(kitchen) == []
    await jobs.run_restock_check()
    by_api = notifications(kitchen)
    assert by_api != []
    assert {row[0] for row in by_api} == {HOUSEHOLD_ID}
    assert restock_lines(kitchen) == []
    kitchen.execute("delete from public.notifications")
    # The sync reads the clock, not the runner's ``now``: freeze TS's too.
    ts(kitchen, tmp_path, _TS_FROZEN + _TS_RESTOCK, now=MONDAY_NOON)
    assert notifications(kitchen) == by_api


_TS_FROZEN = """
process.env.BUN_ENV = "test";
process.env.FOODABLE_PARITY_NOW = input.now;
"""


# ----------------------------------------------------------------------------
# The schedules run, ported from d3bb0311's restock-schedules.test.ts ("the
# runner's source switch" and after). The api runs only the schedules mode: its
# "legacy" source cases have no runner here (see the switch-day tests below).
# Restock day: Saturday at 00:00, UTC. Milk (1 l) expires on Monday 8 June; Rice
# (2 lb usual) and Oats are weekly usuals last bought on 1 May.
# ----------------------------------------------------------------------------

RICE = "00000000-0000-4000-8000-060000000011"
OATS = "00000000-0000-4000-8000-060000000012"
SAT = datetime(2026, 6, 6, 15, tzinfo=UTC)
SUN = datetime(2026, 6, 7, 15, tzinfo=UTC)
WED = datetime(2026, 6, 3, 15, tzinfo=UTC)
THU = datetime(2026, 6, 4, 15, tzinfo=UTC)
FRI = datetime(2026, 6, 5, 15, tzinfo=UTC)


@pytest.fixture
def world(kitchen: RealDb) -> RealDb:
    enable_restock(kitchen, weekday=6, time="00:00")
    kitchen.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id, expires_on) values "
        "(gen_random_uuid(), %s, %s, 'food', 'Milk', 1000, 'ml', %s, '2026-06-08')",
        (HOUSEHOLD_ID, FRIDGE, MILK),
    )
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, restock_schedule, last_restocked_on, usual_amount, usual_unit) "
        "values (%s, %s, 'food', 'Rice', 'rice', 'g', 'weekly', '2026-05-01', 2, 'lb'), "
        "(%s, %s, 'food', 'Oats', 'oats', 'g', 'weekly', '2026-05-01', null, null)",
        (RICE, HOUSEHOLD_ID, OATS, HOUSEHOLD_ID),
    )
    return kitchen


def _names(real: RealDb) -> list[str]:
    return sorted(
        str(r[0]) for r in real.rows("select display_name from public.grocery_lines")
    )


def _rice_ticks(real: RealDb) -> list[bool]:
    return sorted(
        bool(r[0])
        for r in real.rows(
            "select checked from public.grocery_lines where food_id = %s", (RICE,)
        )
    )


def _rice_low(real: RealDb, **over: object) -> None:
    cols = {
        "restock_schedule": None,
        "restock_when_low": True,
        "restock_low_level": 1,
        **over,
    }
    sets = ", ".join(f"{k} = %s" for k in cols)
    statement = f"update public.foods set {sets} where id = %s"  # noqa: S608
    real.execute(statement, (*cols.values(), RICE))


async def _tick_rice(monkeypatch: pytest.MonkeyPatch, on: str) -> None:
    from foodable_api.core.actor import UserActor
    from foodable_api.domains.kitchen import service
    from tests.core.conftest import OWNER_ID

    monkeypatch.setenv(PARITY_NOW_ENV, f"{on}T12:00:00.000Z")
    actor = UserActor(OWNER_ID, HOUSEHOLD_ID)
    from foodable_api.core.db import run

    async with run(actor) as tx:
        lines = await service.list_lines(tx, HOUSEHOLD_ID)
    [line] = [x for x in lines if x.food_id == RICE and not x.checked]
    await service.check_line(actor, HOUSEHOLD_ID, line.id, True)
    monkeypatch.delenv(PARITY_NOW_ENV)


def _dismiss_low(real: RealDb, related_key: str) -> None:
    from tests.core.conftest import OWNER_ID

    real.execute(
        "insert into public.notice_dismissals (household_id, code, subject_kind, "
        "subject_id, related_key, dismissed_by) values "
        "(%s, 'grocery.running_low', 'food', %s, %s, %s)",
        (HOUSEHOLD_ID, RICE, related_key, OWNER_ID),
    )


def _old_ticked_rice(real: RealDb, source: str = "manual") -> None:
    real.execute(
        "insert into public.grocery_lines (id, household_id, store_id, section_id, kind, "
        "display_name, amount, unit, food_id, checked, source) values "
        "(gen_random_uuid(), %s, %s, %s, 'food', 'Rice', 1, 'lb', %s, true, %s)",
        (HOUSEHOLD_ID, STORE, DAIRY, RICE, source),
    )


def _logged(caplog: pytest.LogCaptureFixture, part: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if part in r.getMessage()]


async def test_a_schedules_run_adds_due_usuals_and_keeps_the_expiring_lines(
    world: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "foodable.restock")
    await jobs.run_restock_check(SAT)
    assert _names(world) == ["Milk", "Oats", "Rice"]
    rice = world.rows(
        "select source, source_fridge_item_id, amount::float8, unit "
        "from public.grocery_lines where food_id = %s",
        (RICE,),
    )
    assert rice == [("restock", None, 2.0, "lb")]
    milk = world.scalar(
        "select source_fridge_item_id is not null from public.grocery_lines "
        "where food_id = %s",
        (MILK,),
    )
    assert milk is True
    assert "due_usuals=2" in _logged(caplog, "added=")[0]


async def test_a_usual_already_on_the_list_is_skipped(world: RealDb) -> None:
    world.execute(
        "insert into public.grocery_lines (id, household_id, store_id, section_id, kind, "
        "display_name, amount, unit, food_id, checked, source) values "
        "(gen_random_uuid(), %s, %s, %s, 'food', 'Rice', 1, 'lb', %s, false, 'manual')",
        (HOUSEHOLD_ID, STORE, DAIRY, RICE),
    )
    await jobs.run_restock_check(SAT)
    assert _names(world) == ["Milk", "Oats", "Rice"]


async def test_a_paused_low_usual_is_not_added(world: RealDb) -> None:
    _rice_low(world, restock_paused=True)
    await jobs.run_restock_check(SAT)
    assert _names(world) == ["Milk", "Oats"]


async def test_a_low_usual_is_added_any_day_and_only_it_off_the_restock_day(
    world: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "foodable.restock")
    _rice_low(world)
    await jobs.run_restock_check(WED)
    assert _names(world) == ["Rice"]
    assert last_run(world)[0] == "2026-06-03"
    assert "due_usuals=1" in _logged(caplog, "added=")[0]


async def test_the_low_pass_runs_once_a_day(
    world: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "foodable.restock")
    _rice_low(world)
    await jobs.run_restock_check(WED)
    world.execute("delete from public.grocery_lines")
    await jobs.run_restock_check(WED)
    assert _names(world) == []
    # The day's marker stops the second check before it plans anything.
    assert _logged(caplog, "already ran") == []


async def test_a_ticked_low_line_awaiting_put_away_is_not_doubled_the_next_days(
    world: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rice_low(world)
    await jobs.run_restock_check(WED)
    await _tick_rice(monkeypatch, "2026-06-03")
    await jobs.run_restock_check(THU)
    await jobs.run_restock_check(FRI)
    assert _rice_ticks(world) == [True]


async def test_a_dismissed_running_low_notice_keeps_the_low_pass_from_re_adding(
    world: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "foodable.restock")
    _rice_low(world)
    # The notice's dismissal scope is the usual's last restock day.
    _dismiss_low(world, "2026-05-01")
    for day in (WED, THU, FRI):
        await jobs.run_restock_check(day)
        assert _rice_ticks(world) == []
    assert "skipped_dismissed=1" in _logged(caplog, "added=")[0]


async def test_a_dismissal_for_an_older_restock_does_not_hide_a_low_usual(
    world: RealDb,
) -> None:
    _rice_low(world)
    _dismiss_low(world, "2026-04-01")
    await jobs.run_restock_check(WED)
    assert _rice_ticks(world) == [False]


async def test_a_running_low_dismissal_does_not_stop_a_schedule_due_usual(
    world: RealDb,
) -> None:
    _rice_low(world, restock_schedule="weekly")
    _dismiss_low(world, "2026-05-01")
    await jobs.run_restock_check(SAT)
    assert _rice_ticks(world) == [False]


async def test_the_restock_day_still_adds_the_schedule_part_after_a_weekday_pass(
    world: RealDb,
) -> None:
    _rice_low(world)
    await jobs.run_restock_check(WED)
    await jobs.run_restock_check(SAT)
    assert _names(world) == ["Milk", "Oats", "Rice"]


async def test_the_run_the_day_after_a_restock_day_run_proceeds_normally(
    world: RealDb,
) -> None:
    """The switch-day case: yesterday's marker (another runner's or this one's)
    does not hold back the next day; a low usual is added and the marker moves."""
    _rice_low(world)
    enable_restock(world, weekday=6, time="00:00", lastRunOn="2026-06-06")
    world.execute(
        "insert into public.grocery_lines (id, household_id, store_id, section_id, kind, "
        "display_name, amount, unit, food_id, checked, source) values "
        "(gen_random_uuid(), %s, %s, %s, 'food', 'Milk', 1, 'l', %s, false, 'restock')",
        (HOUSEHOLD_ID, STORE, DAIRY, MILK),
    )
    await jobs.run_restock_check(SUN)
    assert _names(world) == ["Milk", "Rice"]
    assert last_run(world)[0] == "2026-06-07"


async def test_a_second_tick_on_the_restock_day_adds_nothing(
    world: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "foodable.restock")
    await jobs.run_restock_check(SAT)
    first = restock_lines(world)
    assert _names(world) == ["Milk", "Oats", "Rice"]
    await jobs.run_restock_check(SAT)
    assert restock_lines(world) == first
    assert len(_logged(caplog, "added=")) == 1


async def test_a_scheduled_usual_whose_ticked_line_was_never_cleared_is_added_when_due(
    world: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    await jobs.run_restock_check(SAT)
    await _tick_rice(monkeypatch, "2026-06-07")
    await jobs.run_restock_check(datetime(2026, 6, 13, 15, tzinfo=UTC))
    assert _rice_ticks(world) == [True]
    await jobs.run_restock_check(datetime(2026, 6, 20, 15, tzinfo=UTC))
    assert _rice_ticks(world) == [False, True]


async def test_a_ticked_manual_line_from_weeks_ago_does_not_block_a_scheduled_usual(
    world: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "foodable.restock")
    _old_ticked_rice(world)
    await jobs.run_restock_check(SAT)
    assert _rice_ticks(world) == [False, True]
    assert "skipped_on_list=0" in _logged(caplog, "added=")[0]


async def test_a_low_usual_ticked_one_or_two_days_ago_is_not_doubled(
    world: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rice_low(world)
    await jobs.run_restock_check(WED)
    await _tick_rice(monkeypatch, "2026-06-04")
    await jobs.run_restock_check(FRI)
    assert _rice_ticks(world) == [True]


async def test_a_low_usual_whose_tick_is_older_than_the_window_is_added_again(
    world: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rice_low(world)
    await jobs.run_restock_check(WED)
    await _tick_rice(monkeypatch, "2026-06-03")
    await jobs.run_restock_check(datetime(2026, 6, 10, 15, tzinfo=UTC))
    assert _rice_ticks(world) == [False, True]


def _rice_carton(real: RealDb) -> None:
    """One pound on hand is under the raised low level, so Rice reads low too."""
    real.execute("update public.foods set restock_low_level = 5 where id = %s", (RICE,))
    real.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id, expires_on) values "
        "(gen_random_uuid(), %s, %s, 'food', 'Rice', 1, 'lb', %s, '2026-06-08')",
        (HOUSEHOLD_ID, FRIDGE, RICE),
    )


async def test_an_expiring_carton_does_not_double_a_low_line_ticked_earlier_that_week(
    world: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rice_low(world)
    _rice_carton(world)
    await jobs.run_restock_check(WED)
    await _tick_rice(monkeypatch, "2026-06-04")
    await jobs.run_restock_check(SAT)
    assert _rice_ticks(world) == [True]


async def test_an_expiring_carton_gets_its_line_when_the_family_s_tick_is_stale(
    world: RealDb,
) -> None:
    _rice_low(world, last_restocked_on="2026-05-20")
    _rice_carton(world)
    _old_ticked_rice(world, "restock")
    await jobs.run_restock_check(SAT)
    assert _rice_ticks(world) == [False, True]
