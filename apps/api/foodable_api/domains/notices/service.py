"""The stored notifications: the conditions that feed them, the sync, the inbox, and
what a person does to a row (``domain/notifications.ts``, ``db/notifications.ts``,
``domain/notices-for.ts``'s condition half, ``copy/notifications.ts``).

A condition row is a notice of a kind (``KIND_FOR_CODE``) for each member it reaches;
the sync writes the rows of the conditions that are true now and resolves the rest.
An event row is written by ``core/notify.py`` and never synced. The inbox is one
person's rows, less what is dismissed, resolved, turned off or hidden by a household
dismissal; a snooze that has run out is back.

The conditions are built from each domain's service (kitchen, foods, recipes,
household, settings), never from its repository.
"""

import logging
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import cmp_to_key
from typing import Any, Literal, cast

from foodable_api.core import clock, js_date
from foodable_api.core import dismissals as dismissals_store
from foodable_api.core import insights as ins
from foodable_api.core.actor import Actor
from foodable_api.core.collation import locale_compare
from foodable_api.core.db import Tx, run
from foodable_api.core.dismissals import (
    Dismissal,
    DismissalKey,
    dismissed_key_set,
    key_string,
    list_for_household,
    lookup_dismissal_key,
    normalize_pair_ids,
)
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.guard import SnapshotRecorder
from foodable_api.core.ids import new_id as fresh_id
from foodable_api.core.js_number import (
    js_json,
    math_round,
    number_to_string,
    string_to_number,
)
from foodable_api.core.js_text import js_trim, json_stringify
from foodable_api.core.notify import NOTIFICATION_KINDS, Pref, kind_enabled
from foodable_api.core.permissions import Denied, Target, can
from foodable_api.core.product_score import (
    ProductCheckMember,
    check_product_for_member,
)
from foodable_api.domains.foods import service as foods
from foodable_api.domains.goals import service as goals
from foodable_api.domains.household import service as household
from foodable_api.domains.kitchen import service as kitchen
from foodable_api.domains.notices import repository as repo
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.nutrition.service import shift_local_date
from foodable_api.domains.profile import service as profile
from foodable_api.domains.recipes import service as recipes
from foodable_api.domains.settings import service as settings
from foodable_api.domains.water import service as water

logger = logging.getLogger("foodable.notices")

type Bucket = Literal["personal", "household"]
type Json = dict[str, Any]

# ---------------------------------------------------------------------------
# The notice registry, as far as notifications read it (``domain/notices.ts``,
# ``copy/notices.ts``, ``domain/notification-kinds.ts``)

NOTICE_SEVERITY: Mapping[str, str] = {
    "fridge.expired": "warn",
    "fridge.expiring": "info",
    "grocery.allergen": "block",
    "recipe.allergen": "block",
    "recipe.no_food": "warn",
    "recipe.no_amount": "info",
    "recipe.no_nutrition": "warn",
    "recipe.partial_nutrition": "warn",
    "recipe.unknown_unit": "warn",
    "recipe.missing_grams_per_each": "warn",
    "recipe.missing_grams_per_ml": "warn",
    "food.possible_duplicate": "info",
    "food.product_allergen": "block",
    "food.product_trace": "warn",
    "food.product_gluten": "warn",
    "food.product_goal": "info",
    "food.product_dislike": "info",
    "grocery.restocked": "info",
    "grocery.running_low": "warn",
    "plan.missing_ingredient": "warn",
    "nutrition.weigh_in_due": "info",
}
_SEVERITY_ORDER = {"block": 0, "warn": 1, "info": 2}
# The notice codes that feed a condition kind (``kindForNoticeCode``).
KIND_FOR_CODE: Mapping[str, str] = {
    "grocery.allergen": "allergens",
    "recipe.allergen": "allergens",
    "food.product_allergen": "allergens",
    "fridge.expiring": "food_expiring",
    "fridge.expired": "food_expiring",
    "grocery.running_low": "running_low",
    "nutrition.weigh_in_due": "weigh_in_due",
}
DISMISSIBLE_CODES = frozenset(
    {
        "fridge.expiring",
        "grocery.restocked",
        "grocery.running_low",
        "plan.missing_ingredient",
        "nutrition.weigh_in_due",
        "food.possible_duplicate",
        "food.product_goal",
        "food.product_dislike",
    }
)
# A dismissal of these is held for ``params.dismissScope`` (``dismissScopeParam``).
_SCOPED_CODES = frozenset(
    {"grocery.running_low", "plan.missing_ingredient", "nutrition.weigh_in_due"}
)
# Dismissed per pair of foods (``dismissPair``).
_PAIR_CODES = frozenset({"food.possible_duplicate"})

WEIGH_IN_DUE_AFTER_DAYS = 7
# How many days ahead (today included) a recipe meal can raise a recipe allergen notice.
ALLERGEN_NOTICE_DAYS = 7
SWEEP_AFTER_DAYS = 30
_DAY_MS = 86_400_000

CODE_IN_INBOX = (
    "That notice is in the inbox: list it with list_notices and pass its "
    "notification_id instead."
)
NOT_OPEN = "That notice is not open for this household."


def kind_for_code(code: str) -> str | None:
    return KIND_FOR_CODE.get(code)


@dataclass(slots=True)
class Condition:
    """A notice as the sync and a data-quality dismissal read it: its code, subject,
    sentence parameters and related rows (``{kind, id, name}``)."""

    code: str
    subject_kind: str
    subject_id: str
    params: Json
    related: list[Json] = field(default_factory=lambda: [])

    @property
    def severity(self) -> str:
        return NOTICE_SEVERITY[self.code]


def sort_conditions(found: Iterable[Condition]) -> list[Condition]:
    """``sortNotices``: block, then warn, then info; ties keep their order."""
    return sorted(found, key=lambda c: _SEVERITY_ORDER[c.severity])


def _from_notice(n: Any) -> Condition:
    """A kitchen or recipes ``Notice`` as a ``Condition``."""
    return Condition(
        n.code,
        n.subject_kind,
        n.subject_id,
        dict(n.params),
        [{"kind": r.kind, "id": r.id, "name": r.name} for r in n.related],
    )


def dismissal_key(c: Condition) -> DismissalKey:
    """``dismissalKey``: the key a dismissal of this notice is stored under."""
    if c.code in _PAIR_CODES:
        food = next((r for r in c.related if r["kind"] == "food"), None)
        if food is not None:
            subject, related = normalize_pair_ids(c.subject_id, str(food["id"]))
            return DismissalKey(c.code, c.subject_kind, subject, related)
    scope = c.params.get("dismissScope") if c.code in _SCOPED_CODES else None
    return DismissalKey(
        c.code, c.subject_kind, c.subject_id, scope if isinstance(scope, str) else ""
    )


# ---------------------------------------------------------------------------
# The household's clock (``householdClock``)


@dataclass(frozen=True, slots=True)
class HouseholdClock:
    today: str
    timezone: str


async def household_clock(
    actor: Actor, household_id: str, now: datetime | None = None
) -> HouseholdClock:
    config = await household.config_wire(actor, household_id)
    tz = str(config["effective_timezone"])
    return HouseholdClock(profile.date_in_tz(now or clock.now(), tz), tz)


# ---------------------------------------------------------------------------
# The conditions (``noticesFor`` with ``actionable``, ``includeDismissed`` and
# ``allergens``, as far as a sync reads it: the notices that have a kind)


def _running_low(
    listed: Sequence[foods.Food],
    items: Sequence[kitchen.Item],
    lines: Sequence[kitchen.Line],
    today: str,
) -> list[Condition]:
    """``runningLowNotices``: usuals below their level and not on the list."""
    by_id = foods.effective_foods_from_listed(listed)
    # Only the usuals kept when low are resolved: an effective food keeps its
    # plain food's restock settings and generic food.
    usuals = [by_id[f.id] for f in listed if f.restock_when_low]
    stock = [foods.StockRow(i.kind, i.food_id, i.amount, i.unit) for i in items]
    refs = {f.id: kitchen.FoodRef(f.id, f.generic_food_id) for f in listed}
    line_refs = [(line.food_id, line.checked) for line in lines]
    out: list[Condition] = []
    for due in foods.usuals_due(usuals, stock, today, -1, by_id):
        if due.trigger != "low":
            continue
        food = due.food.food
        if kitchen.on_grocery_list(food.id, line_refs, refs):
            continue
        out.append(
            Condition(
                "grocery.running_low",
                "food",
                food.id,
                {
                    "name": foods.food_display_name(food),
                    "foodId": food.id,
                    "reason": due.reason,
                    "dismissScope": food.last_restocked_on or "",
                },
            )
        )
    return out


def _weigh_ins_due(
    latest: Sequence[Mapping[str, Any]], today: str, tz: str
) -> list[Condition]:
    """``weighInDueNotices``: members whose latest weigh-in is a week old or more."""
    out: list[Condition] = []
    for row in latest:
        user_id, name = str(row["user_id"]), str(row["display_name"])
        last_on = profile.date_in_tz(js_date.parse(str(row["last_logged_at"])), tz)
        days = kitchen.days_until_expiry(last_on, today)
        if days < WEIGH_IN_DUE_AFTER_DAYS:
            continue
        out.append(
            Condition(
                "nutrition.weigh_in_due",
                "member",
                user_id,
                {
                    "name": name,
                    "days": days,
                    "lastWeighedOn": last_on,
                    "dismissScope": last_on,
                },
                [{"kind": "member", "id": user_id, "name": name}],
            )
        )
    return out


@dataclass(frozen=True, slots=True)
class _RecipeInput:
    id: str
    name: str


@dataclass(frozen=True, slots=True)
class _IngredientInput:
    recipe_id: str
    display_name: str
    food_id: str | None


@dataclass(frozen=True, slots=True)
class _MealInput:
    """One recipe meal of the days ahead: the person who eats it and the
    ingredients of the version they were logged on."""

    recipe: _RecipeInput
    day: str
    person: kitchen.AllergenMember
    ingredients: Sequence[_IngredientInput]


@dataclass(frozen=True, slots=True)
class _AllergenInput:
    today: str
    members: Sequence[kitchen.AllergenMember]
    lines: Sequence[kitchen.Line]
    meals: Sequence[_MealInput]
    items: Sequence[kitchen.Item]
    foods_by_id: Mapping[str, foods.EffectiveFood]


def _with_params(n: Condition, extra: Json) -> Condition:
    return replace(n, params={**n.params, **extra})


def _grocery_conflicts(i: _AllergenInput) -> list[Condition]:
    out: list[Condition] = []
    for line in i.lines:
        if line.checked:
            continue
        food = i.foods_by_id.get(line.food_id) if line.food_id else None
        found = kitchen.allergen_notices(
            line.id, line.display_name, i.members, food.food.allergens if food else None
        )
        if not found:
            continue
        extra: Json = {"name": line.display_name}
        if line.food_id:
            extra["foodId"] = line.food_id
        out.append(_with_params(_from_notice(found[0]), extra))
    return out


def _recipe_conflicts(i: _AllergenInput) -> list[Condition]:
    out: list[Condition] = []
    for meal in i.meals:
        rows = meal.ingredients
        found_foods = [
            i.foods_by_id[r.food_id]
            for r in rows
            if r.food_id and r.food_id in i.foods_by_id
        ]
        all_catalogued = all(r.food_id and r.food_id in i.foods_by_id for r in rows)
        match = kitchen.match_allergens(
            " ".join(r.display_name for r in rows),
            [meal.person],
            [a for f in found_foods for a in (f.food.allergens or [])]
            if all_catalogued
            else None,
        )
        if match is None or match == "unknown":
            continue
        hit, labels = match
        _merge_recipe_allergen(
            out,
            Condition(
                "recipe.allergen",
                "recipe",
                meal.recipe.id,
                {
                    "allergens": labels,
                    "name": meal.recipe.name,
                    "recipeName": meal.recipe.name,
                    "plannedOn": meal.day,
                },
                [
                    {
                        "kind": "member",
                        "id": m.user_id or m.display_name,
                        "name": m.display_name,
                    }
                    for m in hit
                ],
            ),
        )
    return out


def _fridge_conflicts(i: _AllergenInput) -> list[Condition]:
    check_members = [
        ProductCheckMember(
            id=m.user_id or m.display_name,
            name=m.display_name,
            allergens=[code for code, _ in m.allergens],
            dislikes=[],
            warn_traces=False,
            compare_goals=False,
        )
        for m in i.members
    ]
    out: list[Condition] = []
    for item in i.items:
        food = i.foods_by_id.get(item.food_id) if item.food_id else None
        if food is None:
            continue
        product = foods.product_check_from_food(food.food)
        by_member = {
            m.id: check_product_for_member(product, m, {}) for m in check_members
        }
        hit: list[ProductCheckMember] = []
        labels: dict[str, None] = {}
        for member in check_members:
            block = next(
                (
                    n
                    for n in by_member.get(member.id, [])
                    if n.code == "food.product_allergen"
                ),
                None,
            )
            if block is None:
                continue
            hit.append(member)
            for label in cast("list[Any]", block.params.get("allergens") or []):
                labels[str(label)] = None
        if not hit:
            continue
        out.append(
            Condition(
                "food.product_allergen",
                "fridge_item",
                item.id,
                {
                    "allergens": list(labels),
                    "name": item.display_name,
                    "foodId": food.food.id,
                },
                [{"kind": "member", "id": m.id, "name": m.name} for m in hit],
            )
        )
    return out


def allergen_conditions(i: _AllergenInput) -> list[Condition]:
    """``allergenConditionNotices``: one block notice per conflict, open grocery
    lines, then the recipe meals of the next week, then fridge items."""
    if not any(m.allergens for m in i.members):
        return []
    return [*_grocery_conflicts(i), *_recipe_conflicts(i), *_fridge_conflicts(i)]


def _merge_recipe_allergen(found: list[Condition], n: Condition) -> None:
    """``mergeRecipeAllergenNotice``: one allergen notice per recipe."""
    same = next(
        (
            o
            for o in found
            if o.code == n.code
            and o.subject_kind == n.subject_kind
            and o.subject_id == n.subject_id
        ),
        None,
    )
    if same is None or n.subject_kind != "recipe":
        found.append(n)
        return
    related: dict[str, Json] = {}
    for row in [*same.related, *n.related]:
        related[f"{row['kind']}:{row['id']}"] = row
    labels: dict[str, None] = {}
    for label in [
        *cast("list[Any]", same.params.get("allergens") or []),
        *cast("list[Any]", n.params.get("allergens") or []),
    ]:
        labels[label] = None
    days = [
        d
        for d in (same.params.get("plannedOn"), n.params.get("plannedOn"))
        if isinstance(d, str)
    ]
    same.related = list(related.values())
    params = {**same.params, "allergens": list(labels)}
    if days:
        params["plannedOn"] = sorted(days)[0]
    same.params = params


async def household_conditions(
    actor: Actor, household_id: str, at: HouseholdClock
) -> list[Condition]:
    """The household's notices that feed a notification kind, dismissed ones
    included (a dismissed condition that is still true must read as true), in
    ``noticesFor``'s order."""
    today, tz = at.today, at.timezone
    async with run(actor) as tx:
        items = await kitchen.list_items(tx, household_id)
        lines = await kitchen.list_lines(tx, household_id)
        grocery = await kitchen.grocery_context(tx, household_id)
        listed = await foods.list_foods(foods.store_of(tx), household_id)
        latest = await repo.latest_weigh_ins(tx, household_id)
        members = await kitchen.allergen_members(tx, household_id)
    raw: list[Condition] = [
        _from_notice(n) for n in kitchen.fridge_notices(items, today, grocery)
    ]
    raw.extend(_running_low(listed, items, lines, today))
    raw.extend(_weigh_ins_due(latest, today, tz))
    if any(m.allergens for m in members):
        raw.extend(
            await _allergen_conditions_of(
                actor, household_id, today, tz, members, items, lines, listed
            )
        )
    return sort_conditions(raw)


async def _allergen_conditions_of(
    actor: Actor,
    household_id: str,
    today: str,
    zone: str,
    members: Sequence[kitchen.AllergenMember],
    items: Sequence[kitchen.Item],
    lines: Sequence[kitchen.Line],
    listed: Sequence[foods.Food],
) -> list[Condition]:
    db = recipes.Db(actor)
    allergic = {
        m.user_id.lower(): m for m in members if m.user_id is not None and m.allergens
    }
    async with run(actor) as tx:
        upcoming = await recipes.upcoming_recipe_needs(
            tx,
            household_id,
            today,
            recipes.shift_day(today, ALLERGEN_NOTICE_DAYS - 1),
            recipes.household_days(zone),
        )
    # Only a person's own meal can hurt them: the one who eats it, on the version
    # they logged it on.
    meals = [m for m in upcoming if m.owner_id.lower() in allergic]
    recipe_ids = list(dict.fromkeys(m.recipe_id for m in meals))
    bases = {
        recipe_id: list(await db.list_ingredients(household_id, recipe_id))
        for recipe_id in recipe_ids
    }
    overrides = (
        list(await db.list_overrides_for_recipes(household_id, recipe_ids))
        if any(m.recipe_version != "base" for m in meals)
        else []
    )
    foods_by_id = dict(foods.effective_foods_from_listed(listed))
    async with run(actor) as tx:
        catalog = await foods.effective_foods_by_ids(
            foods.store_of(tx),
            household_id,
            [
                *(r.food_id for rows in bases.values() for r in rows if r.food_id),
                *(o.food_id for o in overrides if o.food_id),
            ],
        )
        for food_id, food in catalog.items():
            foods_by_id.setdefault(food_id, food)
        unlisted = [
            fid
            for fid in dict.fromkeys(
                [*(line.food_id for line in lines), *(i.food_id for i in items)]
            )
            if fid and fid not in foods_by_id
        ]
        if unlisted:
            foods_by_id.update(
                await foods.effective_foods_by_ids(
                    foods.store_of(tx), household_id, unlisted
                )
            )

    def ingredients_of(meal: recipes.UpcomingRecipeMeal) -> list[_IngredientInput]:
        base = bases[meal.recipe_id]
        if meal.recipe_version == "base":
            return [
                _IngredientInput(r.recipe_id, r.display_name, r.food_id) for r in base
            ]
        mine = recipes.variant_for(meal.recipe_id, base, overrides, meal.owner_id)
        return [
            _IngredientInput(meal.recipe_id, v.line.display_name, v.line.food_id)
            for v in mine.lines
        ]

    return allergen_conditions(
        _AllergenInput(
            today=today,
            members=members,
            lines=lines,
            meals=[
                _MealInput(
                    _RecipeInput(m.recipe_id, m.recipe_name),
                    m.day,
                    allergic[m.owner_id.lower()],
                    ingredients_of(m),
                )
                for m in meals
            ],
            items=items,
            foods_by_id=foods_by_id,
        )
    )


# ---------------------------------------------------------------------------
# Data-quality marks a person dismisses for the household (``dismissNotice``): the
# dismissible notices the inbox does not carry


async def _open_marks(
    actor: Actor, household_id: str, code: str, at: HouseholdClock
) -> list[Condition]:
    """The open notices of ``code``, dismissed ones included."""
    today = at.today
    if code == "grocery.restocked":
        async with run(actor) as tx:
            lines = await kitchen.list_lines(tx, household_id)
            items = await kitchen.list_items(tx, household_id)
        return [_from_notice(n) for n in kitchen.restock_notices(lines, items, today)]
    if code == "plan.missing_ingredient":
        return [
            _from_notice(n)
            for n in await recipes.open_plan_notices(
                actor, household_id, today, at.timezone, include_dismissed=True
            )
        ]
    if code == "food.possible_duplicate":
        async with run(actor) as tx:
            pairs = await foods.open_possible_duplicates(
                foods.store_of(tx), household_id
            )
        return [
            Condition(
                "food.possible_duplicate",
                "food",
                p.subject.id,
                {
                    "rule": p.rule,
                    "name": foods.food_display_name(p.subject),
                    "foodId": p.subject.id,
                },
                [
                    {
                        "kind": "food",
                        "id": p.related.id,
                        "name": foods.food_display_name(p.related),
                    }
                ],
            )
            for p in pairs
        ]
    return []


class NoticeDismissError(ApiError):
    def __init__(self, message: str) -> None:
        super().__init__(Code.invalid_input, message)


def assert_dismissible_code(code: str) -> None:
    """``assertDismissibleCode``."""
    if code not in NOTICE_SEVERITY:
        raise NoticeDismissError("Unknown notice.")
    if NOTICE_SEVERITY[code] == "block" or code not in DISMISSIBLE_CODES:
        raise NoticeDismissError(
            "This notice can't be dismissed; fix the cause instead."
        )


async def dismiss_mark(
    actor: Actor,
    household_id: str,
    user_id: str,
    *,
    code: str,
    subject_kind: str,
    subject_id: str,
    related_id: str | None,
) -> Dismissal:
    """Dismisses an open data-quality mark for the whole household."""
    assert_dismissible_code(code)
    at = await household_clock(actor, household_id)
    key = lookup_dismissal_key(
        code, subject_kind, subject_id, related_id, pair=code in _PAIR_CODES
    )
    wanted = key_string(key)
    marks = await _open_marks(actor, household_id, code, at)
    if not any(key_string(dismissal_key(m)) == wanted for m in marks):
        raise NoticeDismissError(NOT_OPEN)
    async with run(actor) as tx:
        return await dismissals_store.insert(tx, household_id, key, user_id)


# ---------------------------------------------------------------------------
# The one-tap actions (``notice-actions.ts``): a usual running low goes on the
# grocery list, and what the recipe meals are missing goes on it. What to add is
# never the caller's: the notice is looked up again from the household's data as it
# is now, and an action on a notice that is no longer open writes nothing.

ACTIONABLE_NOTICE_CODES = ("grocery.running_low", "plan.missing_ingredient")


def is_actionable_code(code: str) -> bool:
    return code in ACTIONABLE_NOTICE_CODES


@dataclass(frozen=True, slots=True)
class NoticeActed:
    """``NoticeActionResult``: ``added`` (lines put on the list, and the foods whose
    stock could not be counted, added at the recipe's amount), or ``gone``."""

    status: Literal["added", "gone"]
    name: str | None = None
    count: int = 0
    check_names: tuple[str, ...] = ()


GONE = NoticeActed("gone")


async def _open_running_low(
    actor: Actor, household_id: str, today: str
) -> tuple[list[Condition], list[foods.Food]]:
    """``noticesFor``'s running-low notices the household has not dismissed."""
    async with run(actor) as tx:
        items = await kitchen.list_items(tx, household_id)
        lines = await kitchen.list_lines(tx, household_id)
        listed = await foods.list_foods(foods.store_of(tx), household_id)
        dismissed = dismissed_key_set(await list_for_household(tx, household_id))
    found = [
        c
        for c in _running_low(listed, items, lines, today)
        if key_string(dismissal_key(c)) not in dismissed
    ]
    return found, listed


async def act_on_notice(
    actor: Actor, household_id: str, code: str, subject_id: str, at: HouseholdClock
) -> NoticeActed:
    """``actOnNotice``: the action of the open ``code`` notice about the food
    ``subject_id``. A kitchen refusal ("Add a store first.") goes through; a second
    call for a notice it resolved is ``gone`` and writes nothing."""
    if code == "grocery.running_low":
        open_now, listed = await _open_running_low(actor, household_id, at.today)
        notice = next((c for c in open_now if c.subject_id == subject_id), None)
        if notice is None:
            return GONE
        food = next((f for f in listed if f.id == subject_id), None)
        if food is None:
            return GONE
        # The write the restock run makes for a usual: its store and amount (or the
        # default pick), never doubled.
        if food.kind == "supply":
            await kitchen.add_line(
                actor,
                household_id,
                kind="supply",
                name=food.name,
                food_id=food.id,
                source="restock",
            )
        else:
            await kitchen.add_line(
                actor, household_id, kind="food", food_id=food.id, source="restock"
            )
        return NoticeActed("added", str(notice.params.get("name")), 1)
    if code != "plan.missing_ingredient":
        raise ValueError(f"no one-tap action: {code}")
    plan_notice = next(
        (
            n
            for n in await recipes.open_plan_notices(
                actor, household_id, at.today, at.timezone
            )
            if n.subject_kind == "food" and n.subject_id == subject_id
        ),
        None,
    )
    if plan_notice is None:
        return GONE
    lines = await recipes.plan_missing_lines_of_food(
        actor, household_id, at.today, at.timezone, subject_id
    )
    if not lines:
        return GONE
    # Under the household's ``plan-missing`` lock, as ``planTransaction`` runs it.
    added = await recipes.add_missing_to_groceries(actor, household_id, lines)
    if not added.added:
        return GONE
    return NoticeActed(
        "added",
        str(plan_notice.params.get("name")),
        len(added.added),
        tuple(dict.fromkeys(line.display_name for line, _ in added.unknown)),
    )


# ---------------------------------------------------------------------------
# The stored rows


@dataclass(frozen=True, slots=True)
class NotificationRow:
    id: str
    household_id: str
    recipient_user_id: str
    kind: str
    bucket: Bucket
    source: Literal["condition", "event"]
    notice_key: str
    subject_kind: str | None
    subject_id: str | None
    actor_user_id: str | None
    payload: Json
    created_at: str
    read_at: str | None
    snoozed_until: str | None
    snoozed_by: str | None
    dismissed_at: str | None
    dismissed_by: str | None
    resolved_at: str | None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return profile.js_iso(value)
    return js_date.iso_string(js_date.parse(str(value)))


def _id(value: Any) -> str | None:
    return None if value is None else str(value)


def row_from_db(row: Mapping[str, Any]) -> NotificationRow:
    return NotificationRow(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        recipient_user_id=str(row["recipient_user_id"]),
        kind=str(row["kind"]),
        bucket=row["bucket"],
        source=row["source"],
        notice_key=str(row["notice_key"]),
        subject_kind=row["subject_kind"],
        subject_id=_id(row["subject_id"]),
        actor_user_id=_id(row["actor_user_id"]),
        payload=dict(row["payload"] or {}),
        created_at=_iso(row["created_at"]) or "",
        read_at=_iso(row["read_at"]),
        snoozed_until=_iso(row["snoozed_until"]),
        snoozed_by=_id(row["snoozed_by"]),
        dismissed_at=_iso(row["dismissed_at"]),
        dismissed_by=_id(row["dismissed_by"]),
        resolved_at=_iso(row["resolved_at"]),
    )


def _rows(found: Iterable[Mapping[str, Any]]) -> list[NotificationRow]:
    return [row_from_db(r) for r in found]


def _canonical(value: Any) -> str:
    """``canonicalJson``: object keys sorted, so two values that differ only in key
    order compare equal."""
    if isinstance(value, list | tuple):
        items = cast("Sequence[Any]", value)
        return "[" + ",".join(_canonical(v) for v in items) + "]"
    if isinstance(value, dict):
        mapping = cast("dict[Any, Any]", value)
        entries: list[tuple[Any, Any]] = sorted(
            mapping.items(), key=lambda kv: str(kv[0])
        )
        return (
            "{"
            + ",".join(f"{json_stringify(str(k))}:{_canonical(v)}" for k, v in entries)
            + "}"
        )
    return json_stringify(js_json(value))


def condition_payload(c: Condition) -> Json:
    return {"code": c.code, "params": c.params, "related": c.related}


@dataclass(frozen=True, slots=True)
class SyncPlan:
    insert: list[Json]
    resolve: list[str]
    # (row id, new payload): open rows whose condition reads differently now.
    update: list[tuple[str, Json]]


def sync_plan(
    *,
    household_id: str,
    conditions: Sequence[Condition],
    rows: Sequence[NotificationRow],
    members: Sequence[str],
    now: datetime,
    new_id: Callable[[], str] = fresh_id,
) -> SyncPlan:
    """``syncConditions``: what to write so the stored rows match the conditions true
    now. A personal kind goes to the member it names, a household kind to every
    member; an open row whose condition is gone is resolved."""
    now_iso = profile.js_iso(now)
    open_rows: dict[str, NotificationRow] = {}
    for row in rows:
        if row.source == "condition" and row.resolved_at is None:
            open_rows[f"{row.recipient_user_id}|{row.notice_key}"] = row
    wanted: set[str] = set()
    insert: list[Json] = []
    update: list[tuple[str, Json]] = []
    for c in conditions:
        kind = kind_for_code(c.code)
        if kind is None:
            continue
        spec = NOTIFICATION_KINDS[kind]
        notice_key = key_string(dismissal_key(c))
        recipients = (
            [m for m in members if c.subject_kind == "member" and m == c.subject_id]
            if spec.bucket == "personal"
            else list(members)
        )
        for member in recipients:
            slot = f"{member}|{notice_key}"
            if slot in wanted:
                continue
            wanted.add(slot)
            existing = open_rows.get(slot)
            payload = condition_payload(c)
            if existing is not None:
                if _canonical(existing.payload) != _canonical(payload):
                    update.append((existing.id, payload))
                continue
            insert.append(
                {
                    "id": new_id(),
                    "household_id": household_id,
                    "recipient_user_id": member,
                    "kind": kind,
                    "bucket": spec.bucket,
                    "source": "condition",
                    "notice_key": notice_key,
                    "subject_kind": c.subject_kind,
                    "subject_id": c.subject_id,
                    "actor_user_id": None,
                    "payload": payload,
                    "created_at": now_iso,
                    "read_at": None,
                    "snoozed_until": None,
                    "snoozed_by": None,
                    "dismissed_at": None,
                    "dismissed_by": None,
                    "resolved_at": None,
                }
            )
    resolve = [
        row.id
        for row in rows
        if row.source == "condition"
        and row.resolved_at is None
        and f"{row.recipient_user_id}|{row.notice_key}" not in wanted
    ]
    return SyncPlan(insert, resolve, update)


async def sync_household(
    actor: Actor,
    household_id: str,
    *,
    now: datetime | None = None,
    conditions: Sequence[Condition] | None = None,
    day: HouseholdClock | None = None,
) -> SyncPlan:
    """``syncHouseholdNotifications``: the household's stored rows brought up to what
    is true now, the reads and the writes in one transaction. ``day`` is the
    household's day and zone when the caller has just read them."""
    at = now or clock.now()
    if conditions is None:
        conditions = await household_conditions(
            actor, household_id, day or await household_clock(actor, household_id, at)
        )
    async with run(actor) as tx:
        members = [
            str(m["user_id"]) for m in await household.list_members(actor, household_id)
        ]
        rows = _rows(await repo.list_open_conditions(tx, household_id))
        plan = sync_plan(
            household_id=household_id,
            conditions=conditions,
            rows=rows,
            members=members,
            now=at,
        )
        if plan.insert:
            await repo.insert_many(tx, plan.insert)
        if plan.resolve:
            await repo.update(
                tx, household_id, plan.resolve, {"resolved_at": profile.js_iso(at)}
            )
        if plan.update:
            await repo.update_payloads(tx, household_id, plan.update)
    return plan


async def try_sync_household(
    actor: Actor, household_id: str, day: HouseholdClock | None = None
) -> SyncPlan | None:
    """``trySyncHouseholdNotifications``: a failure is logged, not raised."""
    try:
        return await sync_household(actor, household_id, day=day)
    except Exception as err:
        logger.error(
            "[notifications] household=%s sync failed: %s", household_id[:8], err
        )
        return None


# ---------------------------------------------------------------------------
# The inbox


def is_new(row: NotificationRow, now_iso: str) -> bool:
    """``isNewNotification``: never opened, or back from a snooze that ended after
    it was last opened."""
    if row.read_at is None:
        return True
    return (
        row.snoozed_until is not None
        and row.snoozed_until <= now_iso
        and row.read_at < row.snoozed_until
    )


@dataclass(frozen=True, slots=True)
class Inbox:
    unread: int
    today: list[NotificationRow]
    earlier: list[NotificationRow]
    snoozed: list[NotificationRow]


def _local_date(iso: str, tz: str) -> str:
    return profile.date_in_tz(js_date.parse(iso), tz)


def inbox_for(
    *,
    rows: Sequence[NotificationRow],
    prefs: Sequence[Pref],
    now: datetime,
    household_dismissals: Sequence[Dismissal],
    timezone: str,
    bucket: str = "all",
) -> Inbox:
    """``inboxFor``: one person's inbox from their rows and preference rows."""
    now_iso = profile.js_iso(now)
    today = profile.date_in_tz(now, timezone)
    dismissed_by: dict[str, set[str | None]] = {}
    for d in household_dismissals:
        dismissed_by.setdefault(key_string(d.key), set()).add(d.dismissed_by)

    def hidden_by_household(row: NotificationRow) -> bool:
        who = dismissed_by.get(row.notice_key)
        if who is None:
            return False
        return row.recipient_user_id in who if row.bucket == "personal" else True

    visible: list[NotificationRow] = []
    for row in rows:
        if row.resolved_at is not None or row.dismissed_at is not None:
            continue
        if bucket != "all" and row.bucket != bucket:
            continue
        if not kind_enabled(prefs, row.kind):
            continue
        locked = not NOTIFICATION_KINDS[row.kind].can_disable
        if not locked and row.source == "condition" and hidden_by_household(row):
            continue
        visible.append(row)

    def waiting(row: NotificationRow) -> bool:
        return row.snoozed_until is not None and row.snoozed_until > now_iso

    shown = sorted(
        (r for r in visible if not waiting(r)),
        key=cmp_to_key(lambda a, b: locale_compare(b.created_at, a.created_at)),
    )
    return Inbox(
        unread=sum(1 for r in shown if is_new(r, now_iso)),
        today=[r for r in shown if _local_date(r.created_at, timezone) == today],
        earlier=[r for r in shown if _local_date(r.created_at, timezone) != today],
        snoozed=sorted(
            (r for r in visible if waiting(r)),
            key=cmp_to_key(
                lambda a, b: locale_compare(
                    a.snoozed_until or "", b.snoozed_until or ""
                )
            ),
        ),
    )


async def inbox_rows(
    actor: Actor, household_id: str, user_id: str
) -> tuple[list[NotificationRow], list[Pref], list[Dismissal]]:
    """What ``load_inbox`` reads, unshaped: the person's rows, their choices and the
    household dismissals (the web's inbox shapes them itself)."""
    async with run(actor) as tx:
        rows = _rows(await repo.list_for_recipient(tx, household_id, user_id))
        prefs = await settings.prefs_of(tx, household_id, user_id)
        found = await dismissals_store.list_for_household(tx, household_id)
    return rows, list(prefs), list(found)


async def load_inbox(
    actor: Actor,
    household_id: str,
    user_id: str,
    *,
    now: datetime,
    timezone: str,
    bucket: str = "all",
) -> Inbox:
    """``loadInbox``: the person's rows, their choices and the household dismissals."""
    async with run(actor) as tx:
        rows = _rows(await repo.list_for_recipient(tx, household_id, user_id))
        prefs = await settings.prefs_of(tx, household_id, user_id)
        found = await dismissals_store.list_for_household(tx, household_id)
    return inbox_for(
        rows=rows,
        prefs=prefs,
        now=now,
        household_dismissals=found,
        timezone=timezone,
        bucket=bucket,
    )


# ---------------------------------------------------------------------------
# Sentences (``copy/notifications.ts``, ``copy/notices.ts``)

_MISSING = object()
_WEEKDAY_SHORT = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTH_SHORT = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _string(value: Any) -> str:
    """``String(value)`` of JSON data (``undefined`` for a missing value)."""
    if value is _MISSING:
        return "undefined"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return number_to_string(float(value))
    if isinstance(value, list):
        items = cast("list[Any]", value)
        return ",".join("" if v is None else _string(v) for v in items)
    if isinstance(value, dict):
        return "[object Object]"
    return str(value)


def _number(value: Any) -> float:
    """``Number(value)`` of JSON data."""
    if value is _MISSING:
        return math.nan
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        return string_to_number(value)
    if isinstance(value, list):
        items = cast("list[Any]", value)
        return (
            0.0 if not items else (_number(items[0]) if len(items) == 1 else math.nan)
        )
    return math.nan


def _text(value: Any) -> str | None:
    """A string with something in it, else None (``text`` in copy/notifications)."""
    return value if isinstance(value, str) and js_trim(value) != "" else None


def _weekday_long(iso: str) -> str:
    try:
        return kitchen.weekday_long(iso)
    except ValueError:
        return "Invalid Date"


def _allergen_sentence(
    p: Mapping[str, Any], related: Sequence[Mapping[str, Any]]
) -> str:
    allergens = p.get("allergens")
    labels = [
        _string(a)
        for a in (cast("list[Any]", allergens) if isinstance(allergens, list) else [])
    ]
    names = ", ".join(_string(r.get("name", _MISSING)) for r in related)
    return f"Contains {kitchen.format_allergen_list(labels)} — {names}."


def notice_sentence(
    code: str, p: Mapping[str, Any], related: Sequence[Mapping[str, Any]]
) -> str:
    """``noticeSentence`` for the codes a stored condition carries."""

    def get(key: str) -> Any:
        return p.get(key, _MISSING)

    def expiry_line() -> str:
        return (
            f"{_string(get('name'))} {_string(_number(get('amount')))} "
            f"{_string(get('unit'))} expires {_string(get('expiresOn'))}"
        )

    if code == "fridge.expired":
        if get("onGroceryList") == "yes":
            return f"{_string(get('name'))} expired · {kitchen.ON_GROCERY_LIST_TEXT}"
        return expiry_line()
    if code == "fridge.expiring":
        if get("onGroceryList") == "yes":
            days = _number(get("daysLeft"))
            when = (
                "today"
                if days == 0
                else "tomorrow"
                if days == 1
                else _weekday_long(_string(get("expiresOn")))
            )
            return f"{_string(get('name'))} expires {when} · {kitchen.ON_GROCERY_LIST_TEXT}"
        return expiry_line()
    if code in ("grocery.allergen", "recipe.allergen", "food.product_allergen"):
        return _allergen_sentence(p, related)
    if code == "grocery.running_low":
        return f"Running low: {_string(get('name'))} ({_string(get('reason'))})"
    if code == "nutrition.weigh_in_due":
        days = _number(get("days"))
        return (
            f"{_string(get('name'))} hasn't weighed in for {_string(days)} "
            f"day{'' if days == 1 else 's'}"
        )
    raise ValueError(f"{code} has no stored sentence")


def _day_text(day: str) -> str:
    """ "Tue, Dec 1" for a ``YYYY-MM-DD`` date, or the text as it came."""
    at = js_date.parse(f"{day}T12:00:00Z")
    if math.isnan(at):
        return day
    y, mo, d, *_ = js_date.fields(at)
    weekday = (math.floor(at / _DAY_MS) + 3) % 7  # 1970-01-01 was a Thursday
    del y
    return f"{_WEEKDAY_SHORT[weekday]}, {_MONTH_SHORT[mo - 1]} {d}"


def _place_text(slot: Any, day: Any) -> str | None:
    d = _text(day)
    where = _text(slot)
    if d is None:
        return where
    return f"{where} on {_day_text(d)}" if where else _day_text(d)


# What a ``week_plan_changes`` event said about a repeat: the notices already stored
# keep reading, whatever the week plan is now.
_SUNDAY_FIRST = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
_WEEKDAY_LONG = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
_CALENDAR_DAY = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")


def _is_calendar_day(value: object) -> bool:
    """A real calendar day written ``YYYY-MM-DD``."""
    if not isinstance(value, str):
        return False
    match = _CALENDAR_DAY.fullmatch(value)
    if match is None:
        return False
    year, month, day = (int(g) for g in match.groups())
    if year < 1:
        return False
    try:
        datetime(year, month, day)
    except ValueError:
        return False
    return True


def _list_words(items: Sequence[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _repeat_words(repeat: str, days: Sequence[int], starts_on: str) -> str:
    """How a repeat repeats, in words: ``every day``, ``on weekdays``, ``on Mon and
    Sat`` (``days`` count from Sunday)."""
    if repeat == "daily":
        return "every day"
    if repeat == "weekly":
        weekday = datetime.fromisoformat(starts_on[:10]).weekday()
        return f"every week on {_WEEKDAY_LONG[weekday]}"
    if repeat == "weekdays":
        return "on weekdays"
    return "on " + _list_words(
        [_SUNDAY_FIRST[d] for d in sorted(days, key=lambda d: (d + 6) % 7)]
    )


def _repeat_text(repeat: Any, days: Any, day: Any) -> str | None:
    listed: list[Any] = cast("list[Any]", days) if isinstance(days, list) else []
    picked = [
        int(d)
        for d in listed
        if isinstance(d, int | float)
        and not isinstance(d, bool)
        and float(d).is_integer()
        and 0 <= d <= 6
    ]
    if repeat in ("daily", "weekdays"):
        return _repeat_words(str(repeat), [], "")
    if repeat == "weekly":
        return (
            _repeat_words("weekly", [], day)
            if isinstance(day, str) and _is_calendar_day(day)
            else "every week"
        )
    if repeat == "days":
        return (
            _repeat_words("days", list(dict.fromkeys(picked)), "") if picked else None
        )
    return None


def event_sentence(row: NotificationRow, actor_name: str) -> str:
    """``eventSentence``: names frozen in the payload, the actor's read now."""
    p = row.payload
    if row.kind == "recipe_changes":
        return f"{actor_name} removed {_text(p.get('recipeName')) or 'a recipe'}."
    if row.kind == "week_plan_changes":
        recipe = _text(p.get("recipeName")) or "a recipe"
        place = _place_text(p.get("slot"), p.get("date"))
        change = p.get("change")
        if change == "unplanned":
            series = " and every one after" if p.get("scope") == "series" else ""
            return f"{actor_name} took {recipe} off {place or 'the plan'}{series}."
        if change == "moved":
            source = _place_text(p.get("fromSlot"), p.get("fromDate"))
            return (
                f"{actor_name} moved {recipe}{f' from {source}' if source else ''} "
                f"to {place or 'another day'}."
            )
        repeats = _repeat_text(p.get("repeat"), p.get("days"), p.get("date"))
        return (
            f"{actor_name} planned {recipe}{f' for {place}' if place else ''}"
            f"{f', repeating {repeats}' if repeats else ''}."
        )
    if row.kind == "new_usuals":
        food = _text(p.get("foodName")) or "a food"
        product = _text(p.get("productName"))
        return f"{actor_name} added {food} to the usuals{f' with {product}' if product else ''}."
    raise ValueError(f"{row.kind} is not an event")


_CONTAINS = "Contains "


def condition_sentence(row: NotificationRow) -> str:
    p = row.payload
    raw_params = p.get("params")
    params: dict[str, Any] = (
        cast("dict[str, Any]", raw_params) if isinstance(raw_params, dict) else {}
    )
    raw_related = p.get("related")
    related: list[Mapping[str, Any]] = (
        cast("list[Mapping[str, Any]]", raw_related)
        if isinstance(raw_related, list)
        else []
    )
    sentence = notice_sentence(str(p.get("code")), params, related)
    name = _text(params.get("name"))
    if row.kind == "allergens" and name is not None and sentence.startswith(_CONTAINS):
        return f"{name} contains {sentence[len(_CONTAINS) :]}"
    return sentence


def notification_sentence(row: NotificationRow, actor_name: str) -> str:
    return (
        event_sentence(row, actor_name)
        if row.source == "event"
        else condition_sentence(row)
    )


def actor_name_of(row: NotificationRow, names: Mapping[str, str]) -> str:
    found = names.get(row.actor_user_id) if row.actor_user_id else None
    return found if found is not None else "Someone"


# Where the household app shows what a notification is about (``notificationOpenPath``).
def open_path(row: NotificationRow) -> str:
    sid = row.subject_id
    match row.kind:
        case "food_expiring":
            return "/kitchen/fridge"
        case "running_low":
            return "/kitchen/groceries"
        case "weigh_in_due":
            return "/"
        case "allergens":
            if row.subject_kind == "recipe":
                return f"/recipes/{sid}" if sid else "/recipes"
            if row.subject_kind == "fridge_item":
                return "/kitchen/fridge"
            if row.subject_kind == "food":
                return f"/foods/{sid}" if sid else "/kitchen/groceries"
            return "/kitchen/groceries"
        case "recipe_changes" | "week_plan_changes":
            return "/recipes"
        case _:
            return "/kitchen/usuals"


# The input that takes each subject's id (``NOTICE_KIND_INPUT``).
_KIND_INPUT: Mapping[str, str] = {
    "food": "food_id",
    "recipe": "recipe_id",
    "recipe_ingredient": "ingredient_id",
    "fridge_item": "id",
    "grocery_line": "id",
    "member": "user_id",
}


def id_tag(value: str, param: str = "id") -> str:
    return f" [{param}: {value}]"


def subject_id_tag(kind: str, subject_id: str) -> str:
    return id_tag(subject_id, _KIND_INPUT.get(kind, "id"))


def wire_line(n: Mapping[str, Any], waiting: bool) -> str:
    """``lineOf``: the sentence, what to know before acting on it, then every id an
    agent can pass on. A snoozed row says only when it comes back."""
    status = [
        part
        for part in (
            None if n["read"] or waiting else "unread",
            f"snoozed until {n['snoozed_until']}"
            if waiting and n["snoozed_until"]
            else None,
            "can't be dismissed or snoozed" if n["kind"] == "allergens" else None,
        )
        if part is not None
    ]
    subject = n["subject"]
    return (
        f"{n['message']}{f' ({", ".join(status)})' if status else ''}"
        f"{id_tag(n['id'], 'notification_id')}"
        f"{subject_id_tag(subject['kind'], subject['id']) if subject else ''}"
    )


def to_wire(
    row: NotificationRow,
    names: Mapping[str, str],
    agent_may_dismiss: bool,
    now: datetime,
) -> Json:
    """``notificationToWire``: one row as the tools and the routes send it."""
    now_iso = profile.js_iso(now)
    snoozed = (
        row.snoozed_until
        if row.snoozed_until is not None and row.snoozed_until > now_iso
        else None
    )
    return {
        "id": row.id,
        "kind": row.kind,
        "bucket": row.bucket,
        "message": notification_sentence(row, actor_name_of(row, names)),
        "created_at": row.created_at,
        "read": not is_new(row, now_iso),
        "snoozed_until": snoozed,
        "can_dismiss_for_everyone": row.bucket == "household"
        and NOTIFICATION_KINDS[row.kind].can_disable
        and agent_may_dismiss,
        "subject": {"kind": row.subject_kind, "id": row.subject_id}
        if row.subject_kind and row.subject_id
        else None,
        "open": open_path(row),
    }


# ---------------------------------------------------------------------------
# What a person does to a row


type ActionCode = Literal["forbidden", "not_found", "locked", "invalid"]
_ACTION_CODES: Mapping[str, Code] = {
    "forbidden": Code.forbidden,
    "not_found": Code.not_found,
    "locked": Code.invalid_input,
    "invalid": Code.bad_request,
}


class NotificationActionError(ApiError):
    """Why a notification action was refused (``NotificationActionError``)."""

    def __init__(self, code: ActionCode, reason: str) -> None:
        super().__init__(_ACTION_CODES[code], reason)
        self.action_code = code
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Person:
    user_id: str
    role: str


def _may_act(person: Person, recipient: str) -> None:
    verdict = can(
        person.user_id, person.role, "notification.act", Target(user_id=recipient)
    )
    if isinstance(verdict, Denied):
        raise NotificationActionError("forbidden", verdict.reason)


async def get_row(
    tx: Tx, household_id: str, notification_id: str
) -> NotificationRow | None:
    found = await repo.get(tx, household_id, notification_id)
    return None if found is None else row_from_db(found)


async def _own_open_row(
    tx: Tx, household_id: str, person: Person, notification_id: str, verb: str
) -> NotificationRow:
    row = await get_row(tx, household_id, notification_id)
    if row is None or row.resolved_at is not None:
        raise NotificationActionError("not_found", "No such notification.")
    if not NOTIFICATION_KINDS[row.kind].can_disable:
        raise NotificationActionError(
            "locked", f"Allergen notifications can't be {verb}; fix the cause instead."
        )
    _may_act(person, row.recipient_user_id)
    return row


def _parse_notice_key(notice_key: str) -> DismissalKey | None:
    parts = notice_key.split("|")
    if len(parts) < 4:
        return None
    return DismissalKey(parts[0], parts[1], parts[2], "|".join(parts[3:]))


@dataclass(slots=True)
class Recording:
    """What a guarded dismiss or snooze for everyone records for undo (the TS
    ``recordingStore`` and ``recordingDismissals``)."""

    rec: SnapshotRecorder
    wrote_dismissal: bool = False


async def _update(
    tx: Tx,
    household_id: str,
    ids: Sequence[str],
    patch: Mapping[str, str | None],
    recording: Recording | None,
) -> list[NotificationRow]:
    if recording is not None:
        await recording.rec.capture_by_ids("notifications", list(ids), "updated")
    return _rows(await repo.update(tx, household_id, ids, patch))


async def _update_open_by_key(
    tx: Tx,
    household_id: str,
    notice_key: str,
    patch: Mapping[str, str | None],
    recording: Recording | None,
    *,
    skip_dismissed: bool = False,
    keep_own_snooze_from: str | None = None,
) -> list[NotificationRow]:
    if recording is not None:
        open_rows = [
            r
            for r in _rows(await repo.list_for_household(tx, household_id))
            if r.notice_key == notice_key
            and r.resolved_at is None
            and (not skip_dismissed or r.dismissed_at is None)
            and not (
                keep_own_snooze_from is not None
                and r.snoozed_until is not None
                and r.snoozed_by == r.recipient_user_id
                and r.snoozed_until >= keep_own_snooze_from
            )
        ]
        await recording.rec.capture_by_ids(
            "notifications", [r.id for r in open_rows], "updated"
        )
    return _rows(
        await repo.update_open_by_key(
            tx,
            household_id,
            notice_key,
            patch,
            skip_dismissed=skip_dismissed,
            keep_own_snooze_from=keep_own_snooze_from,
        )
    )


async def dismiss(
    tx: Tx,
    household_id: str,
    person: Person,
    notification_id: str,
    scope: str,
    now: datetime,
    recording: Recording | None = None,
) -> list[NotificationRow]:
    """``dismiss``: ``me`` dismisses the person's own row (one already dismissed keeps
    its first time); ``everyone`` (owner or admin, household rows) stores a household
    dismissal for a dismissible condition, and stamps every open row with the key
    otherwise. Returns the rows it changed."""
    if scope not in ("me", "everyone"):
        raise NotificationActionError("invalid", "Dismiss for me or for everyone.")
    row = await _own_open_row(tx, household_id, person, notification_id, "dismissed")
    patch = {"dismissed_at": profile.js_iso(now), "dismissed_by": person.user_id}
    if scope == "me":
        if row.dismissed_at is not None:
            return []
        return await _update(tx, household_id, [row.id], patch, recording)
    _assert_everyone(person, row)
    if row.source == "condition":
        key = _parse_notice_key(row.notice_key)
        if key is not None and key.code in DISMISSIBLE_CODES:
            dismissal_id = fresh_id() if recording is not None else None
            inserted = await dismissals_store.insert(
                tx, household_id, key, person.user_id, dismissal_id=dismissal_id
            )
            if (
                recording is not None
                and dismissal_id is not None
                and inserted.id == dismissal_id
            ):
                recording.rec.inserted("notice_dismissals", [dismissal_id])
                recording.wrote_dismissal = True
            return []
    return await _update_open_by_key(
        tx, household_id, row.notice_key, patch, recording, skip_dismissed=True
    )


def _assert_everyone(person: Person, row: NotificationRow) -> None:
    if row.bucket == "personal":
        raise NotificationActionError(
            "forbidden", "A personal notification is only for its person."
        )
    verdict = can(person.user_id, person.role, "notification.dismiss_everyone")
    if isinstance(verdict, Denied):
        raise NotificationActionError("forbidden", verdict.reason)


def _assert_within_cap(at_ms: float, now: datetime) -> None:
    """A snooze ends at most one calendar year from now (``setUTCFullYear + 1``)."""
    now_ms = profile.to_ms(now)
    y, mo, d, h, mi, s, ms = js_date.fields(now_ms)
    limit = js_date.utc(y + 1, mo - 1, d, h, mi, s, ms)
    if at_ms > limit:
        raise NotificationActionError(
            "invalid", "A snooze can't be longer than a year."
        )


_SNOOZE_AT = (
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$"
)


def resolve_snooze_until(choice: str | None, now: datetime, timezone: str) -> float:
    """``resolveSnoozeUntil`` as ms: tomorrow 9:00 household time, a week from now, or
    an exact time within the next year."""
    import re

    if choice is None:
        raise NotificationActionError(
            "invalid", "Snooze until tomorrow, next week, or an exact time."
        )
    now_ms = profile.to_ms(now)
    if choice == "tomorrow":
        return profile.zoned_hour_utc(
            shift_local_date(profile.date_in_tz(now, timezone), 1), timezone, 9
        )
    if choice == "week":
        return now_ms + 7 * _DAY_MS
    text = js_trim(choice)
    parsed = (
        profile.parse_logged_at(text, timezone)
        if re.fullmatch(_SNOOZE_AT, text, re.ASCII)
        else None
    )
    if parsed is None or isinstance(parsed, str):
        raise NotificationActionError(
            "invalid", "That is not a time. Use a date and time, like 2026-12-01T08:30."
        )
    at = parsed.instant
    if at <= now_ms:
        raise NotificationActionError("invalid", "A snooze has to end in the future.")
    _assert_within_cap(at, now)
    return at


async def snooze(
    tx: Tx,
    household_id: str,
    person: Person,
    notification_id: str,
    until_ms: float,
    now: datetime,
    recording: Recording | None = None,
) -> list[NotificationRow]:
    """``snooze``: an owner or admin snoozing a household row snoozes every open row
    with its key, leaving one its own person snoozed to a later time; anyone else,
    and any personal row, snoozes only their own."""
    if math.isnan(until_ms):
        raise NotificationActionError("invalid", "That is not a time.")
    if until_ms <= profile.to_ms(now):
        raise NotificationActionError("invalid", "A snooze has to end in the future.")
    _assert_within_cap(until_ms, now)
    row = await _own_open_row(tx, household_id, person, notification_id, "snoozed")
    until = js_date.iso_string(until_ms)
    patch = {"snoozed_until": until, "snoozed_by": person.user_id}
    everyone = (
        row.bucket == "household"
        and can(person.user_id, person.role, "notification.snooze_everyone").ok
    )
    if not everyone:
        return await _update(tx, household_id, [row.id], patch, recording)
    others = await _update_open_by_key(
        tx, household_id, row.notice_key, patch, recording, keep_own_snooze_from=until
    )
    if any(r.id == row.id for r in others):
        return others
    own = await _update(tx, household_id, [row.id], patch, recording)
    return [*others, *own]


async def mark_read(
    actor: Actor,
    household_id: str,
    person: Person,
    ids: Sequence[str] | Literal["all"],
    now: datetime,
) -> list[NotificationRow]:
    """``markRead``: the named rows, or every new row the inbox shows."""
    now_iso = profile.js_iso(now)
    if ids == "all":
        inbox = await load_inbox(
            actor, household_id, person.user_id, now=now, timezone="UTC"
        )
        rows = [*inbox.today, *inbox.earlier]
    else:
        rows: list[NotificationRow] = []
        async with run(actor) as tx:
            for notification_id in ids:
                row = await get_row(tx, household_id, notification_id)
                if row is None:
                    raise NotificationActionError("not_found", "No such notification.")
                _may_act(person, row.recipient_user_id)
                rows.append(row)
    unread = [r.id for r in rows if r.resolved_at is None and is_new(r, now_iso)]
    if not unread:
        return []
    async with run(actor) as tx:
        return _rows(await repo.update(tx, household_id, unread, {"read_at": now_iso}))


# ---------------------------------------------------------------------------
# The sweep (``sweepNotifications``)


def sweepable(rows: Sequence[NotificationRow], now: datetime) -> list[NotificationRow]:
    """Event rows dismissed over 30 days ago and condition rows that cleared over 30
    days ago. A dismissed condition still open is never selected."""
    cutoff = profile.js_iso(now - timedelta(days=SWEEP_AFTER_DAYS))
    return [
        r
        for r in rows
        if (
            r.dismissed_at is not None and r.dismissed_at < cutoff
            if r.source == "event"
            else r.resolved_at is not None and r.resolved_at < cutoff
        )
    ]


async def sweep_notifications(actor: Actor, now: datetime | None = None) -> int:
    at = now or clock.now()
    cutoff = profile.js_iso(at - timedelta(days=SWEEP_AFTER_DAYS))
    async with run(actor) as tx:
        candidates = _rows(await repo.list_for_sweep(tx, cutoff))
        ids = [r.id for r in sweepable(candidates, at)]
        return 0 if not ids else await repo.delete_many(tx, ids)


def member_names(members: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    return {str(m["user_id"]): str(m["display_name"]) for m in members}


async def household_member_names(actor: Actor, household_id: str) -> dict[str, str]:
    return member_names(await household.list_members(actor, household_id))


__all__ = [
    "CODE_IN_INBOX",
    "Condition",
    "HouseholdClock",
    "Inbox",
    "NotificationActionError",
    "NotificationRow",
    "Person",
    "Recording",
]


# ---------------------------------------------------------------------------
# The household digest
#
# The household digest (``domain/household-digest.ts``, ``db/household-digest.ts``):
# what expires this week, what ran out, each member's nutrition against their own
# goals, and grocery suggestions, as one text and one structured answer.
#
# ``get_household_digest`` and the ``household://weekly-digest`` resource both answer
# with it. Every other domain is read through its service.

RAN_OUT_REASONS = frozenset({"cook", "eat", "discard", "adjust"})
WEEK_OF_FORMAT = "week_of must be YYYY-MM-DD."
WEEK_OF_DATE = "week_of must be a real calendar date."


def _is_digits_date(text: str) -> bool:
    """``/^\\d{4}-\\d{2}-\\d{2}$/``: ASCII digits only, as JS's ``\\d`` reads."""
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        return False
    return all("0" <= c <= "9" for c in text[:4] + text[5:7] + text[8:])


@dataclass(frozen=True, slots=True)
class Week:
    start: str
    end: str
    today: str


def parse_week_end(week_of: str | None, tz: str) -> Week:
    """``parseDigestWeekEnd``: the seven days ending ``week_of`` (today when blank, and
    today at the latest: a pre-logged day ahead is not read)."""
    today = profile.today_in_tz(tz)
    end = (js_trim(week_of) if week_of is not None else "") or today
    if not _is_digits_date(end):
        raise ApiError(Code.invalid_input, WEEK_OF_FORMAT)
    if not ins.is_calendar_date(end):
        raise ApiError(Code.invalid_input, WEEK_OF_DATE)
    if end > today:
        end = today
    return Week(shift_local_date(end, -6), end, today)


def _compare_text(a: str, b: str) -> int:
    return locale_compare(a, b)


def _goal(goals_on: ins.GoalsByDate, date: str, name: str) -> float | None:
    found = goals_on(date)
    return ins.goal_num(found.get(name)) if found is not None else None


def _floor_applies(target: float | None) -> bool:
    return target is not None and target > 0


def grade_calories_for_day(calories: float, goal: float | None) -> str:
    """``gradeCaloriesForDay``: within 10% of the day's own goal, under or over."""
    if goal is None or not _floor_applies(goal):
        return "no_goal"
    if calories >= goal * 0.9 and calories <= goal * 1.1:
        return "on_target"
    return "under" if calories < goal else "over"


def _digest_target(
    buckets: Sequence[ins.DailyBucket], goals_on: ins.GoalsByDate, name: str
) -> ins.DigestTarget:
    """``digestTarget``: the floor target over the week's days."""
    applicable = [
        t for t in (_goal(goals_on, b.date, name) for b in buckets) if _floor_applies(t)
    ]
    values = [t for t in applicable if t is not None]
    if not values:
        return ins.DigestTarget("none")
    if len(values) < len(buckets):
        return ins.DigestTarget("partial", covered=len(values), total=len(buckets))
    if all(t == values[0] for t in values):
        return ins.DigestTarget("full", values[0])
    return ins.DigestTarget("full", ins.js_round(ins.mean(values)), averaged=True)


# ---- expiring and ran out


def _expiring(items: Sequence[kitchen.Item], today: str) -> list[Json]:
    """``buildExpiring``: dated today to seven days on, soonest first."""
    due = [
        i
        for i in kitchen.list_expiring(list(items), today, 7)
        if i.expires_on is not None and i.expires_on >= today
    ]

    def order(a: kitchen.Item, b: kitchen.Item) -> int:
        return (
            _compare_text(a.expires_on or "", b.expires_on or "")
            or _compare_text(a.display_name, b.display_name)
            or _compare_text(a.id, b.id)
        )

    return [
        {
            "fridge_item_id": i.id,
            "display_name": i.display_name,
            "expires_on": i.expires_on,
            "quantity_amount": i.amount,
            "quantity_unit": i.unit,
            "days_left": kitchen.days_until_expiry(today, i.expires_on or today),
        }
        for i in sorted(due, key=cmp_to_key(order))
    ]


def _is_after(a: kitchen.Movement, b: kitchen.Movement) -> bool:
    ta, tb = ins.instant_ms(a.created_at), ins.instant_ms(b.created_at)
    if ta != tb:
        return ta > tb
    return _compare_text(a.id, b.id) > 0


def _key(food_id: str, unit: str) -> str:
    return f"{food_id}\0{unit}"


def _balance_after(
    food_id: str,
    unit: str,
    at: kitchen.Movement,
    current: Mapping[str, float],
    movements: Sequence[kitchen.Movement],
) -> float:
    """The stock of ``unit`` right after ``at``: today's less every later change,
    with the float residue rounded away (stock is stored rounded, deltas are not)."""
    later = 0.0
    for m in movements:
        if m.food_id == food_id and m.unit == unit and _is_after(m, at):
            later += m.delta
    return math_round((current.get(_key(food_id, unit), 0.0) - later) * 1e6) / 1e6


def ran_out_in_window(
    movements: Sequence[kitchen.Movement],
    items: Sequence[kitchen.Item],
    display_names: Mapping[str, str],
    week: Week,
    tz: str,
) -> list[Json]:
    """``ranOutInWindow``: each food whose stock a use took to zero in every unit
    this week, at its last such use."""
    current: dict[str, float] = {}
    for item in items:
        if item.food_id is None:
            continue
        key = _key(item.food_id, item.unit)
        current[key] = current.get(key, 0.0) + item.amount
    last: dict[str, kitchen.Movement] = {}
    for m in movements:
        if m.reason not in RAN_OUT_REASONS or not m.delta < 0:
            continue
        if not week.start <= ins.date_in_tz(m.created_at, tz) <= week.end:
            continue
        if _balance_after(m.food_id, m.unit, m, current, movements) != 0:
            continue
        units = {i.unit for i in items if i.food_id == m.food_id}
        units |= {o.unit for o in movements if o.food_id == m.food_id}
        if any(
            _balance_after(m.food_id, unit, m, current, movements) > 0 for unit in units
        ):
            continue
        prev = last.get(m.food_id)
        if prev is None or _is_after(m, prev):
            last[m.food_id] = m
    out = [
        {
            "movement_id": m.id,
            "food_id": m.food_id,
            "display_name": display_names.get(m.food_id, m.food_id),
            "at": m.created_at,
            "reason": m.reason,
        }
        for m in last.values()
    ]

    def order(a: Json, b: Json) -> int:
        diff = ins.instant_ms(a["at"]) - ins.instant_ms(b["at"])
        if diff and not math.isnan(diff):
            return -1 if diff < 0 else 1
        return _compare_text(a["display_name"], b["display_name"]) or _compare_text(
            a["movement_id"], b["movement_id"]
        )

    return sorted(out, key=cmp_to_key(order))


# ---- members


@dataclass(frozen=True, slots=True)
class MemberInput:
    member_id: str
    display_name: str
    buckets: list[ins.DailyBucket]
    goals_on: ins.GoalsByDate


def _day(b: ins.DailyBucket, goals_on: ins.GoalsByDate) -> Json:
    calorie_goal = _goal(goals_on, b.date, "daily_calories")
    return {
        "date": b.date,
        "calories": b.calories,
        "protein_g": b.protein_g,
        "calorie_goal": calorie_goal,
        "protein_goal": _goal(goals_on, b.date, "daily_protein_g"),
        # A day with nothing logged is unknown, not "under".
        "calorie_grade": "no_data"
        if not b.meals
        else grade_calories_for_day(b.calories, calorie_goal),
    }


def _member_nutrition(member: MemberInput) -> Json:
    buckets, goals_on = member.buckets, member.goals_on
    found = ins.best_and_roughest(buckets, goals_on)

    def picked(b: ins.DailyBucket) -> Json:
        return {
            "date": b.date,
            "calories": b.calories,
            "calorie_goal": _goal(goals_on, b.date, "daily_calories"),
        }

    return {
        "member_id": member.member_id,
        "display_name": member.display_name,
        "days_logged": sum(1 for b in buckets if ins.non_empty(b)),
        "window_days": len(buckets),
        "avg_calories": ins.js_round(ins.mean([b.calories for b in buckets])),
        "calorie_target": _digest_target(buckets, goals_on, "daily_calories").wire(),
        "avg_protein_g": ins.js_round(ins.mean([b.protein_g for b in buckets])),
        "protein_target": _digest_target(buckets, goals_on, "daily_protein_g").wire(),
        "best_day": picked(found[0]) if found else None,
        "roughest_day": picked(found[1]) if found else None,
        "summary": ins.compute_weekly_digest(buckets, goals_on),
        "days": [_day(b, goals_on) for b in buckets],
    }


# ---- suggestions


@dataclass(frozen=True, slots=True)
class Suggestion:
    food_id: str
    display_name: str
    store_id: str
    amount: float
    unit: str
    source: str

    def wire(self) -> Json:
        return {
            "food_id": self.food_id,
            "display_name": self.display_name,
            "store_id": self.store_id,
            "quantity_amount": self.amount,
            "quantity_unit": self.unit,
            "source": self.source,
        }


def _order_by_name(a: Suggestion, b: Suggestion) -> int:
    return _compare_text(a.display_name, b.display_name) or _compare_text(
        a.food_id, b.food_id
    )


def list_food_ids(
    lines: Sequence[kitchen.Line], by_id: Mapping[str, foods.EffectiveFood]
) -> set[str]:
    """``groceryListFoodIdsForSuggestions``: each line's food, its plain food and
    its usual product."""
    ids: set[str] = set()
    for line in lines:
        if not line.food_id:
            continue
        ids.add(line.food_id)
        found = by_id.get(line.food_id)
        if found is not None and found.food.usual_product_id:
            ids.add(found.food.usual_product_id)
        if found is not None and found.food.generic_food_id:
            ids.add(found.food.generic_food_id)
    return ids


def usuals_at_zero(
    items: Sequence[kitchen.Item],
    listed: Sequence[foods.Food],
    by_id: Mapping[str, foods.EffectiveFood],
    stores: Sequence[kitchen.Store],
    lines: Sequence[kitchen.Line],
    prefs: kitchen.Prefs,
) -> list[Suggestion]:
    """``usualsAtZeroForDigest``: each usual with no stock in its family, placed
    where a restock line would go."""
    rows, _ = foods.usual_product_rows(listed)
    family_by_id = {f.id: foods.family_of(f) for f in listed}
    out: list[Suggestion] = []
    for row in rows:
        # A usual with products needs a usual product to name; one typed in has
        # no products and stands for itself.
        if row.usual is None and row.products:
            continue
        found = by_id.get(row.food.id)
        effective = found.food if found is not None else row.food
        family = foods.family_of(effective)
        stocked = False
        for item in items:
            if item.food_id is None:
                continue
            of = by_id.get(item.food_id)
            if (foods.family_of(of.food) if of else item.food_id) != family:
                continue
            if item.amount > 0:
                stocked = True
                break
        if stocked or not stores:
            continue
        usual = effective.usual_amount
        store_id, _ = kitchen.pick_store(
            usual_store_id=effective.usual_store_id,
            stores=stores,
            lines=lines,
            food_id=row.food.id,
            family_by_id=family_by_id,
            prefs=prefs,
        )
        out.append(
            Suggestion(
                row.food.id,
                row.food.name,
                store_id,
                usual.amount if usual is not None else 1,
                usual.unit if usual is not None else effective.default_unit or "each",
                "usual",
            )
        )
    return sorted(out, key=cmp_to_key(_order_by_name))


def merge_suggestions(
    restock_lines: Sequence[kitchen.Line],
    at_zero: Sequence[Suggestion],
    on_list: set[str],
) -> list[Json]:
    """``mergeSuggestions``: the restock lines, then the usuals at zero, each food
    once and none already on the list."""
    by_food: dict[str, Suggestion] = {}
    for line in restock_lines:
        if not line.food_id or line.food_id in on_list:
            continue
        by_food[line.food_id] = Suggestion(
            line.food_id,
            line.display_name,
            line.store_id,
            line.amount,
            line.unit,
            "restock",
        )
    for row in at_zero:
        if row.food_id in on_list or row.food_id in by_food:
            continue
        by_food[row.food_id] = row
    return [s.wire() for s in sorted(by_food.values(), key=cmp_to_key(_order_by_name))]


# ---- the text


def _js(value: float) -> str:
    return ins.n(value)


def render_text(digest: Json) -> str:
    """``renderDigestText``."""
    tz = digest["timezone"]
    window = digest["window"]
    lines = [f"Household digest — {window['from']} to {window['to']} ({tz})", ""]
    if not digest["expiring"]:
        lines.append("Nothing expires in the next 7 days.")
    else:
        lines.append("Expiring soon:")
        for item in digest["expiring"]:
            days = item["days_left"]
            left = (
                "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"
            )
            lines.append(
                f"  {item['display_name']} ({_js(item['quantity_amount'])} "
                f"{item['quantity_unit']}) — {item['expires_on']} ({left})"
            )
    lines.append("")
    if not digest["ran_out"]:
        lines.append("Nothing ran out this week.")
    else:
        lines.append("Ran out:")
        for row in digest["ran_out"]:
            day = ins.date_in_tz(row["at"], tz)
            lines.append(f"  {row['display_name']} — {day} ({row['reason']})")
    lines.append("")
    if not digest["members"]:
        lines.append("No household nutrition to report.")
    else:
        lines.append("Nutrition by member:")
        for member in digest["members"]:
            if member["days_logged"] == 0:
                lines.append(f"  {member['display_name']}: no days logged this week.")
                continue
            lines.append(f"  {member['display_name']}:")
            lines.extend(f"    {row}" for row in member["summary"].split("\n") if row)
    lines.append("")
    if not digest["suggestions"]:
        lines.append("No grocery suggestions.")
    else:
        lines.append("Suggested grocery lines:")
        lines.extend(
            f"  {s['display_name']} — {_js(s['quantity_amount'])} "
            f"{s['quantity_unit']} ({s['source']})"
            for s in digest["suggestions"]
        )
    return "\n".join(lines)


def _id_tag(value: str, param: str = "id") -> str:
    return f" [{param}: {value}]"


def id_lines(digest: Json) -> list[str]:
    """``digestIdLines``: the ids behind the text's lines, so an agent can act."""
    lines: list[str] = []
    if digest["expiring"]:
        named = ", ".join(
            f"{i['display_name']}{_id_tag(i['fridge_item_id'])}"
            for i in digest["expiring"]
        )
        lines.append(f"Expiring: {named}")
    if digest["ran_out"]:
        named = ", ".join(
            f"{r['display_name']}{_id_tag(r['food_id'], 'food_id') if r['food_id'] else ''}"
            for r in digest["ran_out"]
        )
        lines.append(f"Ran out: {named}")
    if digest["suggestions"]:
        named = ", ".join(
            f"{r['display_name']}"
            f"{_id_tag(r['food_id'], 'food_id') if r['food_id'] else ''}"
            f"{_id_tag(r['store_id'], 'store_id') if r['store_id'] else ''}"
            for r in digest["suggestions"]
        )
        lines.append(f"Suggested: {named}")
    if digest["members"]:
        named = ", ".join(
            f"{r['display_name']}{_id_tag(r['member_id'], 'user_id')}"
            for r in digest["members"]
        )
        lines.append(f"Members: {named}")
    return lines


# ---- loading it


async def _member_input(
    actor: Actor,
    member: Mapping[str, Any],
    week: Week,
    tz: str,
    viewer_alcohol: str | None,
) -> MemberInput:
    user_id = str(member["user_id"])
    found = await profile.get_profile(actor, user_id)
    member_tz = profile.timezone_of(found) or tz
    meals = await nutrition.meals_between(
        actor, user_id, week.start, week.end, member_tz, items=False
    )
    entries = await water.entries_between(
        actor, user_id, week.start, week.end, member_tz
    )
    _, goals_on = await goals.goals_for_range(actor, user_id, week.start, week.end)
    buckets = ins.build_daily_buckets(meals, entries, week.start, week.end, member_tz)
    shown = viewer_alcohol if profile.alcohol_enabled_of(found) else None
    return MemberInput(
        user_id,
        str(member["display_name"]),
        ins.gate_alcohol(buckets, shown),
        goals_on,
    )


async def household_digest(
    actor: Actor, household_id: str, week_of: str | None, viewer_alcohol: str | None
) -> Json:
    """``buildHouseholdDigestForViewer``: every member is a peer the caller may
    read, so the digest covers the whole household."""
    config = await household.config_wire(actor, household_id)
    tz = str(config["effective_timezone"])
    week = parse_week_end(week_of, tz)
    since = profile.js_iso(profile.zoned_day_start_utc(week.start, tz))
    async with run(actor) as tx:
        items = await kitchen.list_items(tx, household_id)
        movements = await kitchen.movements_since(tx, household_id, since)
        lines = await kitchen.list_lines(tx, household_id)
        dismissed = dismissed_key_set(await list_for_household(tx, household_id))
        stores = await kitchen.list_stores(tx, household_id)
        sections = await kitchen.all_sections(tx, stores)
        prefs = await kitchen.preferences(tx, household_id)
        listed = await foods.list_foods(foods.store_of(tx), household_id)
    by_id = foods.effective_foods_from_listed(listed)
    display_names = {f.id: f.name for f in listed}
    for item in items:
        if item.food_id and item.display_name:
            display_names[item.food_id] = item.display_name
    plan = kitchen.restock_plan(
        kitchen.RestockPlanInput(
            items=items,
            foods_by_id=by_id,
            lines=lines,
            dismissed=dismissed,
            today=week.today,
            stores=stores,
            sections=sections,
            household_id=household_id,
            prefs=prefs,
        )
    )
    members = [
        await _member_input(actor, m, week, tz, viewer_alcohol)
        for m in await household.list_members(actor, household_id)
    ]

    def by_member(a: Json, b: Json) -> int:
        return _compare_text(a["display_name"], b["display_name"]) or _compare_text(
            a["member_id"], b["member_id"]
        )

    digest: Json = {
        "timezone": tz,
        "today": week.today,
        "window": {"from": week.start, "to": week.end},
        "expiring": _expiring(items, week.today),
        "ran_out": ran_out_in_window(movements, items, display_names, week, tz),
        "members": sorted(
            (_member_nutrition(m) for m in members), key=cmp_to_key(by_member)
        ),
        "suggestions": merge_suggestions(
            plan.lines,
            usuals_at_zero(items, listed, by_id, stores, lines, prefs),
            list_food_ids(lines, by_id),
        ),
    }
    digest["text"] = render_text(digest)
    return digest


def digest_text(digest: Json) -> str:
    """The tool's text: the digest, then the ids behind its lines."""
    return "\n".join([digest["text"], *id_lines(digest)])


# ---------------------------------------------------------------------------
# The notices a page shows (``loadHouseholdNotices`` with ``actionable``, then
# ``shownOnPage``): every notice ``noticesFor`` builds for the household, less the
# Allergens conditions (shown where they are made) and what the household dismissed.


@dataclass(frozen=True, slots=True)
class PageNotices:
    """The page's notices as TS's ``Notice`` objects, and how many possible-duplicate
    pairs the catalog has that nobody dismissed (Saved foods' count)."""

    notices: list[Json]
    possible_duplicate_pairs: int


def _notice_wire(
    code: str,
    subject_kind: str,
    subject_id: str,
    params: Mapping[str, Any],
    related: Iterable[Mapping[str, Any]],
    recipe_id: str | None = None,
) -> Json:
    """One notice in ``Notice``'s shape (``domain/notices.ts``)."""
    subject: Json = {"kind": subject_kind, "id": subject_id}
    if subject_kind == "recipe_ingredient":
        subject["recipeId"] = recipe_id
    return {
        "code": code,
        "severity": NOTICE_SEVERITY[code],
        "subject": subject,
        "related": [
            {"kind": r["kind"], "id": r["id"], "name": r["name"]} for r in related
        ],
        "params": dict(params),
    }


def _related_of(n: Any) -> list[Json]:
    return [{"kind": r.kind, "id": r.id, "name": r.name} for r in n.related]


async def page_notices(
    actor: Actor, household_id: str, at: HouseholdClock
) -> PageNotices:
    """``noticesFor`` (actionable, dismissed ones included) as a page reads it, in its
    order: each recipe's ingredient notices, the fridge, the possible duplicates,
    the restocked lines, then running low, missing for the recipe meals and weigh-in due;
    sorted block, warn, info; then the dismissed ones taken out."""
    today, tz = at.today, at.timezone
    db = recipes.Db(actor)
    async with run(actor) as tx:
        dismissals = await list_for_household(tx, household_id)
        items = await kitchen.list_items(tx, household_id)
        lines = await kitchen.list_lines(tx, household_id)
        grocery = await kitchen.grocery_context(tx, household_id)
        store = foods.store_of(tx)
        listed = await foods.list_foods(store, household_id)
        pairs = await foods.open_possible_duplicates(store, household_id)
        latest = await repo.latest_weigh_ins(tx, household_id)
    recipe_rows = await db.list_recipes(household_id)
    all_ingredients = await db.list_household_ingredients(household_id)
    async with run(actor) as tx:
        catalog = await foods.effective_foods_by_ids(
            foods.store_of(tx),
            household_id,
            dict.fromkeys(i.food_id for i in all_ingredients if i.food_id),
        )
    dismissed = dismissed_key_set(dismissals)

    raw: list[tuple[Json, Condition]] = []

    def add(
        code: str,
        subject_kind: str,
        subject_id: str,
        params: Mapping[str, Any],
        related: list[Json],
        recipe_id: str | None = None,
    ) -> None:
        wire = _notice_wire(code, subject_kind, subject_id, params, related, recipe_id)
        raw.append(
            (wire, Condition(code, subject_kind, subject_id, dict(params), related))
        )

    by_recipe: dict[str, list[Any]] = {}
    for ing in all_ingredients:
        by_recipe.setdefault(ing.recipe_id, []).append(ing)
    for recipe in recipe_rows:
        for n in recipes.recipe_notices(
            recipe.id, by_recipe.get(recipe.id, []), catalog
        ):
            add(
                n.code,
                n.subject_kind,
                n.subject_id,
                {**n.params, "recipeName": recipe.name},
                _related_of(n),
                n.recipe_id,
            )
    for n in kitchen.fridge_notices(items, today, grocery):
        add(n.code, n.subject_kind, n.subject_id, n.params, _related_of(n))
    for p in pairs:
        add(
            "food.possible_duplicate",
            "food",
            p.subject.id,
            {
                "rule": p.rule,
                "name": foods.food_display_name(p.subject),
                "foodId": p.subject.id,
            },
            [
                {
                    "kind": "food",
                    "id": p.related.id,
                    "name": foods.food_display_name(p.related),
                }
            ],
        )
    for n in kitchen.restock_notices(lines, items, today):
        add(n.code, n.subject_kind, n.subject_id, n.params, _related_of(n))
    for c in _running_low(listed, items, lines, today):
        add(c.code, c.subject_kind, c.subject_id, c.params, list(c.related))
    for n in await recipes.open_plan_notices(
        actor, household_id, today, tz, include_dismissed=True
    ):
        add(n.code, n.subject_kind, n.subject_id, n.params, _related_of(n))
    for c in _weigh_ins_due(latest, today, tz):
        add(c.code, c.subject_kind, c.subject_id, c.params, list(c.related))

    ordered = sorted(raw, key=lambda pair: _SEVERITY_ORDER[pair[1].severity])
    # No Allergens condition is built here: the page would take it out again.
    shown = [
        wire
        for wire, cond in ordered
        if key_string(dismissal_key(cond)) not in dismissed
    ]
    # The pairs nobody dismissed: what ``possible_duplicates`` finds given the
    # dismissals, which skips a dismissed pair and keeps every other as it is.
    open_pairs = [
        p
        for p in pairs
        if key_string(
            lookup_dismissal_key(
                "food.possible_duplicate", "food", p.subject.id, p.related.id, pair=True
            )
        )
        not in dismissed
    ]
    return PageNotices(notices=shown, possible_duplicate_pairs=len(open_pairs))
