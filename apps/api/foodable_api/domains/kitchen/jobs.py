"""The restock runner, the kitchen's background job (``restock-runner.ts``,
``domain/restock.ts``'s ``runRestockCheck``, ``db/restock.ts``); the plan it adds,
``restockPlan``, is pure and lives in ``service.py``.

Every 15 minutes it looks at each household that turned restock on and, once its local
day and time have come, adds the day's grocery lines with source ``restock``: the
usuals that are due (by schedule on the restock day, or low stock any day) and, on the
restock day, the food in the fridge that expires within the week. Each household runs
as that household in its own transaction, so one failing household is logged and the
others still commit. The day's claim (``lastRunOn``) is written first in the same
transaction as the lines, so a second run that day, on any replica or on the TypeScript
server, adds nothing; a line also goes in under the ``grocery-line`` family lock a card
add takes, so the two never both add it.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from foodable_api.core import clock, flags
from foodable_api.core.actor import HouseholdActor, SystemActor
from foodable_api.core.db import run
from foodable_api.core.dismissals import (
    dismissed_key_set,
    list_for_household,
)
from foodable_api.core.jobs import Job
from foodable_api.core.tz import local_date, wall_fields
from foodable_api.domains.foods import service as foods
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.household import service as household
from foodable_api.domains.kitchen import repository as repo
from foodable_api.domains.kitchen import service
from foodable_api.domains.kitchen.service import list_items
from foodable_api.domains.notices import service as notices

logger = logging.getLogger("foodable.restock")

RESTOCK_CHECK = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class LocalClock:
    date: str
    weekday: int
    time: str


def local_clock(at: datetime, tz: str) -> LocalClock:
    """``localClock``: the household's date, weekday (0 = Sunday) and ``HH:MM``."""
    ms = at.timestamp() * 1000
    day = local_date(ms, tz)
    y, mo, d, hour, minute, _ = wall_fields(ms, tz)
    return LocalClock(
        day, date(y, mo, d).isoweekday() % 7, f"{hour % 24:02d}:{minute:02d}"
    )


def restock_due(
    restock: Mapping[str, Any], now: LocalClock, any_weekday: bool = False
) -> bool:
    """``restockDue``: on, the day (any day in schedules mode), past the time, and
    not run yet today."""
    if not restock.get("enabled"):
        return False
    if not any_weekday and now.weekday != restock.get("weekday"):
        return False
    if now.time < str(restock.get("time")):
        return False
    last = restock.get("lastRunOn")
    return not (last is not None and last >= now.date)


# ---- the run (``runRestockCheck``)


@dataclass(frozen=True, slots=True)
class _Household:
    id: str
    restock: Mapping[str, Any]


async def _enabled_households() -> list[_Household]:
    """``listEnabled``: the households that turned restock on, read as the system,
    less those whose stored config is broken or whose kill switch is off."""
    async with run(SystemActor()) as tx:
        rows = await repo.restock_enabled_households(tx)
    out: list[_Household] = []
    for row in rows:
        id8 = str(row["id"])[:8]
        try:
            config = household.config_from_row(row)
        except Exception as err:
            logger.info("[restock] household=%s skipped: %s", id8, err)
            continue
        out.append(_Household(str(row["id"]), config["preferences"]["restock"]))
    kept: list[_Household] = []
    for found in out:
        if not await flags.is_enabled("restock-runner", found.id):
            logger.info(
                "[restock] household=%s skipped: restock runner disabled", found.id[:8]
            )
            continue
        kept.append(found)
    return kept


async def _check_household(found: _Household, at: datetime) -> None:
    household_id = found.id
    actor = HouseholdActor(household_id)
    config = await household.config_wire(actor, household_id)
    now = local_clock(at, str(config["effective_timezone"]))
    restock = found.restock
    # Schedules mode checks once a day: low usuals any day, expiring food and
    # schedules on the restock day.
    if not restock_due(restock, now, any_weekday=True):
        return
    async with run(actor) as tx:
        items = await list_items(tx, household_id)
        lines = await service.list_lines(tx, household_id)
        dismissed = dismissed_key_set(await list_for_household(tx, household_id))
        stores = await service.list_stores(tx, household_id)
        prefs = await service.preferences(tx, household_id)
        sections = await service.all_sections(tx, stores)
        store = FoodsStore(tx)
        listed = await foods.list_foods(store, household_id)
        usual_ids = [f.id for f in listed if foods.is_restock_usual(f)]
        food_ids: dict[str, None] = {}
        for item in items:
            if item.food_id:
                food_ids[item.food_id] = None
        for line in lines:
            if line.food_id:
                food_ids[line.food_id] = None
        for usual_id in usual_ids:
            food_ids[usual_id] = None
        by_id = {f.id: f for f in listed}
        for fid in list(food_ids):
            row = by_id.get(fid)
            if row is not None:
                food_ids[foods.family_of(row)] = None
        foods_by_id = await foods.effective_foods_by_ids(store, household_id, food_ids)
        stock = [foods.StockRow(i.kind, i.food_id, i.amount, i.unit) for i in items]
        due_usuals = foods.usuals_due(
            [foods_by_id[i] for i in usual_ids if i in foods_by_id],
            stock,
            now.date,
            int(restock["weekday"]),
            foods_by_id,
        )
        plan = service.restock_plan(
            service.RestockPlanInput(
                items=items,
                foods_by_id=foods_by_id,
                lines=lines,
                dismissed=dismissed,
                today=now.date,
                stores=stores,
                sections=sections,
                household_id=household_id,
                prefs=prefs,
                due_usuals=due_usuals,
                expiring=now.weekday == restock["weekday"],
            )
        )
        families = {
            line.id: service.grocery_family_of(by_id[line.food_id], listed)
            for line in plan.lines
            if line.food_id in by_id
        }
        if not await repo.claim_restock_run(tx, household_id, now.date):
            logger.info(
                "[restock] household=%s date=%s already ran", household_id[:8], now.date
            )
            return
        added = 0
        for line in plan.lines:
            row = service.line_to_row(line)
            family = families.get(line.id)
            if family is None:
                await repo.insert_line(tx, row, run_time=True)
                added += 1
                continue
            _, existed = await repo.insert_line_unless_listed(
                tx, row, *family, run_time=True
            )
            added += 0 if existed else 1
        await repo.set_restock_added(tx, household_id, added)
    counts = plan.counts
    logger.info(
        "[restock] household=%s date=%s added=%d planned=%d skipped_on_list=%d "
        "skipped_fresh=%d skipped_dismissed=%d due_usuals=%d",
        household_id[:8],
        now.date,
        added,
        len(plan.lines),
        counts.skipped_on_list,
        counts.skipped_fresh,
        counts.skipped_dismissed,
        len(due_usuals),
    )


async def run_restock_check(at: datetime | None = None) -> None:
    """``runRestockCheck`` in schedules mode: each enabled household in turn; one that
    fails is logged and the rest still run."""
    when = clock.now() if at is None else at
    for found in await _enabled_households():
        try:
            await _check_household(found, when)
        except Exception as err:
            logger.info("[restock] household=%s failed: %s", found.id[:8], err)
        finally:
            # Each household the runner ticks has its stored notifications brought
            # up to date, so a condition's row is stamped close to when it appeared,
            # with no one on the page. A failed sync is logged, never raised.
            await notices.try_sync_household(HouseholdActor(found.id), found.id)


# setInterval with no first run: the first check one interval after boot.
RESTOCK_JOB = Job(
    "restock-runner",
    every=RESTOCK_CHECK,
    first_after=RESTOCK_CHECK,
    run=run_restock_check,
)
