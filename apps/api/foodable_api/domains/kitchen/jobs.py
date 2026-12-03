"""The restock runner, the kitchen's background job (``restock-runner.ts``,
``domain/restock.ts``'s ``runRestockCheck`` and ``restockPlan``, ``db/restock.ts``).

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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import cmp_to_key
from typing import Any

from foodable_api.core import clock, flags
from foodable_api.core.actor import HouseholdActor, SystemActor
from foodable_api.core.collation import locale_compare
from foodable_api.core.db import run
from foodable_api.core.dismissals import (
    DismissalKey,
    dismissed_key_set,
    key_string,
    list_for_household,
)
from foodable_api.core.ids import new_id
from foodable_api.core.jobs import Job
from foodable_api.core.quantity import Factors, is_quantity_unit
from foodable_api.core.tz import local_date, wall_fields
from foodable_api.domains.foods import service as foods
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.household import service as household
from foodable_api.domains.kitchen import repository as repo
from foodable_api.domains.kitchen import service
from foodable_api.domains.kitchen.service import (
    FoodRef,
    Item,
    Line,
    Prefs,
    Section,
    Store,
    fridge_notices,
    list_items,
    on_grocery_list,
)

logger = logging.getLogger("foodable.restock")

RESTOCK_CHECK = timedelta(minutes=15)
# A ticked line covers a low or expiring family for this many days after its stamp.
TICKED_COVERS_LOW_DAYS = foods.TICKED_COVERS_LOW_DAYS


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


def _add_days(iso: str, days: int) -> str:
    return (date.fromisoformat(iso) + timedelta(days=days)).isoformat()


# ---- the plan (``restockPlan``)


@dataclass(frozen=True, slots=True)
class Counts:
    skipped_on_list: int = 0
    skipped_fresh: int = 0
    skipped_dismissed: int = 0


@dataclass(frozen=True, slots=True)
class Plan:
    lines: list[Line]
    counts: Counts


@dataclass(frozen=True, slots=True)
class PlanInput:
    items: Sequence[Item]
    foods_by_id: Mapping[str, foods.EffectiveFood]
    lines: Sequence[Line]
    dismissed: set[str]
    today: str
    stores: Sequence[Store]
    sections: Sequence[Section]
    household_id: str
    prefs: Prefs
    due_usuals: Sequence[foods.DueUsual] = ()
    expiring: bool = True


def _family(food: foods.Food) -> str:
    return foods.family_of(food)


def _item_family(item: Item, by_id: Mapping[str, foods.EffectiveFood]) -> str | None:
    if not item.food_id:
        return None
    row = by_id.get(item.food_id)
    return _family(row.food) if row else item.food_id


def _expiring_dismissed(item: Item, dismissed: set[str]) -> bool:
    return (
        key_string(DismissalKey("fridge.expiring", "fridge_item", item.id)) in dismissed
    )


def _is_due_item(item: Item, today: str, window_end: str, dismissed: set[str]) -> bool:
    if item.kind != "food" or item.food_id is None:
        return False
    exp = item.expires_on
    if not exp or exp < today or exp > window_end:
        return False
    if not any(n.code == "fridge.expiring" for n in fridge_notices([item], today)):
        return False
    return not _expiring_dismissed(item, dismissed)


def _family_has_fresh_stock(
    family: str,
    items: Sequence[Item],
    by_id: Mapping[str, foods.EffectiveFood],
    horizon_end: str,
) -> bool:
    for item in items:
        if item.kind != "food" or not item.food_id:
            continue
        if _item_family(item, by_id) != family:
            continue
        if not item.expires_on or item.expires_on > horizon_end:
            return True
    return False


def _tick_is_recent(last_restocked_on: str | None, today: str) -> bool:
    if last_restocked_on is None:
        return True
    since = foods.days_between(last_restocked_on, today)
    return since is not None and since < TICKED_COVERS_LOW_DAYS


@dataclass(frozen=True, slots=True)
class _Listed:
    open: set[str]
    ticked: set[str]


def _listed_families(lines: Sequence[Line], family_by_id: Mapping[str, str]) -> _Listed:
    listed = _Listed(set(), set())
    for line in lines:
        if not line.food_id:
            continue
        family = family_by_id.get(line.food_id, line.food_id)
        (listed.ticked if line.checked else listed.open).add(family)
    return listed


def _usual_already_listed(
    food: foods.Food, trigger: str, listed: _Listed, today: str
) -> bool:
    family = _family(food)
    return family in listed.open or (
        trigger == "low"
        and family in listed.ticked
        and _tick_is_recent(food.last_restocked_on, today)
    )


def _place(
    plan: PlanInput, plain: foods.Food, family_by_id: Mapping[str, str]
) -> tuple[str, str] | None:
    """``placeRestockLine``: the store and section; None when the store has none."""
    store_id, _ = service.pick_store(
        usual_store_id=plain.usual_store_id,
        stores=plan.stores,
        lines=plan.lines,
        food_id=plain.id,
        family_by_id=family_by_id,
        prefs=plan.prefs,
    )
    store_sections = [s for s in plan.sections if s.store_id == store_id]
    suggested = service.suggest_section(
        sections=store_sections,
        lines=plan.lines,
        all_sections=plan.sections,
        kind="supply" if plain.kind == "supply" else "food",
        food_id=plain.id,
        display_name=plain.name,
        family_by_id=family_by_id,
    )
    other = next((s for s in store_sections if s.is_other), None)
    section_id = suggested.id if suggested else other.id if other else None
    return None if section_id is None else (store_id, section_id)


def _usual_amount(plain: foods.Food) -> tuple[float, str]:
    amount, unit, _ = service.pick_amount(
        amount=None,
        unit=None,
        usual=plain.usual_amount,
        default_unit=plain.default_unit,
    )
    return amount, unit


def _expiring_amount(
    plain: foods.Food,
    due: Sequence[Item],
    by_id: Mapping[str, foods.EffectiveFood],
) -> tuple[float, str]:
    """The family's expiring stock summed in the soonest item's unit (its own amount
    when a row cannot be converted), unless the food has a usual amount."""
    if plain.usual_amount is not None:
        return _usual_amount(plain)
    soonest = due[0]
    to_unit = soonest.unit
    total: float | None = 0.0
    for item in due:
        row = by_id.get(item.food_id) if item.food_id else None
        merged = Factors(
            grams_per_each=row.food.grams_per_each
            if row is not None and row.food.grams_per_each is not None
            else plain.grams_per_each,
            grams_per_ml=row.food.grams_per_ml
            if row is not None and row.food.grams_per_ml is not None
            else plain.grams_per_ml,
        )
        converted = foods.convert_stock_amount(item.amount, item.unit, to_unit, merged)
        if converted is None:
            total = None
            break
        total += converted
    amount, unit = (
        (total, to_unit) if total is not None else (soonest.amount, soonest.unit)
    )
    if not is_quantity_unit(unit):
        return _usual_amount(plain)
    picked, picked_unit, _ = service.pick_amount(
        amount=amount,
        unit=unit,
        usual=plain.usual_amount,
        default_unit=plain.default_unit,
    )
    return picked, picked_unit


def restock_plan(plan: PlanInput) -> Plan:
    """``restockPlan``: the lines to add, in the order they are added."""
    if not plan.stores:
        return Plan([], Counts())
    on_list = fresh = dismissed = 0
    window_end = _add_days(plan.today, 6)
    family_by_id = {i: _family(e.food) for i, e in plan.foods_by_id.items()}
    listed = _listed_families(plan.lines, family_by_id)
    refs = {
        i: FoodRef(e.food.id, e.food.generic_food_id)
        for i, e in plan.foods_by_id.items()
    }
    line_refs = [(line.food_id, line.checked) for line in plan.lines]

    due_by_family: dict[str, list[Item]] = {}
    for item in plan.items if plan.expiring else ():
        if not _is_due_item(item, plan.today, window_end, plan.dismissed):
            exp = item.expires_on
            if (
                item.kind == "food"
                and item.food_id
                and exp
                and plan.today <= exp <= window_end
                and any(
                    n.code == "fridge.expiring"
                    for n in fridge_notices([item], plan.today)
                )
                and _expiring_dismissed(item, plan.dismissed)
            ):
                dismissed += 1
            continue
        family = _item_family(item, plan.foods_by_id) or item.food_id or item.id
        due_by_family.setdefault(family, []).append(item)

    planned: list[tuple[Line, str, str]] = []
    for plain_id, due in due_by_family.items():
        found = plan.foods_by_id.get(plain_id)
        if found is None:
            continue
        plain = found.food
        if on_grocery_list(due[0].food_id, line_refs, refs) or (
            # Only a stamped tick counts: an unstamped one has no provable age.
            plain.last_restocked_on is not None
            and plain_id in listed.ticked
            and _tick_is_recent(plain.last_restocked_on, plan.today)
        ):
            on_list += 1
            continue
        if _family_has_fresh_stock(plain_id, plan.items, plan.foods_by_id, window_end):
            fresh += 1
            continue
        due = sorted(due, key=lambda i: i.expires_on or "")
        soonest = due[0]
        placed = _place(plan, plain, family_by_id)
        if placed is None:
            continue
        amount, unit = _expiring_amount(plain, due, plan.foods_by_id)
        line = Line(
            id=new_id(),
            household_id=plan.household_id,
            store_id=placed[0],
            section_id=placed[1],
            kind="supply" if plain.kind == "supply" else "food",
            display_name=plain.name,
            amount=amount,
            unit=unit,
            food_id=plain_id,
            checked=False,
            source="restock",
            source_fridge_item_id=soonest.id,
            note=None,
        )
        planned.append((line, soonest.expires_on or "", plain.name))

    def by_expiry(a: tuple[Line, str, str], b: tuple[Line, str, str]) -> int:
        return locale_compare(a[1], b[1]) or locale_compare(a[2], b[2])

    lines = [p[0] for p in sorted(planned, key=cmp_to_key(by_expiry))]

    for due_usual in sorted(
        plan.due_usuals,
        key=cmp_to_key(lambda a, b: locale_compare(a.food.food.name, b.food.food.name)),
    ):
        food = due_usual.food.food
        if _usual_already_listed(food, due_usual.trigger, listed, plan.today) or any(
            line.food_id == food.id for line in lines
        ):
            on_list += 1
            continue
        if due_usual.trigger == "low" and foods.running_low_dismissed(
            food, plan.dismissed
        ):
            dismissed += 1
            continue
        placed = _place(plan, food, family_by_id)
        if placed is None:
            continue
        amount, unit = _usual_amount(food)
        lines.append(
            Line(
                id=new_id(),
                household_id=plan.household_id,
                store_id=placed[0],
                section_id=placed[1],
                kind="supply" if food.kind == "supply" else "food",
                display_name=food.name,
                amount=amount,
                unit=unit,
                food_id=food.id,
                checked=False,
                source="restock",
                source_fridge_item_id=None,
                note=None,
            )
        )
    return Plan(lines, Counts(on_list, fresh, dismissed))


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
        plan = restock_plan(
            PlanInput(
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


# setInterval with no first run: the first check one interval after boot.
RESTOCK_JOB = Job(
    "restock-runner",
    every=RESTOCK_CHECK,
    first_after=RESTOCK_CHECK,
    run=run_restock_check,
)
