"""kitchen/jobs.py: the restock runner, a domain job (``restock-runner.ts``).

Two schedulers on one database stand in for two api replicas: the job runs on the one
that holds its lock, and the day's run is claimed by ``lastRunOn`` in the same
transaction that writes the lines, so a second run that day (on any replica, or on
the TypeScript server) adds nothing.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from foodable_api.core import flags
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
    today = datetime.now(UTC).date()
    if datetime.now(UTC).hour >= 23:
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
