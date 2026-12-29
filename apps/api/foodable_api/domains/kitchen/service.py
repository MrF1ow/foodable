"""The kitchen: the fridge and its stock ledger, the grocery list, stores and sections.

Ports of ``domain/fridge.ts``, the non-cook half of ``domain/stock.ts``,
``domain/grocery.ts``, ``domain/grocery-lines.ts``, ``domain/grocery-stores.ts``,
``domain/grocery-sections.ts``, the store half of ``domain/settings.ts``, the parts of
``copy/notices.ts`` the kitchen's notices use, and the handlers of
``mcp/tools/fridge.ts``, ``fridge-admin.ts``, ``grocery.ts``, ``grocery-admin.ts`` and
``stores.ts``. ``tools.py`` and ``routes.py`` only adapt these.

The ledger. Every change to ``fridge_items`` goes through ``apply_movement`` (or a
write that records its own movement), so ``ledger_matches_stock`` holds: the items of a
food add up to its movements. A decrement takes the oldest expiry first and never goes
below zero. Each write runs in one transaction; before it reads an item's amount it
takes that item's row lock, every write in the one global order (by id, see
``repository.lock_items``), so two api writes sharing items never deadlock; it waits for
another api write, or a TypeScript write that already holds the row, and loses neither
change. It then plans in the TypeScript write's own order (oldest expiry first). A TypeScript write that read its amounts before an api write
committed could overwrite it, since TypeScript read without a lock: a limit only
while a TypeScript server wrote beside the api (see ``repository.lock_items``).

Commit boundaries. Each step commits where the TypeScript step commits (a food an add
created stays when the add then fails); the destructive tools run behind the
agent-action guard, in its transaction, so the household can undo them. A grocery line
is written under the family's advisory lock (``insert_line_unless_listed``), so two
adds make one line.
"""

import hashlib
import logging
import math
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import cmp_to_key, partial
from types import EllipsisType
from typing import Any, Literal, cast

from foodable_api.core import clock, recipe_follow, request_reads
from foodable_api.core.actor import Actor
from foodable_api.core.collation import locale_compare, sort_key
from foodable_api.core.db import Tx, lock_until_stable, run, widen_set
from foodable_api.core.dismissals import (
    DismissalKey,
    capture_dismissals,
    dismissed_key_set,
    dismissed_on,
    key_string,
    list_for_household,
)
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.food_source import lookup_barcode, normalize_barcode
from foodable_api.core.guard import (
    DestructiveWrite,
    Refused,
    SnapshotRecorder,
    ToolCaller,
    run_destructive,
    uncaptured_note,
    with_undo,
)
from foodable_api.core.ids import is_pg_uuid, new_id
from foodable_api.core.insights import is_calendar_date
from foodable_api.core.js_number import js_json, math_round, number_to_string
from foodable_api.core.js_text import js_trim
from foodable_api.core.notify import Notify
from foodable_api.core.quantity import (
    Factors,
    canonical_unit_text,
    convert_quantity,
    is_quantity_unit,
    placeholder_amount_unit,
    shared_amount,
    shared_factors,
    stored_food_unit,
)
from foodable_api.domains.foods import service as foods
from foodable_api.domains.foods.repository import FoodLock, FoodsStore
from foodable_api.domains.foods.service import EffectiveFood, Food, id_tag
from foodable_api.domains.household import service as household
from foodable_api.domains.kitchen import repository as repo
from foodable_api.domains.profile import service as profile
from foodable_api.domains.profile.service import js_iso
from foodable_api.domains.rules import repository as rules_repo
from foodable_api.domains.rules.service import ALLERGEN_OTHER, NAMED_ALLERGENS

# ======== notices ========
type Severity = Literal["block", "warn", "info"]
type Params = dict[str, Any]

ON_GROCERY_LIST_TEXT = "on the grocery list"
_SEVERITY_ORDER: dict[str, int] = {"block": 0, "warn": 1, "info": 2}
_WEEKDAYS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
_MONTHS = (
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
NOTICE_SEVERITY: dict[str, Severity] = {
    "fridge.expired": "warn",
    "fridge.expiring": "info",
    "grocery.allergen": "block",
    "grocery.restocked": "info",
}
# Dismissible by a person, and with no notification kind of their own.
_DISMISSIBLE = {"fridge.expiring", "grocery.restocked"}
_HAS_NOTIFICATION_KIND = {"fridge.expiring", "fridge.expired"}


@dataclass(frozen=True, slots=True)
class Related:
    kind: str
    id: str
    name: str


@dataclass(frozen=True, slots=True)
class Notice:
    code: str
    subject_kind: str
    subject_id: str
    params: Params
    related: Sequence[Related] = field(default_factory=lambda: ())

    @property
    def severity(self) -> Severity:
        return NOTICE_SEVERITY[self.code]


def sort_notices(notices: Sequence[Notice]) -> list[Notice]:
    """``sortNotices``: block, then warn, then info; ties keep their order."""
    return sorted(notices, key=lambda n: _SEVERITY_ORDER[n.severity])


def _day(iso: str) -> date:
    return date.fromisoformat(iso[:10])


def weekday_long(iso: str) -> str:
    """``toLocaleDateString("en-US", {weekday: "long", timeZone: "UTC"})``."""
    return _WEEKDAYS[_day(iso).weekday()]


def month_day(iso: str) -> str:
    """``toLocaleDateString("en-US", {month: "short", day: "numeric"})``."""
    day = _day(iso)
    return f"{_MONTHS[day.month - 1]} {day.day}"


def _js(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return number_to_string(float(value))
    return str(value)


def fridge_expiry_line(name: str, amount: float, unit: str, expires_on: str) -> str:
    return f"{name} {_js(amount)} {unit} expires {expires_on}"


def format_allergen_list(allergens: Sequence[str]) -> str:
    if not allergens:
        return "allergen"
    if len(allergens) == 1:
        return allergens[0]
    if len(allergens) == 2:
        return f"{allergens[0]} and {allergens[1]}"
    return f"{', '.join(allergens[:-1])} and {allergens[-1]}"


def _restock_when(expires_on: str, days_left: float) -> str:
    if days_left < 0:
        return "expired"
    if days_left == 0:
        return "today"
    if days_left == 1:
        return "tomorrow"
    return weekday_long(expires_on)


def notice_sentence(n: Notice) -> str:
    p = n.params
    if n.code == "fridge.expired":
        if p.get("onGroceryList") == "yes":
            return f"{_js(p['name'])} expired · {ON_GROCERY_LIST_TEXT}"
        return fridge_expiry_line(
            _js(p["name"]), p["amount"], _js(p["unit"]), _js(p["expiresOn"])
        )
    if n.code == "fridge.expiring":
        if p.get("onGroceryList") == "yes":
            days_left = p.get("daysLeft")
            when = (
                "today"
                if days_left == 0
                else "tomorrow"
                if days_left == 1
                else weekday_long(str(p["expiresOn"]))
            )
            return f"{_js(p['name'])} expires {when} · {ON_GROCERY_LIST_TEXT}"
        return fridge_expiry_line(
            _js(p["name"]), p["amount"], _js(p["unit"]), _js(p["expiresOn"])
        )
    if n.code == "grocery.allergen":
        label = format_allergen_list(list(p.get("allergens") or []))
        return f"Contains {label} — {', '.join(r.name for r in n.related)}."
    # grocery.restocked
    item_name = p.get("itemName") if isinstance(p.get("itemName"), str) else None
    expires_on = p.get("expiresOn") if isinstance(p.get("expiresOn"), str) else ""
    days_left = p.get("daysLeft") if _is_number(p.get("daysLeft")) else None
    if item_name is None or expires_on == "" or days_left is None:
        return "Added by restock"
    when = _restock_when(str(expires_on), days_left)
    if when == "expired":
        return f"Added because {item_name} expired"
    return f"Added because {item_name} expires {when}"


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _dot_from_days_left(days_left: float) -> str:
    if days_left <= 1:
        return "over"
    if days_left <= 3:
        return "warn"
    return "dim"


def _digest(n: Notice) -> dict[str, Any]:
    p = n.params
    if n.code in ("fridge.expired", "fridge.expiring"):
        group = {"group_key": "expiring", "group_label": "Expiring"}
        name = p["name"] if isinstance(p.get("name"), str) else "Item"
        expires_on = p["expiresOn"] if isinstance(p.get("expiresOn"), str) else ""
        if n.code == "fridge.expired":
            when = month_day(expires_on) if expires_on else None
            return {
                "title": name,
                "detail": f"{when} · expired" if when else "expired",
                "detail_tone": "over",
                **group,
                "dot_tone": "over",
            }
        days_left = p["daysLeft"] if _is_number(p.get("daysLeft")) else None
        if days_left is not None and expires_on:
            text, tone = _fridge_when(days_left, expires_on)
            return {
                "title": name,
                "detail": text,
                "detail_tone": tone if tone in ("over", "warn") else None,
                **group,
                "dot_tone": _dot_from_days_left(days_left),
            }
        if expires_on:
            level = p["level"] if isinstance(p.get("level"), str) else ""
            detail_tone = (
                ("over" if level == "high" else "warn" if level == "medium" else None)
                if level
                else None
            )
            dot = (
                (
                    "over"
                    if level in ("expired", "high")
                    else "warn"
                    if level == "medium"
                    else "dim"
                )
                if level
                else "warn"
                if n.severity == "warn"
                else "dim"
            )
            return {
                "title": name,
                "detail": month_day(expires_on),
                "detail_tone": detail_tone,
                **group,
                "dot_tone": dot,
            }
        return {
            "title": name,
            "detail": None,
            "detail_tone": None,
            **group,
            "dot_tone": "warn" if n.severity == "warn" else "dim",
        }
    if n.code == "grocery.allergen":
        allergens = list(p.get("allergens") or [])
        return {
            "title": allergens[0] if allergens else "Allergen",
            "detail": ", ".join(r.name for r in n.related) or None,
            "detail_tone": None,
            "group_key": "household",
            "group_label": "Household",
            "dot_tone": "over",
        }
    # grocery.restocked
    item_name = p.get("itemName") if isinstance(p.get("itemName"), str) else None
    line_name = p["name"] if isinstance(p.get("name"), str) else "Item"
    title = item_name if item_name is not None else line_name
    expires_on = p.get("expiresOn") if isinstance(p.get("expiresOn"), str) else ""
    days_left = p.get("daysLeft") if _is_number(p.get("daysLeft")) else None
    running_low = {"group_key": "running_low", "group_label": "Running low"}
    if item_name is None or expires_on == "" or days_left is None:
        return {
            "title": title,
            "detail": "Added by restock",
            "detail_tone": None,
            **running_low,
            "dot_tone": "dim",
        }
    when = _restock_when(str(expires_on), days_left)
    return {
        "title": title,
        "detail": when,
        "detail_tone": "over" if when in ("expired", "today", "tomorrow") else None,
        **running_low,
        "dot_tone": _dot_from_days_left(days_left),
    }


def _fridge_when(days_left: float, expires_on: str) -> tuple[str, str]:
    if days_left < 0:
        return "expired", "over"
    if days_left == 0:
        return "today", "over"
    if days_left == 1:
        return "tomorrow", "over"
    if days_left <= 3:
        return f"{_js(days_left)} days", "warn"
    return weekday_long(expires_on), "dim"


def _action(n: Notice) -> dict[str, str] | None:
    if n.code in ("fridge.expired", "fridge.expiring") and (
        n.params.get("onGroceryList") == "no"
    ):
        return {"label": "Add to grocery list"}
    return None


def notice_to_wire(n: Notice) -> dict[str, Any]:
    """``noticeToWire`` for the kitchen's codes."""
    can_dismiss = n.code in _DISMISSIBLE and n.code not in _HAS_NOTIFICATION_KIND
    digest = _digest(n)
    return {
        "code": n.code,
        "severity": n.severity,
        "subject": {"kind": n.subject_kind, "id": n.subject_id, "recipe_id": None},
        "related": [{"kind": r.kind, "id": r.id, "name": r.name} for r in n.related],
        "message": notice_sentence(n),
        "action": _action(n),
        "title": digest["title"],
        "detail": digest["detail"],
        "group_key": digest["group_key"],
        "group_label": digest["group_label"],
        "dot_tone": digest["dot_tone"],
        "detail_tone": digest["detail_tone"],
        "can_dismiss": can_dismiss,
        "dismiss_label": "Dismiss",
        "dismiss": {
            "code": n.code,
            "subject_kind": n.subject_kind,
            "subject_id": n.subject_id,
            "related_id": None,
        }
        if can_dismiss
        else None,
    }


def wire_list(notices: Sequence[Notice]) -> list[dict[str, Any]]:
    return [notice_to_wire(n) for n in sort_notices(notices)]


def params_of(values: Mapping[str, Any]) -> Params:
    return dict(values)


# ======== stock ========
type Reason = Literal["purchase", "cook", "eat", "discard", "adjust"]
type Kind = Literal["food", "supply"]


class KitchenInputError(ApiError):
    """A fridge or stock rule refused the input (``FridgeInputError``,
    ``StockInputError``); the message is the person's to read."""

    def __init__(self, message: str) -> None:
        super().__init__(Code.invalid_input, message)


class StockInputError(KitchenInputError):
    """What ``domain/stock.ts`` throws as ``StockInputError``: the ledger
    (``applyMovement``, the decrement plan, a foods error it wraps) and the writes
    on top of it (put-away, eat, discard, the adjusts) refusing what the person
    can fix. A caller that reports a refusal and goes on catches this one: the
    put-away tool lists the line in ``failed``, and the cook path catches it
    as ``recipes.ts`` does. ``KitchenInputError`` alone is ``FridgeInputError``
    (an unknown place), which stops the call."""


class NotedGroceryLineAmountRequiredError(StockInputError):
    def __init__(self, display_name: str) -> None:
        super().__init__(
            f"{display_name} is 'to taste' on the list; give the amount you bought."
        )


# ---- rows


@dataclass(frozen=True, slots=True)
class Location:
    id: str
    household_id: str
    name: str
    sort_order: int


@dataclass(frozen=True, slots=True)
class Item:
    id: str
    household_id: str
    location_id: str
    kind: Kind
    display_name: str
    amount: float
    unit: str
    food_id: str | None
    purchased_on: str | None = None
    opened_on: str | None = None
    expires_on: str | None = None


@dataclass(frozen=True, slots=True)
class Movement:
    id: str
    household_id: str
    food_id: str
    fridge_item_id: str | None
    delta: float
    unit: str
    reason: str
    grocery_line_id: str | None
    recipe_id: str | None
    meal_id: str | None
    actor_user_id: str | None
    created_at: str


def location_from_row(row: Mapping[str, Any]) -> Location:
    order = row.get("sort_order")
    return Location(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        name=str(row["name"]),
        sort_order=int(order) if order is not None else 0,
    )


def _date_or_none(value: Any) -> str | None:
    return None if value is None or value == "" else str(value)[:10]


def item_from_row(row: Mapping[str, Any]) -> Item:
    food_id = row.get("food_id")
    return Item(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        location_id=str(row["location_id"]),
        kind="supply" if row["kind"] == "supply" else "food",
        display_name=str(row["display_name"]),
        amount=float(row["amount"]),
        unit=str(row["unit"]),
        food_id=None if food_id is None or food_id == "" else str(food_id),
        purchased_on=_date_or_none(row.get("purchased_on")),
        opened_on=_date_or_none(row.get("opened_on")),
        expires_on=_date_or_none(row.get("expires_on")),
    )


def item_to_row(item: Item) -> dict[str, Any]:
    return {
        "id": item.id,
        "household_id": item.household_id,
        "location_id": item.location_id,
        "kind": item.kind,
        "display_name": item.display_name,
        "amount": item.amount,
        "unit": item.unit,
        "food_id": item.food_id,
        "purchased_on": item.purchased_on,
        "opened_on": item.opened_on,
        "expires_on": item.expires_on,
    }


def movement_from_row(row: Mapping[str, Any]) -> Movement:
    reason = row["reason"]

    def opt(key: str) -> str | None:
        value = row.get(key)
        return None if value is None else str(value)

    created = row["created_at"]
    return Movement(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        food_id=str(row["food_id"]),
        fridge_item_id=opt("fridge_item_id"),
        delta=float(row["delta"]),
        unit=str(row["unit"]),
        reason=reason
        if reason in ("purchase", "cook", "eat", "discard", "adjust")
        else "adjust",
        grocery_line_id=opt("grocery_line_id"),
        recipe_id=opt("recipe_id"),
        meal_id=opt("meal_id"),
        actor_user_id=opt("actor_user_id"),
        created_at=js_iso(created) if isinstance(created, datetime) else str(created),
    )


async def list_locations(tx: Tx, household_id: str) -> list[Location]:
    return [location_from_row(r) for r in await repo.list_locations(tx, household_id)]


async def lock_items(tx: Tx, household_id: str, ids: Sequence[str]) -> None:
    """Row locks on these fridge items in the kitchen's one global order (by id),
    for another domain's write that draws from several items in one transaction
    (recipes' cook): step 1 of ``repository.lock_items``'s order, taken before any
    amount is read. A TypeScript write that read its amounts first could
    deadlock against it while one ran beside the api (see ``repository.lock_items``)."""
    await repo.lock_items(tx, household_id, ids)


async def list_items(tx: Tx, household_id: str) -> list[Item]:
    return [item_from_row(r) for r in await repo.list_items(tx, household_id)]


async def list_items_once(actor: Actor, tx: Tx, household_id: str) -> list[Item]:
    """``list_items``, read once for a person inside ``request_reads``."""
    return await request_reads.once_list(
        actor,
        household_id,
        request_reads.FRIDGE_ITEMS,
        lambda: list_items(tx, household_id),
    )


async def update_item(tx: Tx, item: Item) -> Item | None:
    row = await repo.update_item(tx, item_to_row(item))
    return item_from_row(row) if row is not None else None


# ---- amounts


def round_amount(amount: float) -> float:
    """``Math.round(amount * 10) / 10``: the ledger's one decimal place."""
    return math_round(amount * 10) / 10


def factors_of(food: Food | None, *, per_serving: bool) -> Factors:
    """A food row's own weights. ``per_serving`` is whether the food's own numbers are
    the ones in use and one serving's (``foods.per_serving_in_use``, or the mark of its
    effective food), which the row's mark alone does not say: under a usual product
    with numbers the mark stands and the product's apply. While it holds, the weight
    per piece is not read: stock is counted by the each, or by a weight of its own, and
    nothing converts between the two."""
    if food is None:
        return Factors()
    return Factors(
        grams_per_each=food.grams_per_each,
        grams_per_ml=food.grams_per_ml,
        per_serving=per_serving,
    )


def convert_stock_amount(
    amount: float, from_unit: str, to_unit: str, factors: Factors | None
) -> float | None:
    return foods.convert_stock_amount(amount, from_unit, to_unit, factors or Factors())


def _units_compatible(from_unit: str, to_unit: str, factors: Factors) -> bool:
    return convert_stock_amount(1, from_unit, to_unit, factors) is not None


def merge_factors(row: Food | None, need: Food | None) -> Factors:
    """A row's own factors first, then the needed food's (``shared_factors``). The mark
    of both is the one in use (an effective food's, or ``foods.foods_by_ids_in_use``),
    so a quick log under a usual with numbers reads that usual's weights as any food
    does, and one whose own numbers are in use converts by no weight on either side."""
    return shared_factors(
        *(
            factors_of(food, per_serving=food.quick_logged)
            if food is not None
            else None
            for food in (row, need)
        )
    )


def _factors_equal(a: Factors, b: Factors) -> bool:
    return (
        a.grams_per_each == b.grams_per_each
        and a.grams_per_ml == b.grams_per_ml
        and a.per_serving == b.per_serving
    )


def _today_utc(now: datetime) -> str:
    return now.astimezone(UTC).date().isoformat()


# ---- the ledger


def ledger_total_in_unit(
    rows: Sequence[tuple[float, str]], food: Food, *, per_serving: bool
) -> float:
    """Rows summed per unit (letter case aside), each sum in the food's default
    unit; a unit that cannot convert is left out. ``per_serving`` is as for
    ``factors_of``."""
    groups: dict[str, list[Any]] = {}
    for amount, unit in rows:
        key = js_trim(unit).lower()
        if key in groups:
            groups[key][1] += amount
        else:
            groups[key] = [unit, amount]
    total = 0.0
    for unit, amount in groups.values():
        converted = convert_stock_amount(
            amount,
            unit,
            food.default_unit or "g",
            factors_of(food, per_serving=per_serving),
        )
        if converted is not None:
            total += converted
    return total


def ledger_matches_stock(
    items: Sequence[Item],
    movements: Sequence[Movement],
    food: Food,
    *,
    per_serving: bool,
) -> bool:
    """The food's items add up to its movements, to one decimal place."""
    stock = ledger_total_in_unit(
        [(i.amount, i.unit) for i in items if i.food_id == food.id],
        food,
        per_serving=per_serving,
    )
    ledger = ledger_total_in_unit(
        [(m.delta, m.unit) for m in movements if m.food_id == food.id],
        food,
        per_serving=per_serving,
    )
    return round_amount(stock) == round_amount(ledger)


# ---- decrements


def _expiry_sort_key(item: Item) -> float:
    if not item.expires_on:
        return math.inf
    try:
        return float(date.fromisoformat(item.expires_on).toordinal())
    except ValueError:
        return math.inf


def item_matches_food(
    item_food_id: str | None, need_food_id: str, family: Mapping[str, Food]
) -> bool:
    """``fridgeItemMatchesFood``: the same food family."""
    if not item_food_id:
        return False
    need = family.get(need_food_id)
    need_family = foods.family_of(need) if need else need_food_id
    row = family.get(item_food_id)
    if row is None:
        return item_food_id == need_food_id
    return foods.family_of(row) == need_family


@dataclass(frozen=True, slots=True)
class LedgerLine:
    food_id: str
    delta: float
    unit: str
    fridge_item_id: str | None


@dataclass(frozen=True, slots=True)
class Step:
    item: Item
    amount_before: float
    amount_after: float
    remove: bool
    counted: bool
    ledger: LedgerLine | None


@dataclass(frozen=True, slots=True)
class DecrementPlan:
    steps: list[Step]
    applied: float
    unit: str
    shortfall: float
    skipped_for_units: bool
    last_item_id: str | None
    single_movement: bool


def _ledger_line_for(
    item: Item, food: Food | None, before: float, after: float, *, per_serving: bool
) -> tuple[float, str]:
    if food is not None:
        ledger_unit = food.default_unit or "g"
        factors = factors_of(food, per_serving=per_serving)
        b = convert_stock_amount(before, item.unit, ledger_unit, factors)
        a = (
            0
            if after == 0
            else convert_stock_amount(after, item.unit, ledger_unit, factors)
        )
        if b is not None and a is not None:
            return round_amount(a - b), ledger_unit
    return round_amount(after - before), item.unit


def decrement_pool(
    items: Sequence[Item],
    family: Mapping[str, Food],
    food_id: str,
    fridge_item_id: str | None,
) -> list[Item]:
    """The items a decrement draws from, oldest expiry first (then by id), in
    ``planDecrement``'s order. Their row locks are taken by id (``lock_items``), and
    the plan is made after them, so the draw order is still this one.

    TypeScript's comparator is ``expirySortKey(a) - expirySortKey(b)``, then the id.
    For two undated items both keys are ``Infinity``, the difference is ``NaN``,
    which ``Array.prototype.sort`` reads as equal, and the id tie-break never runs:
    the stable sort keeps them in the order ``listItems`` gave (oldest added first).
    So undated items sort after every dated one, among themselves by list order;
    dated ties (the same date) still go by id."""
    if fridge_item_id:
        pool = [i for i in items if i.id == fridge_item_id]
        if not pool:
            raise StockInputError("Unknown fridge item.")
        if pool[0].food_id != food_id:
            raise StockInputError("That item is a different food.")
    else:
        pool = [i for i in items if item_matches_food(i.food_id, food_id, family)]

    def key(item: Item) -> tuple[float, str]:
        expiry = _expiry_sort_key(item)
        # sorted() is stable: an undated item ties with the others and keeps its place.
        return (expiry, item.id if math.isfinite(expiry) else "")

    return sorted(pool, key=key)


def plan_decrement(
    items: Sequence[Item],
    family: Mapping[str, Food],
    need_food: Food,
    effective_need: Food,
    food_id: str,
    delta: float,
    unit_text: str,
    fridge_item_id: str | None,
) -> DecrementPlan:
    """``planDecrement``: what taking ``|delta|`` of the food leaves in each item.
    ``family``'s marks are the ones in use (``foods.foods_by_ids_in_use``); the needed
    food's own is ``effective_need``'s."""
    need = round_amount(abs(delta))
    if not need > 0:
        raise StockInputError("Enter an amount greater than zero.")
    unit = canonical_unit_text(unit_text)
    raw_need = factors_of(need_food, per_serving=effective_need.quick_logged)
    single = True
    remaining = need
    last_item_id: str | None = None
    skipped = False
    steps: list[Step] = []
    for item in decrement_pool(items, family, food_id, fridge_item_id):
        if remaining <= 0:
            break
        row_food = family.get(item.food_id) if item.food_id else None
        if row_food is not None and item.food_id == food_id:
            row_food = replace(row_food, quick_logged=effective_need.quick_logged)
        factors = merge_factors(row_food, effective_need)
        if item.food_id != food_id or not _factors_equal(factors, raw_need):
            single = False
        have = convert_stock_amount(item.amount, item.unit, unit, factors)
        if have is None:
            skipped = True
        if have is None or have <= 0:
            continue
        take = min(have, remaining)
        leave = round_amount(have - take)
        after = 0.0
        remove = True
        if leave > 0:
            leave_in_item = convert_stock_amount(leave, unit, item.unit, factors)
            if leave_in_item is not None and leave_in_item > 0:
                after = leave_in_item
                remove = False
        last_item_id = None if remove else item.id
        counted = remove or after != item.amount
        ledger: LedgerLine | None = None
        if counted and item.food_id:
            line_delta, line_unit = _ledger_line_for(
                item, row_food, item.amount, after, per_serving=factors.per_serving
            )
            if line_delta != 0:
                ledger = LedgerLine(
                    food_id=item.food_id,
                    delta=line_delta,
                    unit=line_unit,
                    fridge_item_id=None if remove else item.id,
                )
        steps.append(Step(item, item.amount, after, remove, counted, ledger))
        if counted:
            remaining = round_amount(remaining - take)
    return DecrementPlan(
        steps=steps,
        applied=round_amount(need - max(remaining, 0)),
        unit=unit,
        shortfall=remaining if remaining > 0 else 0,
        skipped_for_units=skipped,
        last_item_id=last_item_id,
        single_movement=single,
    )


def planned_movements(
    plan: DecrementPlan, food_id: str, fridge_item_id: str | None
) -> list[LedgerLine]:
    """``plannedDecrementMovements``: one movement for a plain decrement of the food
    itself, else one per item it changed."""
    if plan.applied == 0:
        return [LedgerLine(food_id, 0, plan.unit, fridge_item_id)]
    if plan.single_movement:
        return [LedgerLine(food_id, -plan.applied, plan.unit, plan.last_item_id)]
    return [s.ledger for s in plan.steps if s.ledger is not None]


# ---- apply_movement


@dataclass(frozen=True, slots=True)
class Shortfall:
    food_id: str
    display_name: str
    amount: float
    unit: str


@dataclass(frozen=True, slots=True)
class Applied:
    movement: Movement
    movements: list[Movement]
    shortfall: Shortfall | None
    item: Item | None


@dataclass(frozen=True, slots=True)
class MovementInput:
    household_id: str
    food_id: str
    delta: float
    unit: str
    reason: Reason
    location_id: str | None = None
    fridge_item_id: str | None = None
    grocery_line_id: str | None = None
    recipe_id: str | None = None
    meal_id: str | None = None
    actor_user_id: str | None = None
    purchased_on: str | None = None
    opened_on: str | None = None
    expires_on: str | None = None
    new_movement_id: Callable[[], str] | None = None


async def _find_food(tx: Tx, household_id: str, food_id: str) -> Food:
    try:
        return await foods.find_food_by_id(FoodsStore(tx), household_id, food_id)
    except foods.FoodsInputError as err:
        raise StockInputError(str(err.detail)) from err


async def lock_food_refs_of(
    tx: Tx, household_id: str, food_ids: Iterable[str | None]
) -> dict[str, bool]:
    """Key-share locks on the foods a write files rows under, by id: step 0 of the
    lock order (``repo.lock_places``), before any item, place, store or line. A
    merge holding one is waited for; each found id comes back with whether it is
    live, read after the lock, so a food merged away meanwhile reads as archived."""
    return await FoodsStore(tx).lock_foods(
        household_id, dict.fromkeys((f for f in food_ids if f), "key share")
    )


type FoodsAndItems = tuple[frozenset[str], frozenset[str]]

# What a put-away locks: the foods its lines may file (``key share``), the locks of
# the refresh its fallbacks make (plain foods and their products, with their modes),
# and the items of the first. Every part is compared when the plan is read again.
type PutAwayPlan = tuple[
    frozenset[str], frozenset[tuple[str, FoodLock]], frozenset[str]
]


def _widen_put_away(held: PutAwayPlan, now: PutAwayPlan) -> PutAwayPlan:
    return (held[0] | now[0], held[1] | now[1], held[2] | now[2])


def _widen_foods_and_items(held: FoodsAndItems, now: FoodsAndItems) -> FoodsAndItems:
    return (held[0] | now[0], held[1] | now[1])


async def lock_foods_then_items(
    tx: Tx, household_id: str, plan: Callable[[], Awaitable[FoodsAndItems]]
) -> FoodsAndItems:
    """Step 0 then step 1 of the lock order for a write that takes stock out of
    fridge items it reads without a lock (an eat, a quantity edit, an item delete,
    a cook, a decrement): ``plan`` names the foods (the food the write files under
    and every food of an item it may draw from) and the items; the foods are
    key-share locked by id, then the items by id, and ``plan`` is read again
    (``lock_until_stable``). An item a merge moved meanwhile, or a line a merge
    repointed, brings its new food in, and every lock is taken again in order, so
    no food is ever locked after an item: a merge holding a food and waiting for an
    item this write holds would close a deadlock."""

    async def lock(held: FoodsAndItems) -> None:
        await lock_food_refs_of(tx, household_id, sorted(held[0]))
        await repo.lock_items(tx, household_id, sorted(held[1]))

    return await lock_until_stable(tx, plan, lock, _widen_foods_and_items)


async def _last_used_location(
    tx: Tx, items: Sequence[Item], household_id: str, food_id: str
) -> str | None:
    for_food = [i for i in items if i.food_id == food_id]
    if for_food:
        return for_food[-1].location_id
    locations = await list_locations(tx, household_id)
    return locations[0].id if locations else None


async def _increment_into(
    tx: Tx, food: Food, inp: MovementInput, now: datetime
) -> tuple[Item, float, str]:
    amount = round_amount(inp.delta)
    if not amount > 0:
        raise StockInputError("Enter an amount greater than zero.")
    if inp.fridge_item_id:
        await repo.lock_items(tx, inp.household_id, [inp.fridge_item_id])
    items = await list_items(tx, inp.household_id)
    location_id = inp.location_id or next(
        (i.location_id for i in items if i.id == inp.fridge_item_id), None
    )
    if location_id is None:
        location_id = await _last_used_location(
            tx, items, inp.household_id, inp.food_id
        )
    if not location_id:
        raise StockInputError("Add a fridge location first.")
    if not any(
        loc.id == location_id for loc in await list_locations(tx, inp.household_id)
    ):
        raise KitchenInputError("Unknown location.")
    factors = factors_of(
        food,
        per_serving=await foods.per_serving_in_use(
            FoodsStore(tx), inp.household_id, food
        ),
    )
    target: Item | None
    if inp.fridge_item_id:
        target = next(
            (
                i
                for i in items
                if i.id == inp.fridge_item_id and i.household_id == inp.household_id
            ),
            None,
        )
        if target is None:
            raise StockInputError("Unknown fridge item.")
        if target.food_id != inp.food_id:
            raise StockInputError("That item is a different food.")
        if not _units_compatible(inp.unit, target.unit, factors):
            raise StockInputError(
                "That amount cannot be merged into the existing item."
            )
    else:
        target = next(
            (
                i
                for i in items
                if i.food_id == inp.food_id
                and i.location_id == location_id
                and i.expires_on == inp.expires_on
                and _units_compatible(inp.unit, i.unit, factors)
            ),
            None,
        )
        if target is not None:
            await repo.lock_items(tx, inp.household_id, [target.id])
            fresh = next(
                (
                    i
                    for i in await list_items(tx, inp.household_id)
                    if i.id == target.id
                ),
                None,
            )
            if fresh is None:
                raise StockInputError("Unknown fridge item.")
            target = fresh
    if target is not None:
        add = convert_stock_amount(amount, inp.unit, target.unit, factors)
        if add is None:
            raise StockInputError(
                "That amount cannot be merged into the existing item."
            )
        updated = await update_item(
            tx,
            replace(
                target,
                amount=round_amount(target.amount + add),
                purchased_on=target.purchased_on or inp.purchased_on,
                opened_on=target.opened_on or inp.opened_on,
                expires_on=target.expires_on or inp.expires_on,
            ),
        )
        if updated is None:
            raise StockInputError("Unknown fridge item.")
        return updated, amount, inp.unit
    # The place's key-share lock, where the insert's foreign key would take it (the
    # lock order in ``repo.lock_places``): a place deleted since it was read above
    # is refused as one already gone, not with the foreign key's error.
    if location_id not in await repo.lock_places(
        tx, inp.household_id, {location_id: "key share"}
    ):
        raise KitchenInputError("Unknown location.")
    row = await repo.insert_item(
        tx,
        item_to_row(
            Item(
                id=new_id(),
                household_id=inp.household_id,
                location_id=location_id,
                kind=food.kind,
                display_name=food.name,
                amount=amount,
                unit=canonical_unit_text(inp.unit),
                food_id=food.id,
                purchased_on=inp.purchased_on
                or (_today_utc(now) if inp.reason == "purchase" else None),
                opened_on=inp.opened_on,
                expires_on=inp.expires_on,
            )
        ),
    )
    return item_from_row(row), amount, inp.unit


async def _family_map(
    tx: Tx, household_id: str, items: Sequence[Item], food_id: str
) -> dict[str, Food]:
    ids = list(dict.fromkeys([*(i.food_id for i in items if i.food_id), food_id]))
    return await foods.foods_by_ids_in_use(FoodsStore(tx), household_id, ids)


async def _apply_plan(
    tx: Tx, household_id: str, plan: DecrementPlan
) -> tuple[DecrementPlan, Item | None]:
    last: Item | None = None
    steps: list[Step] = []
    for step in plan.steps:
        if step.remove:
            await repo.delete_item(tx, household_id, step.item.id)
            last = None
            steps.append(step)
            continue
        updated = await update_item(tx, replace(step.item, amount=step.amount_after))
        last = updated
        steps.append(
            step
            if updated is not None or step.ledger is None
            else replace(step, ledger=replace(step.ledger, fridge_item_id=None))
        )
    return replace(plan, steps=steps, last_item_id=last.id if last else None), last


async def _insert_movement(tx: Tx, row: dict[str, Any]) -> Movement:
    return movement_from_row(await repo.insert_movement(tx, row))


async def apply_movement(actor: Actor, inp: MovementInput) -> Applied:
    """``applyMovement``: change the fridge by ``delta`` of a food and record it.

    A positive delta merges into a matching item (same food, place, expiry and a
    unit it converts to) or files a new one; a negative one takes the oldest
    expiry first, never below zero, and reports what it could not take."""
    async with run(actor) as tx:
        return await apply_movement_in(tx, inp)


def cook_movement_id(
    household_id: str, recipe_id: str, submit_key: str, ordinal: int
) -> str:
    """``cookMovementId``: the id of the ``ordinal``-th ledger row a cook records
    under ``submit_key``. The same submit names the same rows, so a repeat finds
    them instead of taking the ingredients a second time."""
    digest = hashlib.sha256(
        f"cook\0{household_id}\0{recipe_id}\0{submit_key}\0{ordinal}".encode()
    ).hexdigest()
    # Shaped like a version-5 uuid, as TS shapes it.
    variant = f"{(int(digest[16:18], 16) & 0x3F) | 0x80:02x}"
    return (
        f"{digest[0:8]}-{digest[8:12]}-5{digest[13:16]}-"
        f"{variant}{digest[18:20]}-{digest[20:32]}"
    )


def cook_claim_id(household_id: str, recipe_id: str, submit_key: str) -> str:
    """``cookClaimId``: the row whose presence says that cook already ran."""
    return cook_movement_id(household_id, recipe_id, submit_key, 0)


async def has_movement(tx: Tx, household_id: str, movement_id: str) -> bool:
    return await repo.has_movement(tx, household_id, movement_id)


async def apply_movement_in(tx: Tx, inp: MovementInput) -> Applied:
    if not math.isfinite(inp.delta) or inp.delta == 0:
        raise StockInputError("Enter a non-zero amount.")
    unit = canonical_unit_text(inp.unit)
    if not unit:
        raise StockInputError("Enter a unit.")
    # The food first (the lock order in ``repo.lock_places``): a merge of it waits,
    # or is waited for, and a food merged away meanwhile is refused as unknown. A
    # decrement takes the foods of every item it may draw from too (a product's),
    # then those items, before it reads an amount (``lock_foods_then_items``).
    if inp.delta > 0:
        await lock_food_refs_of(tx, inp.household_id, [inp.food_id])
    else:

        async def draw_plan() -> FoodsAndItems:
            items = await list_items(tx, inp.household_id)
            family = await _family_map(tx, inp.household_id, items, inp.food_id)
            try:
                pool = decrement_pool(items, family, inp.food_id, inp.fridge_item_id)
            except StockInputError:
                # Refused below, after the food's own check, as before.
                pool = []
            return (
                frozenset({inp.food_id, *(i.food_id for i in pool if i.food_id)}),
                frozenset(i.id for i in pool),
            )

        await lock_foods_then_items(tx, inp.household_id, draw_plan)
    food = await _find_food(tx, inp.household_id, inp.food_id)
    now = clock.now()
    mint = inp.new_movement_id or new_id
    base: dict[str, Any] = {
        "household_id": inp.household_id,
        "reason": inp.reason,
        "grocery_line_id": inp.grocery_line_id,
        "recipe_id": inp.recipe_id,
        "meal_id": inp.meal_id,
        "actor_user_id": inp.actor_user_id,
        "created_at": js_iso(now),
    }
    if inp.delta > 0:
        item, applied, applied_unit = await _increment_into(
            tx, food, replace(inp, unit=unit), now
        )
        movement = await _insert_movement(
            tx,
            {
                "id": mint(),
                "food_id": food.id,
                "fridge_item_id": item.id,
                "delta": applied,
                "unit": applied_unit,
                **base,
            },
        )
        return Applied(movement, [movement], None, item)
    effective = await foods.effective_foods_by_ids(
        FoodsStore(tx), inp.household_id, [inp.food_id]
    )
    effective_need = effective[inp.food_id].food if inp.food_id in effective else food
    items = await list_items(tx, inp.household_id)
    family = await _family_map(tx, inp.household_id, items, inp.food_id)
    pool = decrement_pool(items, family, inp.food_id, inp.fridge_item_id)
    await repo.lock_items(tx, inp.household_id, [i.id for i in pool])
    items = await list_items(tx, inp.household_id)
    planned = plan_decrement(
        items,
        family,
        food,
        effective_need,
        inp.food_id,
        inp.delta,
        unit,
        inp.fridge_item_id,
    )
    plan, last = await _apply_plan(tx, inp.household_id, planned)
    rows = planned_movements(plan, food.id, inp.fridge_item_id)
    movements: list[Movement] = []
    for line in rows:
        movements.append(
            await _insert_movement(
                tx,
                {
                    "id": mint(),
                    "food_id": line.food_id,
                    "fridge_item_id": line.fridge_item_id,
                    "delta": line.delta,
                    "unit": line.unit,
                    **base,
                },
            )
        )
    if plan.applied == 0:
        return Applied(
            movements[0],
            movements,
            Shortfall(food.id, food.name, abs(inp.delta), unit),
            None,
        )
    shortfall = (
        Shortfall(food.id, food.name, plan.shortfall, unit)
        if plan.shortfall > 0
        else None
    )
    return Applied(movements[-1], movements, shortfall, last)


async def movements_since(tx: Tx, household_id: str, since: str) -> list[Movement]:
    """``listMovements(household, undefined, since)``: newest first."""
    return [
        movement_from_row(r)
        for r in await repo.list_movements(tx, household_id, since=since)
    ]


# ---- expiry


def days_until_expiry(today: str, expires_on: str) -> int:
    return (date.fromisoformat(expires_on[:10]) - date.fromisoformat(today[:10])).days


def expiry_level(expires_on: str | None, today: str) -> str | None:
    if not expires_on:
        return None
    days = days_until_expiry(today, expires_on)
    if days < 0:
        return "expired"
    if days <= 1:
        return "high"
    if days <= 3:
        return "medium"
    if days <= 7:
        return "low"
    return None


def list_expiring(items: Sequence[Item], today: str, days: int = 3) -> list[Item]:
    """Items dated on or before ``today + days``, soonest first, then by name."""
    latest = (date.fromisoformat(today) + timedelta(days=days)).isoformat()
    dated = [i for i in items if i.expires_on and i.expires_on <= latest]
    return sorted(dated, key=lambda i: (i.expires_on or "", sort_key(i.display_name)))


# ======== fridge ========
type Json = dict[str, Any]


def js(value: float) -> str:
    return number_to_string(float(value))


async def household_timezone(actor: Actor, household_id: str) -> str:
    """The household's time zone name (its own, else the default)."""
    config = await household.config_wire(actor, household_id)
    return str(config["effective_timezone"])


async def household_today(actor: Actor, household_id: str) -> str:
    """``householdToday``: the date in the household's time zone."""
    return profile.today_in_tz(await household_timezone(actor, household_id))


# ---- reads


@dataclass(frozen=True, slots=True)
class FoodRef:
    id: str
    generic_food_id: str | None


def _family(food_id: str, foods_by_id: Mapping[str, FoodRef]) -> str:
    row = foods_by_id.get(food_id)
    return (row.generic_food_id or row.id) if row else food_id


def on_grocery_list(
    food_id: str | None,
    lines: Sequence[tuple[str | None, bool]],
    foods_by_id: Mapping[str, FoodRef],
) -> bool:
    """``onGroceryList``: an unchecked line of the item's food family."""
    if not food_id:
        return False
    family = _family(food_id, foods_by_id)
    return any(
        not checked and line_food and _family(line_food, foods_by_id) == family
        for line_food, checked in lines
    )


@dataclass(frozen=True, slots=True)
class GroceryContext:
    lines: Sequence[tuple[str | None, bool]]
    foods_by_id: Mapping[str, FoodRef]


def fridge_notices(
    items: Sequence[Item], today: str, grocery: GroceryContext | None = None
) -> list[Notice]:
    """``fridgeNotices``: an expired or expiring notice per dated item."""
    out: list[Notice] = []
    for item in items:
        level = expiry_level(item.expires_on, today)
        if level is None:
            continue
        expires_on = item.expires_on or ""
        params: Json = {
            "name": item.display_name,
            "amount": item.amount,
            "unit": item.unit,
            "expiresOn": expires_on,
            "level": level,
        }
        if grocery is not None and item.kind == "food" and item.food_id is not None:
            listed = on_grocery_list(item.food_id, grocery.lines, grocery.foods_by_id)
            params["onGroceryList"] = "yes" if listed else "no"
            if level != "expired":
                params["daysLeft"] = days_until_expiry(today, expires_on)
        out.append(
            Notice(
                code="fridge.expired" if level == "expired" else "fridge.expiring",
                subject_kind="fridge_item",
                subject_id=item.id,
                params=params,
            )
        )
    return out


async def grocery_context(tx: Tx, household_id: str) -> GroceryContext:
    lines = [
        (r["food_id"], bool(r["checked"]))
        for r in await repo.grocery_line_foods(tx, household_id)
    ]
    listed = await foods.list_foods(FoodsStore(tx), household_id)
    return GroceryContext(
        lines, {f.id: FoodRef(f.id, f.generic_food_id) for f in listed}
    )


async def grocery_context_once(
    actor: Actor, tx: Tx, household_id: str
) -> GroceryContext:
    """``grocery_context``, read once for a person inside ``request_reads``."""
    return await request_reads.once_one(
        actor,
        household_id,
        request_reads.GROCERY_CONTEXT,
        lambda: grocery_context(tx, household_id),
    )


async def get_fridge(actor: Actor, household_id: str) -> tuple[str, Json]:
    """``get_fridge``: each place with its items and their expiry notices."""
    today = await household_today(actor, household_id)
    async with run(actor) as tx:
        locations = await list_locations(tx, household_id)
        items = await list_items(tx, household_id)
        grocery = await grocery_context(tx, household_id)
    payload: list[Json] = []
    for loc in locations:
        payload.append(
            {
                "id": loc.id,
                "name": loc.name,
                "sort_order": loc.sort_order,
                "items": [
                    {
                        "id": item.id,
                        "location_id": item.location_id,
                        "location": loc.name,
                        "kind": item.kind,
                        "display_name": item.display_name,
                        "amount": item.amount,
                        "unit": item.unit,
                        "expires_on": item.expires_on,
                        "days_left": days_until_expiry(today, item.expires_on)
                        if item.expires_on
                        else None,
                        "notices": wire_list(fridge_notices([item], today, grocery)),
                    }
                    for item in items
                    if item.location_id == loc.id
                ],
            }
        )
    count = sum(len(p["items"]) for p in payload)
    if not payload:
        text = "No fridge locations."
    elif count == 0:
        text = (
            "\n".join(f"{p['name']}{id_tag(p['id'], 'location_id')}" for p in payload)
            + "\nFridge is empty."
        )
    else:
        blocks: list[str] = []
        for p in payload:
            lines = (
                "\n".join(
                    f"  {i['display_name']} {js(i['amount'])} {i['unit']}"
                    + (f" exp {i['expires_on']}" if i["expires_on"] else "")
                    + id_tag(i["id"])
                    for i in p["items"]
                )
                if p["items"]
                else "  (empty)"
            )
            blocks.append(f"{p['name']}{id_tag(p['id'], 'location_id')}\n{lines}")
        text = "\n".join(blocks)
    return text, js_json({"locations": payload})


# ``list_expiring``'s recipe ideas come from the recipes domain, which installs
# them here: for the expiring items, the recipe each could go into and the best one.
@dataclass(frozen=True, slots=True)
class UseSoon:
    recipe_for: Mapping[str, Json | None]
    featured: Json | None


type UseSoonFn = Callable[
    [Actor, str, Sequence[Item], Sequence[Item]], Awaitable[UseSoon]
]


async def _no_recipes(
    _actor: Actor, _household_id: str, _items: Sequence[Item], _expiring: Sequence[Item]
) -> UseSoon:
    return UseSoon({}, None)


_use_soon: list[UseSoonFn] = [_no_recipes]


def install_use_soon(fn: UseSoonFn | None) -> None:
    """The recipes domain's ``useSoonFromPrefetch``; None puts back no ideas."""
    _use_soon[0] = fn or _no_recipes


async def expiring(actor: Actor, household_id: str, days: int) -> tuple[str, Json]:
    today = await household_today(actor, household_id)
    async with run(actor) as tx:
        locations = await list_locations(tx, household_id)
        items = await list_items(tx, household_id)
    soon = list_expiring(items, today, days)
    names = {loc.id: loc.name for loc in locations}
    uses = (
        await _use_soon[0](actor, household_id, items, soon)
        if soon
        else UseSoon({}, None)
    )
    rows = [
        {
            "id": i.id,
            "display_name": i.display_name,
            "amount": i.amount,
            "unit": i.unit,
            "expires_on": i.expires_on or "",
            "location": names.get(i.location_id, ""),
            "days_left": days_until_expiry(today, i.expires_on) if i.expires_on else 0,
            "recipe": uses.recipe_for.get(i.id),
        }
        for i in soon
    ]
    featured = uses.featured
    if not rows:
        text = "Nothing expiring soon."
    else:
        lines = [
            fridge_expiry_line(i.display_name, i.amount, i.unit, i.expires_on or "")
            + id_tag(i.id)
            + (
                id_tag(str(recipe["id"]), "recipe_id")
                if (recipe := uses.recipe_for.get(i.id))
                else ""
            )
            for i in soon
        ]
        if featured:
            lines.append(
                f"Best use: {featured['name']}{id_tag(featured['id'], 'recipe_id')}"
            )
        text = "\n".join(lines)
    return text, js_json({"items": rows, "featured": featured})


# ---- locations


async def add_location(actor: Actor, household_id: str, name: str) -> Location:
    trimmed = js_trim(name)
    if not trimmed:
        raise KitchenInputError("Enter a location name.")
    async with run(actor) as tx:
        existing = await list_locations(tx, household_id)
        key = trimmed.lower()
        if any(js_trim(loc.name).lower() == key for loc in existing):
            raise KitchenInputError("That location already exists.")
        order = max((loc.sort_order for loc in existing), default=-1) + 1
        row = await repo.insert_location(
            tx,
            {
                "id": new_id(),
                "household_id": household_id,
                "name": trimmed,
                "sort_order": order,
            },
        )
    return Location(
        str(row["id"]), household_id, str(row["name"]), int(row["sort_order"])
    )


async def _require_location(tx: Tx, household_id: str, location_id: str) -> Location:
    """The place an item is about to be filed into. No lock: the write's foreign
    key takes its key-share lock after the item's (the lock order in
    ``repo.lock_places``), as TS's insert or update does."""
    found = next(
        (
            loc
            for loc in await list_locations(tx, household_id)
            if loc.id == location_id
        ),
        None,
    )
    if found is None:
        raise KitchenInputError("Unknown location.")
    return found


async def _delete_item_adjust(
    tx: Tx, household_id: str, item_id: str, actor_user_id: str | None = None
) -> bool:
    """``deleteFridgeItemAdjust``: take the whole item out through the ledger. Its
    food is locked before the item (held already when the caller took both)."""
    await _lock_item_and_its_food(tx, household_id, item_id)
    current = next(
        (i for i in await list_items(tx, household_id) if i.id == item_id), None
    )
    if current is None:
        return False
    if not current.food_id:
        raise StockInputError(f"{current.display_name} is not linked to a food.")
    await apply_movement_in(
        tx,
        MovementInput(
            household_id=household_id,
            food_id=current.food_id,
            delta=-current.amount,
            unit=current.unit,
            reason="adjust",
            fridge_item_id=current.id,
            actor_user_id=actor_user_id,
        ),
    )
    return True


async def delete_location_as_agent(caller: ToolCaller, location_id: str) -> object:
    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[bool]:
        tx = rec.tx
        # The items filed there and their foods, then the place (``repo.lock_places``),
        # as TS's ``removeFridgeLocation`` takes them; one filed meanwhile is taken
        # with them again in order (``lock_place_for_delete``). One moved out
        # meanwhile stays where it is now, with its ledger and out of the undo.
        await lock_place_for_delete(tx, household_id, location_id)
        location = next(
            (
                loc
                for loc in await list_locations(tx, household_id)
                if loc.id == location_id
            ),
            None,
        )
        filed = [
            i
            for i in await list_items(tx, household_id)
            if i.location_id == location_id
        ]
        count = len(filed) if location else 0
        report = await rec.capture_cascade("fridge_locations", [{"id": location_id}])
        await capture_dismissals(
            rec, household_id, dismissed_on("fridge_item", [i.id for i in filed])
        )
        deleted = False
        if location is not None:
            for item in filed:
                await _delete_item_adjust(tx, household_id, item.id)
            deleted = await repo.delete_location(tx, household_id, location_id)
        items_text = (
            f" and its {count} item{'' if count == 1 else 's'}" if count > 0 else ""
        )
        name = location.name if location else location_id
        return DestructiveWrite(
            value=deleted,
            summary=f"Deleted fridge location {name}{items_text}"
            f"{uncaptured_note(report.uncaptured)}",
            changed=deleted,
        )

    done = await run_destructive(caller, "delete_fridge_location", write)
    if isinstance(done, Refused):
        return done.result
    text = (
        f"Deleted location {location_id}."
        if done.value
        else f"No location found with id {location_id}."
    )
    return with_undo(text, done.undo)


# ---- adding items


@dataclass(frozen=True, slots=True)
class Prepared:
    location_id: str
    amount: float
    unit: str
    food: Food


def _parse_amount(amount: float) -> float:
    if not (amount == amount and abs(amount) != float("inf")) or amount <= 0:
        raise KitchenInputError("Enter an amount greater than zero.")
    return amount


def _foods_error(err: foods.FoodsInputError) -> KitchenInputError:
    return KitchenInputError(str(err.detail))


type BarcodeLookup = Callable[[str], Awaitable[Any]]


async def prepare_add(
    actor: Actor,
    household_id: str,
    *,
    location_id: str,
    kind: Literal["food", "supply"],
    amount: float,
    name: str | None,
    unit: str | None,
    food_id: str | None,
    barcode: str | None,
    on_similar: Literal["ask", "create"],
    check_numbers: bool = False,
    macros: foods.MacroFields | None = None,
    filled: list[str] | None = None,
) -> Prepared:
    """The ``prepareAdd*`` family: check the place and amount, then find (or make)
    the catalog food. Commits on its own, as TS's autocommit store does; a food
    Open Food Facts filled for a barcode then moves the recipes that read it.

    ``check_numbers`` is ``add_to_fridge``'s: the food ends with all four macros
    (``require_numbers``, with the ``macros`` sent) or the call is refused, inside the
    transaction the caller holds, which then also follows the recipes after it commits
    through the ``filled`` list it gave."""
    follows_itself = filled is None
    filled = [] if filled is None else filled
    try:
        async with run(actor) as tx:
            await _require_location(tx, household_id, location_id)
            store = FoodsStore(tx)
            if kind == "supply":
                unit_text = canonical_unit_text(unit or "")
                if not unit_text:
                    raise KitchenInputError("Enter a unit.")
                checked = _parse_amount(amount)
                try:
                    food = (
                        await foods.find_food_by_id(store, household_id, food_id)
                        if food_id
                        else await foods.find_or_create_manual_food(
                            store,
                            household_id,
                            "supply",
                            name or "",
                            on_similar=on_similar,
                        )
                    )
                except foods.FoodsInputError as err:
                    raise _foods_error(err) from err
                if food.kind != "supply":
                    raise KitchenInputError("That catalog item is a food.")
                return Prepared(location_id, checked, unit_text, food)
            checked = _parse_amount(amount)
            try:
                if food_id:
                    food = await foods.find_food_by_id(store, household_id, food_id)
                    if food.kind != "food":
                        raise KitchenInputError("That catalog item is a supply.")
                elif barcode:
                    food = await foods.find_or_create_food_by_barcode(
                        store,
                        household_id,
                        barcode,
                        filled=filled,
                        checking_numbers=check_numbers,
                    )
                else:
                    food = await foods.find_or_create_manual_food(
                        store, household_id, "food", name or "", on_similar=on_similar
                    )
            except foods.FoodsInputError as err:
                raise _foods_error(err) from err
            if check_numbers:
                food = await foods.require_numbers(store, household_id, food, macros)
            return Prepared(
                location_id, checked, stored_food_unit(unit, food.default_unit), food
            )
    finally:
        if follows_itself:
            await recipe_follow.after_food_write(actor, household_id, filled)


async def add_to_fridge(
    actor: Actor,
    household_id: str,
    *,
    location_id: str,
    kind: Literal["food", "supply"],
    amount: float,
    name: str | None,
    unit: str | None,
    food_id: str | None,
    barcode: str | None,
    on_similar: Literal["ask", "create"],
    macros: foods.MacroFields | None = None,
    actor_user_id: str | None = None,
) -> Item:
    """``prepare_add`` then ``add_item``. While ``strict-macros`` is on, or when the
    request sends ``macros``, the two (and what they make) are one transaction, so a
    food that is refused for its numbers, or an add that fails after them, leaves
    nothing behind; the recipes follow once it has committed. Otherwise they commit
    one after the other, as before."""
    prepare = partial(
        prepare_add,
        actor,
        household_id,
        location_id=location_id,
        kind=kind,
        amount=amount,
        name=name,
        unit=unit,
        food_id=food_id,
        barcode=barcode,
        on_similar=on_similar,
    )
    if macros is None and not await foods.strict_macros_on(household_id):
        return await add_item(actor, household_id, await prepare(), actor_user_id)
    filled: list[str] = []
    try:
        async with run(actor):
            prepared = await prepare(check_numbers=True, macros=macros, filled=filled)
            return await add_item(actor, household_id, prepared, actor_user_id)
    finally:
        await recipe_follow.after_food_write(actor, household_id, filled)


async def add_item(
    actor: Actor,
    household_id: str,
    prepared: Prepared,
    actor_user_id: str | None = None,
) -> Item:
    """``addFridgeItemAdjust``: file the amount through the ledger. The web route
    names the person who added it (``actorUserId``); the tool names nobody."""
    async with run(actor) as tx:
        added = await apply_movement_in(
            tx,
            MovementInput(
                household_id=household_id,
                food_id=prepared.food.id,
                delta=prepared.amount,
                unit=prepared.unit,
                reason="adjust",
                location_id=prepared.location_id,
                actor_user_id=actor_user_id,
            ),
        )
    if added.item is None:
        raise RuntimeError("Could not add fridge item.")
    return added.item


# ---- changing items


async def update_quantity(
    actor: Actor,
    household_id: str,
    item_id: str,
    amount: float,
    unit: str | None,
    actor_user_id: str | None = None,
) -> Item | None:
    """``updateFridgeItemQuantityAdjust``: set an item's amount, recording the
    difference as an adjustment."""
    async with run(actor) as tx:
        await _lock_item_and_its_food(tx, household_id, item_id)
        current = next(
            (i for i in await list_items(tx, household_id) if i.id == item_id), None
        )
        if current is None:
            return None
        if not current.food_id:
            raise StockInputError(f"{current.display_name} is not linked to a food.")
        if (
            not (amount == amount and abs(amount) != float("inf"))
            or round_amount(amount) <= 0
        ):
            raise StockInputError("Enter an amount greater than zero.")
        chosen = js_trim(unit) if unit is not None else ""
        chosen = chosen or current.unit
        if not chosen:
            raise StockInputError("Enter a unit.")
        store = FoodsStore(tx)
        try:
            food = await foods.find_food_by_id(store, household_id, current.food_id)
        except foods.FoodsInputError as err:
            raise StockInputError(str(err.detail)) from err
        effective = await foods.effective_foods_by_ids(
            store, household_id, [current.food_id]
        )
        need = effective[current.food_id].food if current.food_id in effective else food
        factors = merge_factors(replace(food, quick_logged=need.quick_logged), need)
        in_unit = convert_stock_amount(current.amount, current.unit, chosen, factors)
        if in_unit is None:
            raise StockInputError(
                "That amount cannot be merged into the existing item."
            )
        delta = round_amount(amount - in_unit)
        if delta == 0:
            if chosen == current.unit and current.amount == round_amount(amount):
                return current
            return await update_item(
                tx, replace(current, amount=round_amount(amount), unit=chosen)
            )
        result = await apply_movement_in(
            tx,
            MovementInput(
                household_id=household_id,
                food_id=current.food_id,
                delta=delta,
                unit=chosen,
                reason="adjust",
                fridge_item_id=current.id,
                actor_user_id=actor_user_id,
            ),
        )
        return result.item


async def move_item(
    actor: Actor, household_id: str, item_id: str, location_id: str
) -> Item | None:
    async with run(actor) as tx:
        return await _move_item(tx, household_id, item_id, location_id)


async def _move_item(
    tx: Tx, household_id: str, item_id: str, location_id: str
) -> Item | None:
    await _require_location(tx, household_id, location_id)
    await repo.lock_items(tx, household_id, [item_id])
    current = next(
        (i for i in await list_items(tx, household_id) if i.id == item_id), None
    )
    if current is None:
        return None
    # The place's key-share lock, where the update's foreign key would take it (the
    # lock order in ``repo.lock_places``): a place deleted since it was checked
    # above is refused as gone, not with the foreign key's error.
    if location_id != current.location_id and location_id not in (
        await repo.lock_places(tx, household_id, {location_id: "key share"})
    ):
        raise KitchenInputError("Unknown location.")
    return await update_item(tx, replace(current, location_id=location_id))


async def delete_item_as_agent(caller: ToolCaller, item_id: str) -> object:
    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[bool]:
        tx = rec.tx
        item = next(
            (i for i in await list_items(tx, household_id) if i.id == item_id), None
        )
        await rec.capture_cascade("fridge_items", [{"id": item_id}])
        await capture_dismissals(
            rec, household_id, dismissed_on("fridge_item", [item_id])
        )
        deleted = await _delete_item_adjust(tx, household_id, item_id)
        return DestructiveWrite(
            value=deleted,
            summary=f"Deleted fridge item {item.display_name if item else item_id}",
            changed=deleted,
        )

    done = await run_destructive(caller, "delete_fridge_item", write)
    if isinstance(done, Refused):
        return done.result
    text = (
        f"Deleted fridge item {item_id}."
        if done.value
        else f"No fridge item found with id {item_id}."
    )
    return with_undo(text, done.undo)


def shortfall_text(rows: Sequence[tuple[str, float, str]]) -> str:
    if not rows:
        return ""
    return (
        " Shortfall: "
        + "; ".join(f"{name} {js(amount)} {unit}" for name, amount, unit in rows)
        + "."
    )


def _shortfall_rows(applied: Applied) -> list[tuple[str, float, str]]:
    s = applied.shortfall
    return [(s.display_name, s.amount, s.unit)] if s else []


async def _lock_item_and_its_food(tx: Tx, household_id: str, item_id: str) -> None:
    """The item's food, then the item (the lock order in ``repo.lock_places``)."""
    await _lock_items_and_their_foods(tx, household_id, [item_id])


async def _lock_items_and_their_foods(
    tx: Tx, household_id: str, item_ids: Sequence[str]
) -> None:
    """Their foods (key share, step 0), then the items (step 1), each set by id
    (``lock_foods_then_items``). The foods are read from the items without a lock
    and again once both are held: an item a merge moved meanwhile brings the food
    it moved it to, and the locks are taken again in order, so the write never
    locks that food late, against a second merge holding it and waiting for the
    item this write holds."""
    wanted = frozenset(item_ids)

    async def plan() -> FoodsAndItems:
        found = [i for i in await list_items(tx, household_id) if i.id in wanted]
        return (frozenset(i.food_id for i in found if i.food_id), wanted)

    await lock_foods_then_items(tx, household_id, plan)


async def lock_place_for_delete(tx: Tx, household_id: str, location_id: str) -> None:
    """A place delete's locks, as TS's ``removeFridgeLocation`` takes them: the
    foods of the items filed there (key share, step 0), the items (step 1), then
    the place ``for update``. An item filed or moved into the place holds its
    key-share lock until it commits, so once the place is held nothing more is
    filed there and the items read again then are the whole set; an item that came
    meanwhile, or one whose food a merge changed, is taken with the rest again in
    order (``lock_until_stable``), never locked late against a write holding its
    food and waiting for an item this delete holds."""

    async def plan() -> frozenset[tuple[str, str | None]]:
        return frozenset(
            (i.id, i.food_id)
            for i in await list_items(tx, household_id)
            if i.location_id == location_id
        )

    async def lock(filed: frozenset[tuple[str, str | None]]) -> None:
        await lock_food_refs_of(tx, household_id, sorted({f for _, f in filed if f}))
        await repo.lock_items(tx, household_id, sorted({i for i, _ in filed}))
        await repo.lock_places(tx, household_id, {location_id: "update"})

    await lock_until_stable(tx, plan, lock, widen_set)


async def lock_for_sheet_add(
    tx: Tx, household_id: str, may_raise: Callable[[Sequence[Line]], Iterable[str]]
) -> frozenset[str]:
    """Steps 2 and 3 of the lock order for the recipe sheet's grocery add: every store
    of the household and each store's sections (``key share``, where a new line's
    foreign keys would take them), then the lines it may raise (``may_raise`` picks
    them from the list), by id. A line of one of its foods that is listed while the add
    waits is not locked late, against a write holding it and waiting for a line this
    add holds (a delete or a move of several): the locks are given back and taken again
    in order with it (``lock_until_stable``). Returns the ids of the lines it holds."""

    async def plan() -> frozenset[str]:
        return frozenset(may_raise(await list_lines(tx, household_id)))

    async def lock(line_ids: frozenset[str]) -> None:
        stores = await list_stores(tx, household_id)
        await repo.lock_stores(tx, household_id, {s.id: "key share" for s in stores})
        sections = await all_sections(tx, stores)
        await repo.lock_sections(
            tx, household_id, {s.id: "key share" for s in sections}
        )
        await repo.lock_lines(tx, household_id, sorted(line_ids))

    return await lock_until_stable(tx, plan, lock, widen_set)


async def hold_store(tx: Tx, household_id: str, store_id: str) -> bool:
    """A store's key-share lock, taken just before a write that names it (step 2 of
    the lock order); False when the store is gone, deleted meanwhile included."""
    return store_id in await repo.lock_stores(tx, household_id, {store_id: "key share"})


async def hold_section(tx: Tx, household_id: str, section_id: str) -> bool:
    """A section's key-share lock, taken after its store's and just before a line is
    filed into it; False when the section is gone, deleted meanwhile included."""
    return section_id in await repo.lock_sections(
        tx, household_id, {section_id: "key share"}
    )


async def lock_store_for_delete(
    tx: Tx, household_id: str, store_id: str, stores: Mapping[str, repo.RowLock]
) -> None:
    """A store delete's locks: the foods whose usual store it is, ``no key update``
    (step 0), as the delete clears their ``usual_store_id``, then ``stores`` (step
    2: the store, and the one its lines move to). A food naming the store has to
    key-share lock it first, so once the store is held none can come to name it and
    the ones that did have committed: the foods read again then are the whole set.
    One that joined while the delete waited (a merge gave it the store) is not
    locked late, against a write holding it and waiting for the store: the locks
    are given back and taken again in order with it (``lock_until_stable``)."""
    foods = FoodsStore(tx)

    async def plan() -> frozenset[str]:
        return frozenset(
            await repo.food_ids_with_usual_store(tx, household_id, store_id)
        )

    async def lock(food_ids: frozenset[str]) -> None:
        await foods.lock_foods(household_id, dict.fromkeys(food_ids, "no key update"))
        await repo.lock_stores(tx, household_id, stores)

    await lock_until_stable(tx, plan, lock, widen_set)


async def _take(
    tx: Tx,
    household_id: str,
    item_id: str,
    amount: float | None,
    reason: Literal["eat", "discard"],
    actor_user_id: str | None,
) -> tuple[Applied, Item]:
    """``eatFridgeItem`` / ``discardFridgeItem``: take an amount (the whole item by
    default) out of one item."""
    await _lock_item_and_its_food(tx, household_id, item_id)
    current = next(
        (i for i in await list_items(tx, household_id) if i.id == item_id), None
    )
    if current is None:
        raise StockInputError("Unknown fridge item.")
    if not current.food_id:
        raise StockInputError(f"{current.display_name} is not linked to a food.")
    take = amount if amount is not None else current.amount
    if not (take == take and abs(take) != float("inf")) or not round_amount(take) > 0:
        raise StockInputError("Enter an amount greater than zero.")
    applied = await apply_movement_in(
        tx,
        MovementInput(
            household_id=household_id,
            food_id=current.food_id,
            delta=-take,
            unit=current.unit,
            reason=reason,
            fridge_item_id=current.id,
            actor_user_id=actor_user_id,
        ),
    )
    return applied, current


@dataclass(frozen=True, slots=True)
class Eaten:
    text: str
    shortfall: Json | None
    meal_id: str | None
    # The meal has an item with no figures (a per-100 ml food kept in grams with
    # no density): the web says so instead of a plain success.
    unknown: bool = False


async def eat(
    actor: Actor,
    household_id: str,
    eater_id: str,
    item_id: str,
    amount: float | None,
    meal_type: str | None,
) -> Eaten:
    """``eat_fridge_item``: deduct the item, then log a food-backed meal through the
    nutrition service (a supply logs none) and tie the movement to it. Each step
    commits on its own, in TS's order."""
    from foodable_api.domains.nutrition import service as nutrition

    async with run(actor) as tx:
        eaten, before = await _take(tx, household_id, item_id, amount, "eat", eater_id)
    applied = abs(eaten.movement.delta)
    shortfall = (
        {"amount": eaten.shortfall.amount, "unit": eaten.shortfall.unit}
        if eaten.shortfall
        else None
    )
    meal_id: str | None = None
    unknown_note = ""
    if applied > 0 and before.food_id:
        async with run(actor) as tx:
            food = await foods.find_food_by_id(
                FoodsStore(tx), household_id, before.food_id
            )
        if food.kind != "food":
            return Eaten(
                f"Used {js(applied)} {before.unit} of {before.display_name}.",
                shortfall,
                None,
            )
        computed = await nutrition.meal_write_from_items(
            actor,
            household_id,
            [
                nutrition.MealItemSpec(
                    food_id=before.food_id,
                    amount=applied,
                    unit=before.unit,
                    name=before.display_name,
                )
            ],
        )
        inserted = await nutrition.insert_meal(
            actor,
            eater_id,
            nutrition.MealWrite(
                description=computed.description,
                meal_type=meal_type or "snack",
                calories=computed.totals.get("calories"),
                protein_g=computed.totals.get("protein_g"),
                carbs_g=computed.totals.get("carbs_g"),
                fat_g=computed.totals.get("fat_g"),
                fiber_g=computed.totals.get("fiber_g"),
                sugar_g=computed.totals.get("sugar_g"),
                alcohol_g=computed.totals.get("alcohol_g"),
                caffeine_mg=computed.totals.get("caffeine_mg"),
                items=computed.items,
                item_digest=computed.item_digest,
            ),
        )
        meal_id = str(inserted.meal["id"])
        if computed.unknown_note:
            unknown_note = " " + computed.unknown_note.strip()
        async with run(actor) as tx:
            await repo.link_meal(tx, household_id, eaten.movement.id, meal_id)
    text = (
        f"Ate {js(applied)} {before.unit} {before.display_name}."
        f"{shortfall_text(_shortfall_rows(eaten))}{unknown_note}"
        f"{f' Meal logged:{id_tag(meal_id)}' if meal_id else ''}"
    )
    return Eaten(text, shortfall, meal_id, bool(unknown_note))


async def discard_as_agent(
    caller: ToolCaller, item_id: str, amount: float | None
) -> object:
    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Applied]:
        tx = rec.tx
        # The item's food, then the item (step 0, then 1), as ``_take`` takes them.
        await _lock_item_and_its_food(tx, household_id, item_id)
        item = next(
            (i for i in await list_items(tx, household_id) if i.id == item_id), None
        )
        tossing = amount if amount is not None else (item.amount if item else 0)
        removes = (
            item is None or round_amount(item.amount - min(item.amount, tossing)) <= 0
        )
        if removes:
            await rec.capture_cascade("fridge_items", [{"id": item_id}])
            await capture_dismissals(
                rec, household_id, dismissed_on("fridge_item", [item_id])
            )
        else:
            await rec.capture_by_ids("fridge_items", [item_id], "updated")
        tossed, _ = await _take(tx, household_id, item_id, amount, "discard", None)
        remains = any(i.id == item_id for i in await list_items(tx, household_id))
        if remains == removes:
            raise RuntimeError(
                "The fridge item changed while it was being tossed. Nothing was "
                "changed; try again."
            )
        return DestructiveWrite(
            value=tossed,
            summary=f"Tossed {js(abs(tossed.movement.delta))} {tossed.movement.unit} "
            f"of {item.display_name if item else item_id}",
        )

    done = await run_destructive(caller, "discard_fridge_item", write)
    if isinstance(done, Refused):
        return done.result
    tossed = done.value
    return with_undo(
        f"Tossed {js(abs(tossed.movement.delta))} {tossed.movement.unit}."
        f"{shortfall_text(_shortfall_rows(tossed))}",
        done.undo,
    )


# ---- several at a time


def _item_count(count: int) -> str:
    return f"{count} fridge {'item' if count == 1 else 'items'}"


def _missing_error(missing: Sequence[str]) -> KitchenInputError:
    return KitchenInputError(
        f"No fridge item found with id {', '.join(missing)}. Nothing was changed."
    )


async def move_items_as_agent(
    caller: ToolCaller, ids: Sequence[str], location_id: str
) -> object:
    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Json]:
        tx = rec.tx
        # No place lock: the update's foreign key takes its key-share lock after the
        # items' locks (the lock order in ``repo.lock_places``), as TS's does.
        locations = await list_locations(tx, household_id)
        target = next((loc for loc in locations if loc.id == location_id), None)
        if target is None:
            raise KitchenInputError(
                f"No fridge location found with id {location_id}. Nothing was changed."
            )
        unique = list(dict.fromkeys(ids))
        by_id = {i.id: i for i in await list_items(tx, household_id)}
        missing = [i for i in unique if i not in by_id]
        if missing:
            raise _missing_error(missing)
        await _lock_items_and_their_foods(tx, household_id, unique)
        by_id = {i.id: i for i in await list_items(tx, household_id)}
        missing = [i for i in unique if i not in by_id]
        if missing:
            raise _missing_error(missing)
        found = [by_id[i] for i in unique]
        moving = [i for i in found if i.location_id != target.id]
        await rec.capture_by_ids("fridge_items", [i.id for i in moving], "updated")
        names = {loc.id: loc.name for loc in locations}
        moved: list[Json] = []
        for item in moving:
            saved = await update_item(tx, replace(item, location_id=target.id))
            if saved is None:
                raise KitchenInputError(
                    f"Fridge item {item.display_name} changed while it was being "
                    "moved. Nothing was changed. Try again."
                )
            moved.append(
                {
                    "id": item.id,
                    "display_name": item.display_name,
                    "from_location_id": item.location_id,
                    "from_location": names.get(item.location_id, ""),
                }
            )
        value = {
            "location_id": target.id,
            "location": target.name,
            "moved": moved,
            "unchanged": [i.id for i in found if i.location_id == target.id],
        }
        return DestructiveWrite(
            value=value,
            summary=f"Moved {_item_count(len(moved))} to {target.name}",
            changed=bool(moved),
        )

    done = await run_destructive(caller, "move_fridge_items", write)
    if isinstance(done, Refused):
        return done.result
    value = done.value
    moved, unchanged = value["moved"], value["unchanged"]
    said = [
        f"Moved {_item_count(len(moved))} to {value['location']}: "
        f"{', '.join(m['display_name'] for m in moved)}."
        if moved
        else f"Nothing moved: everything is already in {value['location']}.",
        f"{_item_count(len(unchanged))} already there."
        if moved and unchanged
        else "Already there."
        if unchanged
        else "",
    ]
    return with_undo(" ".join(s for s in said if s), done.undo), value


async def delete_items_as_agent(caller: ToolCaller, ids: Sequence[str]) -> object:
    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Json]:
        tx = rec.tx
        unique = list(dict.fromkeys(ids))
        by_id = {i.id: i for i in await list_items(tx, household_id)}
        missing = [i for i in unique if i not in by_id]
        if missing:
            raise _missing_error(missing)
        # Their foods, then the items (step 0, then 1), as each delete takes them.
        await _lock_items_and_their_foods(tx, household_id, unique)
        by_id = {i.id: i for i in await list_items(tx, household_id)}
        missing = [i for i in unique if i not in by_id]
        if missing:
            raise _missing_error(missing)
        found = [by_id[i] for i in unique]
        report = await rec.capture_cascade(
            "fridge_items", [{"id": i.id} for i in found]
        )
        await capture_dismissals(rec, household_id, dismissed_on("fridge_item", unique))
        for item in found:
            if not await _delete_item_adjust(tx, household_id, item.id):
                raise KitchenInputError(
                    f"Fridge item {item.display_name} changed while it was being "
                    "removed. Nothing was changed. Try again."
                )
        value = {
            "deleted": [
                {
                    "id": i.id,
                    "display_name": i.display_name,
                    "amount": i.amount,
                    "unit": i.unit,
                }
                for i in found
            ]
        }
        return DestructiveWrite(
            value=value,
            summary=f"Deleted {_item_count(len(found))}: "
            f"{', '.join(i.display_name for i in found)}"
            f"{uncaptured_note(report.uncaptured)}",
            changed=bool(found),
        )

    done = await run_destructive(caller, "delete_fridge_items", write)
    if isinstance(done, Refused):
        return done.result
    deleted = done.value["deleted"]
    text = with_undo(
        f"Deleted {_item_count(len(deleted))}: "
        + ", ".join(
            f"{d['display_name']} ({js(d['amount'])} {d['unit']})" for d in deleted
        )
        + ".",
        done.undo,
    )
    return text, done.value


# ======== grocery ========
log = logging.getLogger(__name__)

type Source = Literal["manual", "recipe", "restock", "notice", "plan"]
type StoreReason = Literal["chosen", "usual", "list", "preferred", "default"]
type AmountReason = Literal["chosen", "usual", "default"]

GROCERY_LINE_SOURCES: tuple[Source, ...] = (
    "manual",
    "recipe",
    "restock",
    "notice",
    "plan",
)
GROCERY_DEFAULT_STORE_KEY = "grocery.default_store_id"
GROCERY_USE_USUAL_STORE_KEY = "grocery.use_usual_store"
UNKNOWN_ALLERGEN_TEXT = "unknown allergen data"
ALLERGEN_LABELS = {
    "peanut": "Peanut",
    "tree_nut": "Tree nut",
    "milk": "Milk",
    "egg": "Egg",
    "wheat": "Wheat",
    "soy": "Soy",
    "fish": "Fish",
    "shellfish": "Shellfish",
    "sesame": "Sesame",
    "other": "Other",
}
# The input that takes each related id (``NOTICE_KIND_INPUT``).
_KIND_INPUT = {
    "food": "food_id",
    "recipe": "recipe_id",
    "recipe_ingredient": "ingredient_id",
    "fridge_item": "id",
    "grocery_line": "id",
    "member": "user_id",
}


# ---- rows


@dataclass(frozen=True, slots=True)
class Line:
    id: str
    household_id: str
    store_id: str
    section_id: str
    kind: Kind
    display_name: str
    amount: float
    unit: str
    food_id: str | None
    checked: bool
    source: Source
    source_fridge_item_id: str | None
    note: str | None


@dataclass(frozen=True, slots=True)
class Store:
    id: str
    household_id: str
    name: str
    sort_order: int


@dataclass(frozen=True, slots=True)
class Section:
    id: str
    household_id: str
    store_id: str
    name: str
    sort_order: int
    hidden: bool
    is_other: bool


@dataclass(frozen=True, slots=True)
class Prefs:
    default_store_id: str | None = None
    use_usual_store: bool = False


def _blank_none(value: Any) -> str | None:
    return None if value is None or value == "" else str(value)


def _source(raw: Any) -> Source:
    if raw is None:
        return "manual"
    for s in GROCERY_LINE_SOURCES:
        if s == str(raw):
            return s
    raise ValueError(f"Invalid grocery line source: {raw}")


def line_from_row(row: Mapping[str, Any]) -> Line:
    """``groceryLineFromRow``."""
    return Line(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        store_id=str(row["store_id"]),
        section_id=str(row["section_id"]),
        kind="supply" if row["kind"] == "supply" else "food",
        display_name=str(row["display_name"]),
        amount=float(row["amount"]),
        unit=str(row["unit"]),
        food_id=_blank_none(row.get("food_id")),
        checked=bool(row["checked"]),
        source=_source(row.get("source")),
        source_fridge_item_id=_blank_none(row.get("source_fridge_item_id")),
        note=_blank_none(row.get("note")),
    )


def line_to_row(line: Line) -> Json:
    return {
        "id": line.id,
        "household_id": line.household_id,
        "store_id": line.store_id,
        "section_id": line.section_id,
        "kind": line.kind,
        "display_name": line.display_name,
        "amount": line.amount,
        "unit": line.unit,
        "food_id": line.food_id,
        "checked": line.checked,
        "source": line.source,
        "source_fridge_item_id": line.source_fridge_item_id,
        "note": line.note,
    }


def _store(row: Mapping[str, Any]) -> Store:
    return Store(
        str(row["id"]),
        str(row["household_id"]),
        str(row["name"]),
        int(row["sort_order"]),
    )


def _section(row: Mapping[str, Any]) -> Section:
    return Section(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        store_id=str(row["store_id"]),
        name=str(row["name"]),
        sort_order=int(row["sort_order"]),
        hidden=bool(row["hidden"]),
        is_other=bool(row["is_other"]),
    )


def prefs_from_json(raw: Any) -> Prefs:
    """``groceryPreferencesFromJson``: the two grocery keys; anything else ignored."""
    if not isinstance(raw, dict):
        return Prefs()
    record: dict[str, Any] = raw  # pyright: ignore[reportUnknownVariableType]
    store_id = record.get(GROCERY_DEFAULT_STORE_KEY)
    return Prefs(
        default_store_id=js_trim(store_id)
        if isinstance(store_id, str) and js_trim(store_id)
        else None,
        use_usual_store=record.get(GROCERY_USE_USUAL_STORE_KEY) is True,
    )


async def list_lines(tx: Tx, household_id: str) -> list[Line]:
    return [line_from_row(r) for r in await repo.list_lines(tx, household_id)]


async def list_lines_once(actor: Actor, tx: Tx, household_id: str) -> list[Line]:
    """``list_lines``, read once for a person inside ``request_reads``."""
    return await request_reads.once_list(
        actor,
        household_id,
        request_reads.GROCERY_LINES,
        lambda: list_lines(tx, household_id),
    )


async def list_stores(tx: Tx, household_id: str) -> list[Store]:
    return [_store(r) for r in await repo.list_stores(tx, household_id)]


async def list_sections(tx: Tx, store_id: str) -> list[Section]:
    return [_section(r) for r in await repo.list_sections(tx, store_id)]


async def all_sections(tx: Tx, stores: Sequence[Store]) -> list[Section]:
    return [s for store in stores for s in await list_sections(tx, store.id)]


async def preferences(tx: Tx, household_id: str) -> Prefs:
    return prefs_from_json(await repo.grocery_preferences(tx, household_id))


async def insert_line(tx: Tx, line: Line) -> Line:
    """``GroceryListStore.insertLine``: write a line as given (the recipe domain's
    grocery writes come through here, never through the table)."""
    return line_from_row(await repo.insert_line(tx, line_to_row(line)))


async def update_line(tx: Tx, line: Line) -> Line | None:
    row = await repo.update_line(tx, line_to_row(line))
    return None if row is None else line_from_row(row)


@dataclass(frozen=True, slots=True)
class Layout:
    """Stores and each store's sections, read once (``StoreLayout``)."""

    stores: Sequence[Store]
    sections_by_store: Mapping[str, Sequence[Section]]

    def store_name(self, store_id: str) -> str:
        return next((s.name for s in self.stores if s.id == store_id), "")

    def section_name(self, store_id: str, section_id: str) -> str:
        return next(
            (
                s.name
                for s in self.sections_by_store.get(store_id, ())
                if s.id == section_id
            ),
            "",
        )


async def read_layout(tx: Tx, household_id: str) -> Layout:
    stores = await list_stores(tx, household_id)
    return Layout(stores, {s.id: await list_sections(tx, s.id) for s in stores})


# ---- where a new line goes (sections)

_AISLES: tuple[tuple[tuple[str, ...], frozenset[str], tuple[str, ...]], ...] = (
    (
        ("produce", "fruit", "vegetable", "veg"),
        frozenset(
            [
                "apple",
                "avocado",
                "banana",
                "basil",
                "berry",
                "blueberry",
                "broccoli",
                "cabbage",
                "carrot",
                "celery",
                "cilantro",
                "cucumber",
                "garlic",
                "ginger",
                "grape",
                "kale",
                "leek",
                "lemon",
                "lettuce",
                "lime",
                "mango",
                "mushroom",
                "onion",
                "orange",
                "parsley",
                "peach",
                "pear",
                "pepper",
                "potato",
                "scallion",
                "spinach",
                "squash",
                "strawberry",
                "tomato",
                "zucchini",
            ]
        ),
        ("bell pepper", "green onion", "sweet potato"),
    ),
    (
        ("dairy", "egg"),
        frozenset(
            [
                "butter",
                "buttermilk",
                "cheddar",
                "cheese",
                "cream",
                "egg",
                "feta",
                "milk",
                "mozzarella",
                "parmesan",
                "yogurt",
            ]
        ),
        ("sour cream", "cream cheese", "heavy cream"),
    ),
    (
        ("meat", "seafood", "fish", "butcher", "deli"),
        frozenset(
            [
                "bacon",
                "beef",
                "chicken",
                "cod",
                "fish",
                "ham",
                "lamb",
                "pork",
                "salmon",
                "sausage",
                "shrimp",
                "steak",
                "tilapia",
                "tuna",
                "turkey",
            ]
        ),
        ("ground beef", "ground turkey"),
    ),
    (
        ("bakery", "bread"),
        frozenset(["bagel", "baguette", "bread", "bun", "croissant", "tortilla"]),
        (),
    ),
    (("frozen",), frozenset({"frozen"}), ("ice cream",)),
    (
        ("pantry", "dry", "baking", "canned"),
        frozenset(
            [
                "bean",
                "broth",
                "cereal",
                "chocolate",
                "cinnamon",
                "flour",
                "honey",
                "ketchup",
                "lentil",
                "mayonnaise",
                "mustard",
                "noodle",
                "nutmeg",
                "oat",
                "oil",
                "pasta",
                "quinoa",
                "rice",
                "salt",
                "sauce",
                "spice",
                "stock",
                "sugar",
                "syrup",
                "vanilla",
                "vinegar",
                "walnut",
                "yeast",
            ]
        ),
        (
            "almond butter",
            "baking powder",
            "baking soda",
            "black pepper",
            "brown sugar",
            "chocolate chip",
            "coconut milk",
            "olive oil",
            "peanut butter",
            "soy sauce",
            "tomato paste",
            "tomato sauce",
            "vanilla extract",
        ),
    ),
    (
        ("beverage", "drink"),
        frozenset(["coffee", "juice", "soda", "tea", "water", "wine", "beer"]),
        (),
    ),
)
type Aisle = tuple[tuple[str, ...], frozenset[str], tuple[str, ...]]
_NOT_LETTERS = re.compile(r"[^a-z]+")
_OES_CHES_SHES = re.compile(r"(oes|ches|shes)\Z")


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return f"{word[:-3]}y"
    if _OES_CHES_SHES.search(word):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _name_words(name: str) -> list[str]:
    return [
        _singular(w) for w in _NOT_LETTERS.split(foods.normalize_food_name(name)) if w
    ]


def _section_for_aisle(sections: Sequence[Section], aisle: Aisle) -> Section | None:
    return next(
        (s for s in sections if any(w in aisle[0] for w in _name_words(s.name))), None
    )


def _aisle_for_name(name: str) -> Aisle | None:
    """A known phrase wins, then "frozen", then the last known word."""
    words = _name_words(name)
    joined = f" {' '.join(words)} "
    best: tuple[Aisle, int] | None = None
    for aisle in _AISLES:
        for phrase in aisle[2]:
            key = f" {' '.join(_name_words(phrase))} "
            if key in joined and (best is None or len(key) > best[1]):
                best = (aisle, len(key))
    if best is not None:
        return best[0]
    if "frozen" in words:
        return next(a for a in _AISLES if "frozen" in a[1])
    for word in reversed(words):
        found = next((a for a in _AISLES if word in a[1]), None)
        if found is not None:
            return found
    return None


def _family_from_map(
    food_id: str | None, family_by_id: Mapping[str, str]
) -> str | None:
    if not food_id:
        return None
    return family_by_id.get(food_id, food_id)


def suggest_section(
    *,
    sections: Sequence[Section],
    lines: Sequence[Line],
    all_sections: Sequence[Section],
    kind: Kind,
    food_id: str | None,
    display_name: str,
    family_by_id: Mapping[str, str],
) -> Section | None:
    """``suggestGrocerySection``: where this food already sits here, a section of the
    same name it sits in elsewhere, a supply's Household, then the name's aisle.
    Hidden sections and Other are never suggested."""
    visible = [s for s in sections if not s.hidden and not s.is_other]
    if not visible:
        return None
    name = foods.normalize_food_name(display_name)
    family = _family_from_map(food_id, family_by_id)
    same = [
        line
        for line in lines
        if (
            _family_from_map(line.food_id, family_by_id) == family
            if food_id
            else foods.normalize_food_name(line.display_name) == name
        )
    ]
    for line in reversed(same):
        here = next((s for s in visible if s.id == line.section_id), None)
        if here is not None:
            return here
    for line in reversed(same):
        there = next(
            (s for s in all_sections if s.id == line.section_id and not s.is_other),
            None,
        )
        match = there and next(
            (
                s
                for s in visible
                if foods.normalize_food_name(s.name)
                == foods.normalize_food_name(there.name)
            ),
            None,
        )
        if match:
            return match
    if kind == "supply":
        return next((s for s in visible if "household" in _name_words(s.name)), None)
    aisle = _aisle_for_name(display_name)
    return _section_for_aisle(visible, aisle) if aisle else None


async def resolve_section_id(
    tx: Tx, store_id: str, section_id: str | None = None
) -> str:
    """``resolveGrocerySectionId``: the named section, else the store's Other."""
    sections = await list_sections(tx, store_id)
    if section_id:
        match = next((s for s in sections if s.id == section_id), None)
        if match is not None:
            return match.id
    other = next((s for s in sections if s.is_other), None)
    if other is None:
        raise KitchenInputError("Unknown section.")
    return other.id


def _family_by_id(listed: Sequence[Food]) -> dict[str, str]:
    return {f.id: foods.family_of(f) for f in listed}


async def place_line(
    tx: Tx,
    household_id: str,
    *,
    store_id: str,
    section_id: str | None,
    kind: Kind,
    food_id: str | None,
    display_name: str,
) -> str:
    """``placeGroceryLine``: the caller's section, else the suggested one, else
    Other."""
    if section_id:
        return await resolve_section_id(tx, store_id, section_id)
    stores = await list_stores(tx, household_id)
    every = await all_sections(tx, stores)
    listed = await foods.list_foods(FoodsStore(tx), household_id)
    suggested = suggest_section(
        sections=[s for s in every if s.store_id == store_id],
        all_sections=every,
        lines=await list_lines(tx, household_id),
        kind=kind,
        food_id=food_id,
        display_name=display_name,
        family_by_id=_family_by_id(listed),
    )
    return suggested.id if suggested else await resolve_section_id(tx, store_id)


# ---- which store and how much


def pick_store(
    *,
    usual_store_id: str | None,
    stores: Sequence[Store],
    lines: Sequence[Line],
    food_id: str | None,
    family_by_id: Mapping[str, str],
    prefs: Prefs,
) -> tuple[str, StoreReason]:
    """``pickGroceryStore`` with no store chosen."""
    ids = {s.id for s in stores}
    if usual_store_id and usual_store_id in ids:
        return usual_store_id, "usual"
    saved = prefs.default_store_id
    preferred = saved if saved and saved in ids else None
    if preferred and prefs.use_usual_store:
        return preferred, "preferred"
    if food_id:
        family = _family_from_map(food_id, family_by_id)
        for line in reversed(lines):
            if not line.food_id:
                continue
            if _family_from_map(line.food_id, family_by_id) != family:
                continue
            if line.store_id in ids:
                return line.store_id, "list"
    if preferred:
        return preferred, "preferred"
    if not stores:
        raise KitchenInputError("Add a store first.")
    return stores[0].id, "default"


def parse_amount(amount: float) -> float:
    if not (amount == amount and abs(amount) != float("inf")) or amount <= 0:
        raise KitchenInputError("Enter an amount greater than zero.")
    return amount


def pick_amount(
    *,
    amount: float | None,
    unit: str | None,
    usual: foods.UsualAmount | None,
    default_unit: str,
) -> tuple[float, str, AmountReason]:
    """``pickGroceryAmount``: the caller's amount, else the usual one, else 1."""
    if amount is not None:
        return parse_amount(amount), stored_food_unit(unit, default_unit), "chosen"
    given = canonical_unit_text(unit or "")
    if usual is not None and (not given or given == usual.unit):
        return usual.amount, usual.unit, "usual"
    return 1, given or placeholder_amount_unit(default_unit), "default"


# ---- adding a line


@dataclass(frozen=True, slots=True)
class Added:
    line: Line
    store_reason: StoreReason
    amount_reason: AmountReason
    already_on_list: bool


def _require_store(stores: Sequence[Store], store_id: str) -> Store:
    found = next((s for s in stores if s.id == store_id), None)
    if found is None:
        raise KitchenInputError("Unknown store.")
    return found


async def _line_source(
    tx: Tx, household_id: str, source: Source | None, fridge_item_id: str | None
) -> tuple[Source, str | None]:
    """``resolveGroceryLineSource``."""
    chosen: Source = source or "manual"
    item_id = js_trim(fridge_item_id) if fridge_item_id else ""
    if not item_id:
        return chosen, None
    if chosen in ("manual", "recipe", "plan"):
        raise KitchenInputError(
            "A fridge item can only be named for a restock or notice line."
        )
    if not any(i.id == item_id for i in await list_items(tx, household_id)):
        raise KitchenInputError("Unknown fridge item.")
    return chosen, item_id


async def _resolve_food(
    tx: Tx,
    household_id: str,
    *,
    kind: Kind,
    food_id: str | None,
    barcode: str | None,
    name: str,
    on_similar: Literal["ask", "create"],
    filled: list[str],
    check_numbers: bool = False,
) -> Food:
    """The catalog food an add names; ``filled`` collects a food Open Food Facts
    filled for a barcode (the caller tells the recipes once it has committed).
    ``check_numbers``: the add then checks the food's numbers, so a barcode's food is
    locked with what the check takes before the fill writes it."""
    store = FoodsStore(tx)
    try:
        if kind == "supply":
            food = (
                await foods.find_food_by_id(store, household_id, food_id)
                if food_id
                else await foods.find_or_create_manual_food(
                    store, household_id, "supply", name, on_similar=on_similar
                )
            )
            if food.kind != "supply":
                raise KitchenInputError("That catalog item is a food.")
            return food
        if food_id:
            food = await foods.find_food_by_id(store, household_id, food_id)
            if food.kind != "food":
                raise KitchenInputError("That catalog item is a supply.")
            return food
        if barcode:
            return await foods.find_or_create_food_by_barcode(
                store,
                household_id,
                barcode,
                filled=filled,
                checking_numbers=check_numbers,
            )
        return await foods.find_or_create_manual_food(
            store, household_id, "food", name, on_similar=on_similar
        )
    except foods.FoodsInputError as err:
        raise _foods_error(err) from err


async def add_line(
    actor: Actor,
    household_id: str,
    *,
    kind: Kind,
    store_id: str | None = None,
    section_id: str | None = None,
    amount: float | None = None,
    unit: str | None = None,
    name: str | None = None,
    barcode: str | None = None,
    food_id: str | None = None,
    on_similar: Literal["ask", "create"] = "create",
    reuse_listed: bool | None = None,
    source: Source | None = None,
    source_fridge_item_id: str | None = None,
    check_numbers: bool = False,
    macros: foods.MacroFields | None = None,
) -> Added:
    """``addGroceryFoodById`` / ``ByBarcode`` / ``ManualFood`` / ``Supply``: check
    the store and amount, find (or make) the food, then pick the store, amount and
    section and write the line. With ``reuse_listed`` (the tool's choice; restock
    lines' default) an unticked line of the food's family at that store is
    returned instead of a second one.

    ``check_numbers`` is for the person's add (the route and the tool): while
    ``strict-macros`` is on, or when ``macros`` come with it, the food ends with all
    four macros or the add is refused, and the whole add is one transaction (a
    refusal leaves no food, no number and no line), the recipes following once it
    has committed. Everything else that puts a food on the list (a restock, a notice,
    a recipe's missing items) leaves it off and adds as before."""
    prepare = partial(
        _add_line,
        actor,
        household_id,
        kind=kind,
        store_id=store_id,
        section_id=section_id,
        amount=amount,
        unit=unit,
        name=name,
        barcode=barcode,
        food_id=food_id,
        on_similar=on_similar,
        reuse_listed=reuse_listed,
        source=source,
        source_fridge_item_id=source_fridge_item_id,
    )
    if not check_numbers or (
        macros is None and not await foods.strict_macros_on(household_id)
    ):
        return await prepare()
    filled: list[str] = []
    try:
        async with run(actor):
            return await prepare(check_numbers=True, macros=macros, filled=filled)
    finally:
        await recipe_follow.after_food_write(actor, household_id, filled)


async def _add_line(
    actor: Actor,
    household_id: str,
    *,
    kind: Kind,
    store_id: str | None,
    section_id: str | None,
    amount: float | None,
    unit: str | None,
    name: str | None,
    barcode: str | None,
    food_id: str | None,
    on_similar: Literal["ask", "create"],
    reuse_listed: bool | None,
    source: Source | None,
    source_fridge_item_id: str | None,
    check_numbers: bool = False,
    macros: foods.MacroFields | None = None,
    filled: list[str] | None = None,
) -> Added:
    """``add_line``'s write. With ``check_numbers`` the caller holds the transaction and
    follows the recipes after it commits (through ``filled``)."""
    explicit = None if store_id is None else js_trim(store_id)
    has_amount = amount is not None
    follows_itself = filled is None
    filled = [] if filled is None else filled
    async with run(actor) as tx:
        stores = await list_stores(tx, household_id)
        if explicit is not None:
            _require_store(stores, explicit)
            await resolve_section_id(tx, explicit, section_id)
        elif not stores:
            raise KitchenInputError("Add a store first.")
        if kind == "food" and has_amount:
            parse_amount(float(amount))  # pyright: ignore[reportArgumentType]
        line_source = await _line_source(
            tx, household_id, source, source_fridge_item_id
        )
        if kind == "supply":
            if has_amount:
                if not js_trim(unit or ""):
                    raise KitchenInputError("Enter a unit.")
                parse_amount(float(amount))  # pyright: ignore[reportArgumentType]
            elif not js_trim(unit or ""):
                store = FoodsStore(tx)
                existing = (
                    await foods.get_food(store, household_id, food_id)
                    if food_id
                    else await foods.find_manual_food(
                        store, household_id, "supply", name or ""
                    )
                )
                if existing is None:
                    raise KitchenInputError("Enter a unit.")
        food = await _resolve_food(
            tx,
            household_id,
            kind=kind,
            food_id=food_id,
            barcode=barcode,
            name=name or "",
            on_similar=on_similar,
            filled=filled,
            check_numbers=check_numbers,
        )
        if check_numbers:
            food = await foods.require_numbers(
                FoodsStore(tx), household_id, food, macros
            )
    # The food is committed: what Open Food Facts filled moves the recipes that read it.
    if follows_itself:
        await recipe_follow.after_food_write(actor, household_id, filled)
    async with run(actor) as tx:
        store_reason: StoreReason
        if explicit is not None and has_amount:
            chosen_store, store_reason = explicit, "chosen"
            got, got_unit, amount_reason = pick_amount(
                amount=amount, unit=unit, usual=None, default_unit=food.default_unit
            )
        else:
            stores = await list_stores(tx, household_id)
            lines = await list_lines(tx, household_id)
            listed = await foods.list_foods(FoodsStore(tx), household_id)
            eff = (
                await foods.effective_foods_by_ids(
                    FoodsStore(tx), household_id, [food.id]
                )
            )[food.id]
            if explicit is not None:
                chosen_store, store_reason = explicit, "chosen"
            else:
                chosen_store, store_reason = pick_store(
                    usual_store_id=eff.food.usual_store_id,
                    stores=stores,
                    lines=lines,
                    food_id=food.id,
                    family_by_id=_family_by_id(listed),
                    prefs=await preferences(tx, household_id),
                )
                _require_store(stores, chosen_store)
            await resolve_section_id(tx, chosen_store, section_id)
            usual = eff.food.usual_amount
            got, got_unit, amount_reason = pick_amount(
                amount=amount,
                unit=unit,
                usual=usual,
                default_unit=food.default_unit,
            )
            if kind == "supply":
                given = canonical_unit_text(unit or "")
                usual_gives_unit = usual is not None and (
                    not given or given == usual.unit
                )
                if not has_amount and not usual_gives_unit and given == "":
                    raise KitchenInputError("Enter a unit.")
        line, existed = await _insert_from_food(
            tx,
            household_id,
            store_id=chosen_store,
            section_id=section_id,
            amount=got,
            unit=got_unit,
            food=food,
            source=line_source[0],
            source_fridge_item_id=line_source[1],
            reuse_listed=reuse_listed
            if reuse_listed is not None
            else line_source[0] == "restock",
        )
    return Added(line, store_reason, amount_reason, existed)


def grocery_family_of(food: Food, catalog: Sequence[Food]) -> tuple[str, list[str]]:
    """``groceryFamilyOf``: the family id and every catalog food in it."""
    family = foods.family_of(food)
    ids = [f.id for f in catalog if foods.family_of(f) == family]
    if food.id not in ids:
        ids.append(food.id)
    return family, ids


async def _insert_from_food(
    tx: Tx,
    household_id: str,
    *,
    store_id: str,
    section_id: str | None,
    amount: float,
    unit: str,
    food: Food,
    source: Source,
    source_fridge_item_id: str | None,
    reuse_listed: bool,
) -> tuple[Line, bool]:
    # The food's key-share lock first, then the store's (the lock order in
    # ``repo.lock_places``): a food merged away since it was read is refused as
    # unknown, as an add made after the merge is.
    if not (await lock_food_refs_of(tx, household_id, [food.id])).get(food.id):
        raise KitchenInputError("Unknown food.")
    # The store's key-share lock, where the insert's foreign key would take it (the
    # lock order in ``repo.lock_places``): a store deleted since it was read is
    # refused as one already gone, not with the foreign key's error.
    if store_id not in await repo.lock_stores(
        tx, household_id, {store_id: "key share"}
    ):
        raise KitchenInputError("Unknown store.")
    placed = await place_line(
        tx,
        household_id,
        store_id=store_id,
        section_id=section_id,
        kind=food.kind,
        food_id=food.id,
        display_name=food.name,
    )
    # The section's key-share lock, after the store's: one deleted since the
    # layout was read (a ``set_store_sections`` removal) is refused as gone, not
    # with the foreign key's error.
    if not await hold_section(tx, household_id, placed):
        raise KitchenInputError("Unknown section.")
    line = Line(
        id=new_id(),
        household_id=household_id,
        store_id=store_id,
        section_id=placed,
        kind=food.kind,
        display_name=food.name,
        amount=amount,
        unit=unit,
        food_id=food.id,
        checked=False,
        source=source,
        source_fridge_item_id=source_fridge_item_id,
        note=None,
    )
    if not reuse_listed:
        return line_from_row(await repo.insert_line(tx, line_to_row(line))), False
    catalog = await foods.list_foods(FoodsStore(tx), household_id)
    family, ids = grocery_family_of(food, catalog)
    row, existed = await repo.insert_line_unless_listed(
        tx, line_to_row(line), family, ids
    )
    return line_from_row(row), existed


# ---- what a line already has and who it is a risk for


@dataclass(frozen=True, slots=True)
class AllergenMember:
    display_name: str
    user_id: str | None
    allergens: Sequence[tuple[str, str | None]]  # (code, other label)


async def allergen_members(tx: Tx, household_id: str) -> list[AllergenMember]:
    """``householdAllergenMembers``: each member, by name, with their allergens."""
    out: list[AllergenMember] = []
    for member in await rules_repo.list_members(tx, household_id):
        user_id = str(member["user_id"])
        rows = await rules_repo.list_allergens(tx, household_id, user_id)
        out.append(
            AllergenMember(
                str(member["display_name"]),
                user_id,
                [
                    (
                        str(r["allergen"])
                        if str(r["allergen"]) in NAMED_ALLERGENS
                        or str(r["allergen"]) == ALLERGEN_OTHER
                        else ALLERGEN_OTHER,
                        js_trim(r["other_label"])
                        if isinstance(r["other_label"], str)
                        and js_trim(r["other_label"])
                        else None,
                    )
                    for r in rows
                ],
            )
        )
    return out


def _hits_food(code: str, label: str | None, hay: set[str], display_name: str) -> bool:
    if code != "other":
        return code in hay
    needle = js_trim(label).lower() if label else ""
    return "other" in hay or (bool(needle) and needle in display_name.lower())


def _needles(code: str, other_label: str | None) -> list[str]:
    if code == "other":
        return [other_label.lower()] if other_label else []
    return [code.replace("_", " "), ALLERGEN_LABELS[code].lower()]


type AllergenMatch = tuple[list[AllergenMember], list[str]] | Literal["unknown"]


def match_allergens(
    display_name: str,
    members: Sequence[AllergenMember],
    food_allergens: Sequence[str] | None,
) -> AllergenMatch | None:
    """``matchGroceryAllergens``: catalogued foods by their codes, the rest by name."""
    if food_allergens is not None:
        hay = {js_trim(c).lower() for c in food_allergens}
        hit: list[AllergenMember] = []
        labels: dict[str, None] = {}
        for member in members:
            matched = [
                (code, label)
                for code, label in member.allergens
                if _hits_food(code, label, hay, display_name)
            ]
            if not matched:
                continue
            hit.append(member)
            for code, label in matched:
                labels[
                    (label or "allergen")
                    if code == "other"
                    else ALLERGEN_LABELS[code].lower()
                ] = None
        return (hit, list(labels)) if hit else None
    haystack = display_name.lower()
    hit = []
    labels = {}
    for member in members:
        if not any(
            n and n in haystack
            for code, label in member.allergens
            for n in _needles(code, label)
        ):
            continue
        hit.append(member)
        for code, label in member.allergens:
            for n in _needles(code, label):
                if n and n in haystack:
                    labels[n] = None
    if not hit:
        return "unknown" if any(m.allergens for m in members) else None
    return hit, list(labels)


def _allergen_notice(
    line_id: str, match: tuple[list[AllergenMember], list[str]]
) -> Notice:
    return Notice(
        code="grocery.allergen",
        subject_kind="grocery_line",
        subject_id=line_id,
        params={"allergens": match[1]},
        related=[
            Related("member", m.user_id or m.display_name, m.display_name)
            for m in match[0]
        ],
    )


def allergen_notices(
    line_id: str,
    display_name: str,
    members: Sequence[AllergenMember],
    food_allergens: Sequence[str] | None,
) -> list[Notice]:
    match = match_allergens(display_name, members, food_allergens)
    if match is None or match == "unknown":
        return []
    return [_allergen_notice(line_id, match)]


def allergen_warning(
    display_name: str,
    members: Sequence[AllergenMember],
    food_allergens: Sequence[str] | None,
) -> str | None:
    """``groceryAllergenWarning``'s text."""
    match = match_allergens(display_name, members, food_allergens)
    if match is None:
        return None
    if match == "unknown":
        return UNKNOWN_ALLERGEN_TEXT
    return notice_sentence(_allergen_notice("", match))


def _factors(eff: EffectiveFood | None) -> Factors | None:
    if eff is None:
        return None
    return Factors(
        eff.food.grams_per_each,
        eff.food.grams_per_ml,
        per_serving=eff.food.quick_logged,
    )


def _family_id(food_id: str, by_id: Mapping[str, EffectiveFood]) -> str:
    eff = by_id.get(food_id)
    return (eff.food.generic_food_id if eff else None) or food_id


def _convert_to_unit(amount: float, unit: str, to: str) -> float | None:
    if unit == to:
        return amount
    if not is_quantity_unit(unit) or not is_quantity_unit(to):
        return None
    try:
        return convert_quantity(amount, unit, to)
    except ValueError:
        return None


def amount_in_unit(
    amount: float,
    unit: str,
    to: str,
    row_food: EffectiveFood | None,
    need_food: EffectiveFood | None,
) -> float | None:
    """``amountInUnit``: within a dimension, else through grams with the row's
    factors first; a missing factor is None."""
    same = _convert_to_unit(amount, unit, to)
    if same is not None:
        return same
    return shared_amount(amount, unit, to, _factors(row_food), _factors(need_food))


def already_have_text(
    amount: float,
    unit: str,
    food_id: str | None,
    stock: Sequence[Item],
    by_id: Mapping[str, EffectiveFood],
) -> str | None:
    """``alreadyHaveTag`` as the grocery tools word it."""
    if not food_id:
        return None
    family = _family_id(food_id, by_id)
    matches = [i for i in stock if i.food_id and _family_id(i.food_id, by_id) == family]
    if not matches:
        return None
    need_food = by_id.get(food_id)
    have = 0.0
    converted = 0
    for row in matches:
        got = amount_in_unit(
            row.amount,
            row.unit,
            unit,
            by_id.get(row.food_id) if row.food_id else None,
            need_food,
        )
        if got is None:
            continue
        have += got
        converted += 1
    if converted == 0:
        return None
    have = round_amount(have)
    wanted = round_amount(amount)
    if have >= wanted:
        return "already have"
    if have <= 0:
        return None
    return (
        f"already have: have {js(have)} {unit}, need {js(round_amount(wanted - have))} "
        f"{unit}"
    )


def related_tags(wire: Sequence[Mapping[str, Any]]) -> str:
    """``noticeRelatedTags``: each related id once, labelled by its input."""
    seen: set[str] = set()
    out: list[str] = []
    for notice in wire:
        for rel in notice["related"]:
            if rel["id"] in seen:
                continue
            seen.add(rel["id"])
            out.append(id_tag(rel["id"], _KIND_INPUT.get(rel["kind"], "id")))
    return "".join(out)


@dataclass(frozen=True, slots=True)
class Extras:
    already_have: str | None
    allergen_text: str | None
    notices: list[Notice]


async def line_extras(tx: Tx, household_id: str, line: Line) -> Extras:
    """``groceryLineExtras``: already-have against the fridge, and allergens."""
    items = await list_items(tx, household_id)
    members = await allergen_members(tx, household_id)
    by_id = await foods.effective_foods_by_ids(
        FoodsStore(tx), household_id, [line.food_id, *(i.food_id for i in items)]
    )
    eff = by_id.get(line.food_id) if line.food_id else None
    allergens = eff.food.allergens if eff else None
    return Extras(
        already_have_text(line.amount, line.unit, line.food_id, items, by_id),
        allergen_warning(line.display_name, members, allergens),
        allergen_notices(line.id, line.display_name, members, allergens),
    )


_STORE_NOTES: dict[str, str] = {
    "usual": "usual store",
    "list": "already on the list there",
    "preferred": "default store",
    "default": "first store",
}
_AMOUNT_NOTES: dict[str, str] = {"usual": "usual amount", "default": "default amount"}


async def add_line_answer(
    actor: Actor, household_id: str, added: Added, store_id_given: bool
) -> tuple[str, Json]:
    """``add_grocery_line``'s text and structured answer."""
    line = added.line
    async with run(actor) as tx:
        stores = await list_stores(tx, household_id)
        extras = await line_extras(tx, household_id, line)
    store_name = next((s.name for s in stores if s.id == line.store_id), line.store_id)
    notes = [
        *([_STORE_NOTES[added.store_reason]] if added.store_reason != "chosen" else []),
        *(
            [_AMOUNT_NOTES[added.amount_reason]]
            if added.amount_reason != "chosen"
            else []
        ),
    ]
    pick_note = f" ({', '.join(notes)})" if notes else ""
    bits = [
        f"{line.display_name} was already on the list at {store_name} "
        f"({js(line.amount)} {line.unit}); nothing added"
        if added.already_on_list
        else f"Added {line.display_name} {js(line.amount)} {line.unit} at "
        f"{store_name}{pick_note}"
    ]
    if extras.already_have:
        bits.append(extras.already_have)
    if extras.allergen_text:
        bits.append(extras.allergen_text)
    wire = [notice_to_wire(n) for n in extras.notices]
    text = (
        ". ".join(bits)
        + id_tag(line.id)
        + ("" if store_id_given else id_tag(line.store_id, "store_id"))
        + related_tags(wire)
    )
    return text, js_json(
        {
            "status": "ok",
            "similar_foods": [],
            "already_on_list": added.already_on_list,
            "id": line.id,
            "display_name": line.display_name,
            "already_have": extras.already_have,
            "store_id": line.store_id,
            "amount": line.amount,
            "unit": line.unit,
            "notices": wire,
        }
    )


# ---- reading the list


def restock_notices(
    lines: Sequence[Line], items: Sequence[Item], today: str
) -> list[Notice]:
    """``groceryRestockNotices``: each unticked restock line, with the fridge item
    that ran out when it still exists."""
    by_id = {i.id: i for i in items}
    out: list[Notice] = []
    for line in lines:
        if line.checked or line.source != "restock":
            continue
        item = by_id.get(line.source_fridge_item_id or "")
        params: Json = {"name": line.display_name}
        related: list[Related] = []
        if item is not None:
            params["itemName"] = item.display_name
            params["expiresOn"] = item.expires_on or ""
            if item.expires_on:
                params["daysLeft"] = days_until_expiry(today, item.expires_on)
            related.append(Related("fridge_item", item.id, item.display_name))
        out.append(
            Notice(
                code="grocery.restocked",
                subject_kind="grocery_line",
                subject_id=line.id,
                params=params,
                related=related,
            )
        )
    return out


def is_usual_line(
    line_food_id: str | None,
    effective_product_id: str | None,
    food: Food | None,
    generic: Food | None,
) -> bool:
    """``isUsualGroceryLine``."""
    live = food if food is not None and not food.archived_at else None
    plain = (
        (generic if generic is not None and not generic.archived_at else None)
        if live is not None and live.generic_food_id
        else live
    )
    if (
        live is not None
        and not live.generic_food_id
        and live.usual_added_at is not None
    ):
        return True
    usual = plain.usual_product_id if plain is not None else None
    return usual is not None and (
        line_food_id == usual or effective_product_id == usual
    )


async def list_grocery(actor: Actor, household_id: str) -> tuple[str, Json]:
    """``list_grocery_lines``: each store's sections with their lines."""
    today = await household_today(actor, household_id)
    async with run(actor) as tx:
        stores = await list_stores(tx, household_id)
        sections = await all_sections(tx, stores)
        lines = await list_lines(tx, household_id)
        items = await list_items(tx, household_id)
        store = FoodsStore(tx)
        by_id = await foods.effective_foods_by_ids(
            store,
            household_id,
            [*(line.food_id for line in lines), *(i.food_id for i in items)],
        )
        generics = await foods.foods_by_ids(
            store,
            household_id,
            [
                (
                    by_id[line.food_id].food.generic_food_id
                    if line.food_id in by_id
                    else None
                )
                if line.food_id
                else None
                for line in lines
            ],
        )
        members = await allergen_members(tx, household_id)
        dismissed = dismissed_key_set(await list_for_household(tx, household_id))
    restock_by_line = {
        n.subject_id: n
        for n in restock_notices(lines, items, today)
        if key_string(DismissalKey(n.code, n.subject_kind, n.subject_id))
        not in dismissed
    }
    store_names = {s.id: s.name for s in stores}

    def payload(line: Line) -> Json:
        eff = by_id.get(line.food_id) if line.food_id else None
        restock = restock_by_line.get(line.id)
        notices = wire_list(
            [
                *allergen_notices(
                    line.id,
                    line.display_name,
                    members,
                    eff.food.allergens if eff else None,
                ),
                *([restock] if restock else []),
            ]
        )
        generic = (
            generics.get(eff.food.generic_food_id)
            if eff and eff.food.generic_food_id
            else None
        )
        return {
            "id": line.id,
            "store_id": line.store_id,
            "section_id": line.section_id,
            "display_name": line.display_name,
            "amount": line.amount,
            "unit": line.unit,
            "checked": line.checked,
            "source": line.source,
            "source_fridge_item_id": line.source_fridge_item_id,
            "note": line.note,
            "already_have": already_have_text(
                line.amount, line.unit, line.food_id, items, by_id
            ),
            "store": store_names.get(line.store_id, ""),
            "product_name": eff.product.name if eff and eff.product else None,
            "usual": is_usual_line(
                line.food_id,
                eff.product.id if eff and eff.product else None,
                eff.food if eff else None,
                generic,
            ),
            "product": {"food_id": eff.product.id, "name": eff.product.name}
            if eff and eff.product
            else None,
            "notices": notices,
        }

    out: Json = {
        "stores": [
            {
                "id": s.id,
                "name": s.name,
                "sections": [
                    section
                    for section in (
                        {
                            "id": sec.id,
                            "name": sec.name,
                            "lines": [
                                payload(line)
                                for line in lines
                                if line.section_id == sec.id
                            ],
                        }
                        for sec in sections
                        if sec.store_id == s.id
                    )
                    if section["lines"]
                ],
            }
            for s in stores
        ]
    }
    store_rows: list[Json] = out["stores"]
    count = sum(len(sec["lines"]) for s in store_rows for sec in s["sections"])
    if count == 0:
        text = "\n".join(
            [
                "Grocery list is empty.",
                *(f"## {s['name']}{id_tag(s['id'], 'store_id')}" for s in store_rows),
            ]
        )
    else:
        text = "\n".join(
            row
            for s in store_rows
            for row in [
                f"## {s['name']}{id_tag(s['id'], 'store_id')}",
                *(
                    r
                    for sec in s["sections"]
                    for r in [
                        f"### {sec['name']}{id_tag(sec['id'], 'section_id')}",
                        *(_describe_line(line) for line in sec["lines"]),
                    ]
                ),
            ]
        )
    return text, js_json(out)


def _describe_line(line: Json) -> str:
    tag = f" [{line['already_have']}]" if line["already_have"] else ""
    block = "".join(
        f" — {n['message']}"
        for n in line["notices"]
        if n["severity"] == "block" or n["code"] == "grocery.restocked"
    )
    note = js_trim(line["note"]) if line["note"] else ""
    text = (
        f"{line['display_name']} · {note}"
        if note
        else f"{line['display_name']} {js(line['amount'])} {line['unit']}"
    )
    checked = " [checked]" if line["checked"] else ""
    return f"{text}{checked}{tag}{block}{id_tag(line['id'])}{related_tags(line['notices'])}"


# ---- ticking, deleting and clearing


async def check_line(
    actor: Actor, household_id: str, line_id: str, checked: bool
) -> Line | None:
    """``checkGroceryLine``: tick a line off or back on. Ticking a food's line off
    stamps its usual's restock day; a failed stamp never undoes the tick."""
    today = await household_today(actor, household_id) if checked else ""
    async with run(actor) as tx:
        await repo.lock_lines(tx, household_id, [line_id])
        current = next(
            (line for line in await list_lines(tx, household_id) if line.id == line_id),
            None,
        )
        if current is None:
            return None
        updated = await update_line(tx, replace(current, checked=checked))
    if checked and current.food_id:
        await _stamp_restocked(actor, household_id, current.food_id, today)
    return updated


async def _stamp_restocked(
    actor: Actor, household_id: str, food_id: str, today: str
) -> None:
    try:
        async with run(actor) as tx:
            await foods.mark_usual_restocked(
                FoodsStore(tx), household_id, food_id, today
            )
    except Exception as err:
        log.error("[restock] stamp failed: %s", err)


async def delete_line_as_agent(caller: ToolCaller, line_id: str) -> object:
    """``delete_grocery_line`` behind the guard."""

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[bool]:
        tx = rec.tx
        line = next(
            (x for x in await list_lines(tx, household_id) if x.id == line_id), None
        )
        report = await rec.capture_cascade("grocery_lines", [{"id": line_id}])
        await capture_dismissals(
            rec, household_id, dismissed_on("grocery_line", [line_id])
        )
        deleted = await repo.delete_line(tx, household_id, line_id)
        return DestructiveWrite(
            deleted,
            f"Deleted grocery line {line.display_name if line else line_id}"
            f"{uncaptured_note(report.uncaptured)}",
            changed=deleted,
        )

    done = await run_destructive(caller, "delete_grocery_line", write)
    if isinstance(done, Refused):
        return done.result
    return with_undo(
        f"Deleted grocery line {line_id}."
        if done.value
        else f"No grocery line found with id {line_id}.",
        done.undo,
    )


def _plural(count: int, one: str, many: str) -> str:
    return one if count == 1 else many


async def clear_checked_as_agent(caller: ToolCaller) -> object:
    """``clear_checked_grocery_lines`` behind the guard."""

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[int]:
        tx = rec.tx
        checked = [x for x in await list_lines(tx, household_id) if x.checked]
        await repo.lock_lines(tx, household_id, [x.id for x in checked])
        # Again after the locks: a line unticked meanwhile stays.
        checked = [x for x in await list_lines(tx, household_id) if x.checked]
        report = await rec.capture_cascade(
            "grocery_lines", [{"id": x.id} for x in checked]
        )
        await capture_dismissals(
            rec, household_id, dismissed_on("grocery_line", [x.id for x in checked])
        )
        removed = 0
        for x in checked:
            if await repo.delete_line(tx, household_id, x.id):
                removed += 1
        return DestructiveWrite(
            removed,
            f"Cleared {removed} checked grocery line{_plural(removed, '', 's')}"
            f"{uncaptured_note(report.uncaptured)}",
            changed=removed > 0,
        )

    done = await run_destructive(caller, "clear_checked_grocery_lines", write)
    if isinstance(done, Refused):
        return done.result
    removed = done.value
    return with_undo(
        f"Cleared {removed} checked line{_plural(removed, '', 's')}.", done.undo
    )


def grocery_count(count: int) -> str:
    """``groceryCount``."""
    return f"{count} {_plural(count, 'line', 'lines')}"


def lines_to_clear(
    lines: Sequence[Line], stores: Sequence[Store], store_id: str | None
) -> list[Line]:
    """``linesToClear``: every line, or one store's."""
    if store_id is None:
        return list(lines)
    if not any(s.id == store_id for s in stores):
        raise KitchenInputError("Unknown store.")
    return [x for x in lines if x.store_id == store_id]


async def clear_list_as_agent(
    caller: ToolCaller, store_id: str | None
) -> object | tuple[str, Json]:
    """``clear_grocery_list`` behind the guard."""

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Json]:
        tx = rec.tx
        stores = await list_stores(tx, household_id)
        store = (
            next((s for s in stores if s.id == store_id), None) if store_id else None
        )
        target = lines_to_clear(await list_lines(tx, household_id), stores, store_id)
        await repo.lock_lines(tx, household_id, [x.id for x in target])
        report = await rec.capture_cascade(
            "grocery_lines", [{"id": x.id} for x in target]
        )
        await capture_dismissals(
            rec, household_id, dismissed_on("grocery_line", [x.id for x in target])
        )
        removed = checked = 0
        for x in target:
            if await repo.delete_line(tx, household_id, x.id):
                removed += 1
                if x.checked:
                    checked += 1
        value = {
            "removed": removed,
            "checked": checked,
            "unchecked": removed - checked,
            "store_id": store.id if store else None,
            "store": store.name if store else None,
        }
        return DestructiveWrite(
            value,
            f"Cleared {grocery_count(removed)} from "
            f"{store.name if store else 'the grocery list'}"
            f"{uncaptured_note(report.uncaptured)}",
            changed=removed > 0,
        )

    done = await run_destructive(caller, "clear_grocery_list", write)
    if isinstance(done, Refused):
        return done.result
    value = done.value
    source = value["store"] or "the grocery list"
    text = (
        f"{'The grocery list' if source == 'the grocery list' else source} has no "
        "lines; nothing to clear."
        if value["removed"] == 0
        else f"Cleared {grocery_count(value['removed'])} from {source} "
        f"({value['checked']} ticked, {value['unchecked']} not)."
    )
    return with_undo(text, done.undo), value


async def delete_lines_as_agent(
    caller: ToolCaller, ids: Sequence[str]
) -> object | tuple[str, Json]:
    """``delete_grocery_lines`` behind the guard: all of them or none."""
    unique = list(dict.fromkeys(ids))

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Json]:
        tx = rec.tx
        by_id = {x.id: x for x in await list_lines(tx, household_id)}
        missing = [i for i in unique if i not in by_id]
        if missing:
            raise KitchenInputError(
                f"No grocery line found with id {', '.join(missing)}. "
                "Nothing was changed."
            )
        lines = [by_id[i] for i in unique]
        await repo.lock_lines(tx, household_id, unique)
        report = await rec.capture_cascade("grocery_lines", [{"id": i} for i in unique])
        await capture_dismissals(
            rec, household_id, dismissed_on("grocery_line", unique)
        )
        for x in lines:
            if not await repo.delete_line(tx, household_id, x.id):
                raise KitchenInputError(
                    f"Grocery line {x.display_name} changed while it was being "
                    "removed. Nothing was changed; try again."
                )
        names = ", ".join(x.display_name for x in lines)
        return DestructiveWrite(
            {
                "deleted": [
                    {
                        "id": x.id,
                        "display_name": x.display_name,
                        "amount": x.amount,
                        "unit": x.unit,
                    }
                    for x in lines
                ]
            },
            f"Deleted {_line_count(len(lines))}: {names}"
            f"{uncaptured_note(report.uncaptured)}",
            changed=bool(lines),
        )

    done = await run_destructive(caller, "delete_grocery_lines", write)
    if isinstance(done, Refused):
        return done.result
    value = done.value
    names = ", ".join(row["display_name"] for row in value["deleted"])
    return (
        with_undo(f"Deleted {_line_count(len(value['deleted']))}: {names}.", done.undo),
        value,
    )


def _line_count(count: int) -> str:
    return f"{count} grocery {_plural(count, 'line', 'lines')}"


# ---- moving and editing lines (``grocery-lines.ts``)


def same_name(a: str, b: str) -> bool:
    return js_trim(a).lower() == js_trim(b).lower()


def find_section(sections: Sequence[Section], ref: str) -> Section | None:
    """A section by id, else by name in any case."""
    trimmed = js_trim(ref)
    return next((s for s in sections if s.id == trimmed), None) or next(
        (s for s in sections if same_name(s.name, trimmed)), None
    )


def destination_section_id(
    from_sections: Sequence[Section], to_sections: Sequence[Section], section_id: str
) -> str:
    """``destinationSectionId``: the same-named section there, else its Other."""
    source = next((s for s in from_sections if s.id == section_id), None)
    named = (
        next((s for s in to_sections if same_name(s.name, source.name)), None)
        if source
        else None
    )
    target = named or next((s for s in to_sections if s.is_other), None)
    if target is None:
        raise KitchenInputError("That store has no sections.")
    return target.id


def place_existing(
    layout: Layout, line: Line, store_id: str | None, section: str | None
) -> tuple[str, str]:
    """``placeLine``: where ``line`` goes."""
    target_store = store_id if store_id is not None else line.store_id
    if not any(s.id == target_store for s in layout.stores):
        raise KitchenInputError("Unknown store.")
    to = layout.sections_by_store.get(target_store, ())
    source = layout.sections_by_store.get(line.store_id, ())
    wanted = js_trim(section) if section is not None else ""
    if wanted:
        found = find_section(to, wanted)
        if found is None:
            have = ", ".join(s.name for s in to)
            name = next(
                (s.name for s in layout.stores if s.id == target_store), "the store"
            )
            raise KitchenInputError(
                f'{name} has no section "{wanted}". Its sections: {have or "none"}.'
            )
        return target_store, found.id
    if target_store == line.store_id:
        return target_store, line.section_id
    return target_store, destination_section_id(source, to, line.section_id)


@dataclass(frozen=True, slots=True)
class MovePlan:
    moves: list[tuple[Line, str, str]]
    unchanged: list[Line]
    not_found: list[str]


def plan_moves(
    lines: Sequence[Line],
    layout: Layout,
    line_ids: Sequence[str],
    store_id: str | None,
    section: str | None,
) -> MovePlan:
    """``planLineMoves``."""
    if not store_id and not js_trim(section or ""):
        raise KitchenInputError(
            "Say where to move the lines: a store, a section, or both."
        )
    by_id = {x.id: x for x in lines}
    plan = MovePlan([], [], [])
    for line_id in dict.fromkeys(line_ids):
        line = by_id.get(line_id)
        if line is None:
            plan.not_found.append(line_id)
            continue
        to_store, to_section = place_existing(layout, line, store_id, section)
        if to_store == line.store_id and to_section == line.section_id:
            plan.unchanged.append(line)
        else:
            plan.moves.append((line, to_store, to_section))
    return plan


async def move_lines_as_agent(
    caller: ToolCaller,
    line_ids: Sequence[str],
    store_id: str | None,
    section: str | None,
) -> object | tuple[str, Json]:
    """``move_grocery_lines`` behind the guard."""

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Json]:
        tx = rec.tx
        layout = await read_layout(tx, household_id)
        plan = plan_moves(
            await list_lines(tx, household_id), layout, line_ids, store_id, section
        )
        # The lines, then everything read again and planned afresh, so a line ticked
        # or edited meanwhile is moved as it is now, not written back as it was.
        # The store a line goes into takes its key-share lock at the update, as
        # TS's does; an earlier store lock would cross a store reorder.
        await repo.lock_lines(
            tx,
            household_id,
            [x.id for x, _s, _c in plan.moves] + [x.id for x in plan.unchanged],
        )
        layout = await read_layout(tx, household_id)
        plan = plan_moves(
            await list_lines(tx, household_id), layout, line_ids, store_id, section
        )
        await rec.capture_by_ids(
            "grocery_lines", [line.id for line, _s, _c in plan.moves], "updated"
        )
        moved: list[Line] = []
        for line, to_store, to_section in plan.moves:
            updated = await update_line(
                tx, replace(line, store_id=to_store, section_id=to_section)
            )
            if updated is None:
                raise KitchenInputError("The list changed. Try again.")
            moved.append(updated)
        value: Json = {
            "moved": [
                {
                    "id": x.id,
                    "display_name": x.display_name,
                    "store_id": x.store_id,
                    "store": layout.store_name(x.store_id),
                    "section_id": x.section_id,
                    "section": layout.section_name(x.store_id, x.section_id),
                }
                for x in moved
            ],
            "unchanged": [x.id for x in plan.unchanged],
            "not_found": plan.not_found,
        }
        moved_rows: list[Json] = value["moved"]
        stores = list(dict.fromkeys(row["store"] for row in moved_rows))
        sections = list(dict.fromkeys(row["section"] for row in moved_rows))
        where = ", ".join(stores) + (f" ({sections[0]})" if len(sections) == 1 else "")
        return DestructiveWrite(
            value, f"Moved {grocery_count(len(moved))} to {where}", changed=bool(moved)
        )

    done = await run_destructive(caller, "move_grocery_lines", write)
    if isinstance(done, Refused):
        return done.result
    value = done.value
    places: dict[str, str] = {}
    for row in value["moved"]:
        places[row["section_id"]] = (
            f"{row['store']} ({row['section']})"
            f"{id_tag(row['section_id'], 'section_id')}"
            f"{'' if store_id else id_tag(row['store_id'], 'store_id')}"
        )
    said = [
        f"Moved {grocery_count(len(value['moved']))}: {', '.join(places.values())}."
        if value["moved"]
        else "No lines moved.",
        f"{grocery_count(len(value['unchanged']))} already there."
        if value["unchanged"]
        else "",
        f"Not found: {', '.join(value['not_found'])}." if value["not_found"] else "",
    ]
    return with_undo(" ".join(s for s in said if s), done.undo), value


UNSET: Any = object()


def plan_edit(
    line: Line,
    layout: Layout,
    *,
    amount: float | None,
    unit: str | None,
    note: Any,
    store_id: str | None,
    section: str | None,
) -> Line:
    """``planLineEdit``: the line after the edit (equal to it when nothing
    changes). ``note`` is ``UNSET`` when left out, ``None`` to remove it."""
    if (
        amount is None
        and unit is None
        and note is UNSET
        and store_id is None
        and section is None
    ):
        raise KitchenInputError(
            "Nothing to change: pass an amount, unit, note, store or section."
        )
    after = line
    if store_id is not None or section is not None:
        to_store, to_section = place_existing(layout, line, store_id, section)
        after = replace(after, store_id=to_store, section_id=to_section)
    if amount is not None:
        if not (amount == amount and abs(amount) != float("inf")) or amount <= 0:
            raise KitchenInputError("Enter an amount greater than zero.")
        after = replace(after, amount=amount)
    if unit is not None:
        canonical = canonical_unit_text(unit)
        if not canonical:
            raise KitchenInputError("Enter a unit.")
        after = replace(after, unit=canonical)
    if note is not UNSET:
        text = "" if note is None else js_trim(str(note))
        after = replace(after, note=text or None)
    return after


def _edit_changes(before: Line, after: Line) -> bool:
    return (
        before.store_id != after.store_id
        or before.section_id != after.section_id
        or before.amount != after.amount
        or before.unit != after.unit
        or before.note != after.note
    )


def _wire_line(line: Line, layout: Layout) -> Json:
    return {
        "id": line.id,
        "display_name": line.display_name,
        "amount": line.amount,
        "unit": line.unit,
        "note": line.note,
        "checked": line.checked,
        "store_id": line.store_id,
        "store": layout.store_name(line.store_id),
        "section_id": line.section_id,
        "section": layout.section_name(line.store_id, line.section_id),
    }


async def update_line_as_agent(
    caller: ToolCaller,
    line_id: str,
    *,
    amount: float | None,
    unit: str | None,
    note: Any,
    store_id: str | None,
    section: str | None,
) -> object | tuple[str, Json]:
    """``update_grocery_line`` behind the guard."""

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Json]:
        tx = rec.tx
        # The line is locked before it is read, as ``check_line`` does: a change
        # that commits meanwhile is read here, not written back over.
        await repo.lock_lines(tx, household_id, [line_id])
        line = next(
            (x for x in await list_lines(tx, household_id) if x.id == line_id), None
        )
        if line is None:
            return DestructiveWrite(
                {"found": False, "changed": False, "line": None}, "", changed=False
            )
        layout = await read_layout(tx, household_id)
        after = plan_edit(
            line,
            layout,
            amount=amount,
            unit=unit,
            note=note,
            store_id=store_id,
            section=section,
        )
        if not _edit_changes(line, after):
            return DestructiveWrite(
                {"found": True, "changed": False, "line": _wire_line(line, layout)},
                "",
                changed=False,
            )
        await rec.capture_by_ids("grocery_lines", [line.id], "updated")
        saved = await update_line(tx, after)
        if saved is None:
            raise KitchenInputError("The list changed. Try again.")
        return DestructiveWrite(
            {"found": True, "changed": True, "line": _wire_line(saved, layout)},
            f"Updated grocery line {saved.display_name}",
            changed=True,
        )

    done = await run_destructive(caller, "update_grocery_line", write)
    if isinstance(done, Refused):
        return done.result
    value = done.value
    line = value["line"]
    if not value["found"]:
        text = f"No grocery line found with id {line_id}."
    elif not value["changed"]:
        text = f"{line['display_name']} already has those values; nothing changed."
    else:
        note = f', note "{line["note"]}"' if line["note"] else ""
        text = (
            f"Updated {line['display_name']}: {js(line['amount'])} {line['unit']} at "
            f"{line['store']} ({line['section']}){note}."
            f"{'' if store_id else id_tag(line['store_id'], 'store_id')}"
            f"{id_tag(line['section_id'], 'section_id')}"
        )
    return with_undo(text, done.undo), value


# ---- putting lines away (``putAwayGroceryLines``)


@dataclass(frozen=True, slots=True)
class PutAway:
    line: Line
    fridge_item_id: str | None
    product_food_id: str


def _recent_location(items: Sequence[Item], food_id: str) -> str | None:
    for_food = [i for i in items if i.food_id == food_id]
    return for_food[-1].location_id if for_food else None


@dataclass(frozen=True, slots=True)
class LineChoice:
    """One line's own choices on the web's put-away sheet (``perLine``,
    ``productFoodIds``, ``amountOverrides``); each falls back to the shared one.
    ``expires_on`` left out (``...``) falls back; ``None`` or ``""`` is no expiry."""

    location_id: str | None = None
    expires_on: str | EllipsisType | None = ...
    product_food_id: str | None = None
    amount: tuple[float, str | None] | None = None


@dataclass(frozen=True, slots=True)
class _Resolved:
    line: Line
    chosen: str
    location_id: str
    expires_on: str | None
    delta: float
    unit: str


async def _put_away_foods(
    tx: Tx, household_id: str, line_ids: Sequence[str], picks: Mapping[str, LineChoice]
) -> set[str]:
    """Every food these lines may file into the fridge, read from the lines without
    a lock: each line's food, its usual product and the product picked for it."""
    by_id = {x.id: x for x in await list_lines(tx, household_id)}
    line_foods = [
        food_id for i in line_ids if (x := by_id.get(i)) and (food_id := x.food_id)
    ]
    effective = await foods.effective_foods_by_ids(
        FoodsStore(tx), household_id, line_foods
    )
    return {
        *line_foods,
        *(eff.product.id for eff in effective.values() if eff.product),
        *(pick.product_food_id for pick in picks.values() if pick.product_food_id),
    }


async def put_away_lines(
    actor: Actor,
    household_id: str,
    line_ids: Sequence[str],
    *,
    location_id: str | None,
    choices: Mapping[str, LineChoice] | None = None,
    restocked_on: str | None,
    actor_user_id: str | None = None,
) -> list[PutAway]:
    """``putAwayGroceryLines``: check every line first (known and linked, the
    product, a "to taste" line's amount, the place, the expiry, the amount), then
    put each into the fridge through the ledger and take it off the list. One
    transaction: any refusal raises (``StockInputError`` for what the person can
    fix, ``KitchenInputError`` for an unknown place) and nothing is written."""
    picks = choices or {}
    chosen_ids: list[str] = []
    async with run(actor) as tx:
        unique = list(dict.fromkeys(line_ids))

        # The lock order (``repo.lock_places``): the foods the lines may file and
        # every item of them (read from the lines unlocked), then the lines; then
        # the foods are read again (``lock_until_stable``): a line a merge
        # repointed meanwhile, or a usual product changed, brings its food in and
        # every lock is taken again in order, never a food after an item or a line.
        # Deleting an item locks the lines that name it after the item, so locking
        # the lines first could deadlock with an eat. The place a new item goes
        # into takes its key-share lock at the insert, as TS's does.
        # The foods the put-away refreshes the fallback of (a product bought stands for
        # the plain food it is filed under) are part of the plan: the plain foods
        # ``no key update`` and every live product of them ``key share`` (the pick
        # takes that lock on whichever product it names), in the same run as the
        # foods, by id. A product refiled meanwhile brings its new plain food in, and
        # every lock is taken again in order; none is ever taken after a product,
        # which would deadlock with any write that takes both in order.
        async def plan() -> PutAwayPlan:
            wanted = await _put_away_foods(tx, household_id, unique, picks)
            refreshed: dict[str, FoodLock] = {}
            refreshed.update(
                await foods.refresh_locks(FoodsStore(tx), household_id, wanted)
            )
            return (
                frozenset(wanted),
                frozenset(refreshed.items()),
                frozenset(
                    i.id
                    for i in await list_items(tx, household_id)
                    if i.food_id in wanted
                ),
            )

        async def lock(held: PutAwayPlan) -> None:
            await FoodsStore(tx).lock_foods(
                household_id,
                foods.merged_locks(((f, "key share") for f in held[0]), held[1]),
            )
            await repo.lock_items(tx, household_id, sorted(held[2]))
            await repo.lock_lines(tx, household_id, unique)

        locked = set((await lock_until_stable(tx, plan, lock, _widen_put_away))[0])
        held = {x.id: x for x in await list_lines(tx, household_id)}
        selected: list[Line] = []
        for line_id in unique:
            line = held.get(line_id)
            if line is None:
                raise StockInputError("Unknown grocery line.")
            if not line.food_id:
                raise StockInputError(f"{line.display_name} is not linked to a food.")
            selected.append(line)
        line_foods = [cast("str", line.food_id) for line in selected]
        explicit = [
            (picks[line.id].product_food_id if line.id in picks else None) or None
            for line in selected
        ]
        store = FoodsStore(tx)
        effective = await foods.effective_foods_by_ids(store, household_id, line_foods)
        products = [
            eff.product.id
            for food_id in line_foods
            if (eff := effective.get(food_id)) and eff.product
        ]
        raw = await foods.foods_by_ids(
            store,
            household_id,
            list(dict.fromkeys([*line_foods, *(e for e in explicit if e), *products])),
        )
        plans: list[tuple[Line, str]] = []
        for line, pick in zip(selected, explicit, strict=True):
            line_food_id = cast("str", line.food_id)
            eff = effective.get(line_food_id)
            chosen = pick or (eff.product.id if eff and eff.product else None)
            chosen = chosen or line_food_id
            chosen_row = raw.get(chosen)
            line_food = raw.get(line_food_id)
            if chosen_row is None or chosen_row.archived_at:
                raise StockInputError("Unknown food.")
            if line_food is None or foods.family_of(chosen_row) != foods.family_of(
                line_food
            ):
                raise StockInputError(
                    f"That product is not one of {line.display_name}'s products."
                )
            plans.append((line, chosen))
        items = await list_items(tx, household_id)
        locations = await list_locations(tx, household_id)
        resolved: list[_Resolved] = []
        for line, chosen in plans:
            pick = picks.get(line.id, LineChoice())
            override = pick.amount
            if line.note and js_trim(line.note) and override is None:
                raise NotedGroceryLineAmountRequiredError(line.display_name)
            if override is not None:
                value = override[0]
                if not (value == value and abs(value) != float("inf")) or not (
                    round_amount(value) > 0
                ):
                    raise StockInputError(
                        f"Enter an amount greater than zero for {line.display_name}."
                    )
            # The line's place, then the shared one; then recentLocationForFood
            # (chosen), then the line's food, then lastUsedLocationId (the chosen
            # food again, else the first place).
            place = (
                pick.location_id
                or location_id
                or _recent_location(items, chosen)
                or _recent_location(items, cast("str", line.food_id))
                or (locations[0].id if locations else None)
            )
            if not place:
                raise StockInputError("Add a fridge location first.")
            if not any(loc.id == place for loc in locations):
                raise KitchenInputError("Unknown location.")
            expires_on = None if pick.expires_on is ... else (pick.expires_on or None)
            if expires_on is not None and not is_calendar_date(expires_on):
                raise StockInputError(
                    f"Enter a valid expiry date for {line.display_name}."
                )
            resolved.append(
                _Resolved(
                    line=line,
                    chosen=chosen,
                    location_id=place,
                    expires_on=expires_on,
                    delta=override[0] if override is not None else line.amount,
                    unit=override[1]
                    if override is not None and override[1]
                    else line.unit,
                )
            )
        for row in resolved:
            if not round_amount(row.delta) > 0:
                raise StockInputError(
                    f"Enter an amount greater than zero for {row.line.display_name}."
                )
        # Every item a line may merge into is locked already. A line whose food
        # (or usual product) still changed after ``lock_until_stable`` gave up
        # (past its retries) needs its new food's items too: locked now, out of
        # order, a window only that race opens.
        extra = {row.chosen for row in resolved} - locked
        if extra:
            await repo.lock_items(
                tx, household_id, [i.id for i in items if i.food_id in extra]
            )
        done: list[PutAway] = []
        for row in resolved:
            applied = await apply_movement_in(
                tx,
                MovementInput(
                    household_id=household_id,
                    food_id=row.chosen,
                    delta=row.delta,
                    unit=row.unit,
                    reason="purchase",
                    location_id=row.location_id,
                    grocery_line_id=row.line.id,
                    actor_user_id=actor_user_id,
                    expires_on=row.expires_on,
                ),
            )
            await repo.delete_line(tx, household_id, row.line.id)
            chosen_ids.append(row.chosen)
            done.append(
                PutAway(row.line, applied.item.id if applied.item else None, row.chosen)
            )
        # A product bought can become its plain food's fallback: once for all the
        # lines, in this transaction, so it rolls back with the stock.
        await foods.refresh_for_event(FoodsStore(tx), household_id, chosen_ids)
    # The put-away is committed: the recipes read the plain foods whose fallback
    # changed (noted by the refresh) once, as they follow any food write.
    await recipe_follow.after_food_write(actor, household_id, [])
    if restocked_on:
        # The put-away is saved; a failed stamp only delays the next schedule.
        for chosen in chosen_ids:
            await _stamp_restocked(actor, household_id, chosen, restocked_on)
    return done


async def put_away_line(
    actor: Actor,
    household_id: str,
    line_id: str,
    *,
    location_id: str | None,
    product_food_ids: Mapping[str, str | None] | None,
    overrides: Mapping[str, tuple[float, str | None]],
    restocked_on: str | None,
    actor_user_id: str | None = None,
) -> PutAway:
    """One line into the fridge through the ledger, then off the list, as the
    tool's per-line ``putAwayGroceryLines([lineId])`` call. Raises
    ``StockInputError`` for what the person can fix."""
    product = (product_food_ids or {}).get(line_id)
    (done,) = await put_away_lines(
        actor,
        household_id,
        [line_id],
        location_id=location_id,
        choices={
            line_id: LineChoice(product_food_id=product, amount=overrides.get(line_id))
        },
        restocked_on=restocked_on,
        actor_user_id=actor_user_id,
    )
    return done


async def put_away(
    actor: Actor,
    household_id: str,
    line_ids: Sequence[str],
    *,
    location_id: str | None,
    product_food_ids: Mapping[str, str | None] | None,
    amounts: Sequence[tuple[str, float, str | None]],
    actor_user_id: str | None = None,
) -> tuple[str, Json]:
    """``put_away_grocery_lines``: each line in its own call, so one that fails is
    reported and the rest still go in. The web routes name the person
    (``actorUserId``) on each movement; the tool names nobody."""
    overrides = {line_id: (amount, unit) for line_id, amount, unit in amounts}
    restocked_on = await household_today(actor, household_id)
    done: list[Json] = []
    failed: list[Json] = []
    for line_id in line_ids:
        try:
            row = await put_away_line(
                actor,
                household_id,
                line_id,
                location_id=location_id or None,
                product_food_ids=product_food_ids,
                overrides=overrides,
                restocked_on=restocked_on,
                actor_user_id=actor_user_id,
            )
        except StockInputError as err:
            failed.append({"line_id": line_id, "message": str(err.detail)})
            continue
        done.append(
            {
                "line_id": row.line.id,
                "display_name": row.line.display_name,
                "fridge_item_id": row.fridge_item_id,
                "product_food_id": row.product_food_id,
            }
        )
    parts = [
        *(
            f"Put away {r['display_name']}."
            f"{id_tag(r['fridge_item_id']) if r['fridge_item_id'] else ''}"
            f"{id_tag(r['product_food_id'], 'food_id')}"
            for r in done
        ),
        *(r["message"] for r in failed),
    ]
    text = "\n".join(parts) if parts else "Nothing to put away."
    return text, {"put_away": done, "failed": failed}


# ======== stores ========
DEFAULT_STORE_SECTIONS = (
    "Produce",
    "Dairy",
    "Meat & seafood",
    "Bakery",
    "Frozen",
    "Pantry",
    "Beverages",
    "Household",
    "Other",
)
_CHANGED = "The list changed. Try again."


def plural(count: int, one: str, many: str | None = None) -> str:
    return f"{count} {one if count == 1 else (many or f'{one}s')}"


def store_name_taken(
    stores: Sequence[Store], name: str, except_id: str | None = None
) -> bool:
    return any(s.id != except_id and same_name(s.name, name) for s in stores)


def _section_row(s: Section) -> Json:
    return {
        "id": s.id,
        "household_id": s.household_id,
        "store_id": s.store_id,
        "name": s.name,
        "sort_order": s.sort_order,
        "hidden": s.hidden,
        "is_other": s.is_other,
    }


@dataclass(frozen=True, slots=True)
class Counts:
    by_store: Mapping[str, int]
    by_section: Mapping[str, int]


def line_counts(lines: Sequence[Line]) -> Counts:
    """``groceryLineCounts``."""
    by_store: dict[str, int] = {}
    by_section: dict[str, int] = {}
    for line in lines:
        by_store[line.store_id] = by_store.get(line.store_id, 0) + 1
        by_section[line.section_id] = by_section.get(line.section_id, 0) + 1
    return Counts(by_store, by_section)


def sections_wire(sections: Sequence[Section], counts: Mapping[str, int]) -> list[Json]:
    return [
        {
            "id": s.id,
            "name": s.name,
            "position": i + 1,
            "hidden": s.hidden,
            "is_other": s.is_other,
            "line_count": counts.get(s.id, 0),
        }
        for i, s in enumerate(sections)
    ]


# ---- reading


async def list_all(actor: Actor, household_id: str) -> tuple[str, Json]:
    """``list_stores``: every store in order, with its sections and line counts."""
    async with run(actor) as tx:
        layout = await read_layout(tx, household_id)
        prefs = await preferences(tx, household_id)
        counts = line_counts(await list_lines(tx, household_id))
    stores: list[Json] = [
        {
            "id": s.id,
            "name": s.name,
            "position": i + 1,
            "is_default": s.id == prefs.default_store_id,
            "line_count": counts.by_store.get(s.id, 0),
            "sections": sections_wire(
                layout.sections_by_store.get(s.id, ()), counts.by_section
            ),
        }
        for i, s in enumerate(layout.stores)
    ]
    default_name = next((s["name"] for s in stores if s["is_default"]), None)
    header = (
        f"{plural(len(stores), 'store')}. Default store: {default_name or 'none'}. "
        f"Use a food's usual store first: {'on' if prefs.use_usual_store else 'off'}."
    )

    def section_text(sec: Json) -> str:
        return (
            f"{sec['name']}{' (hidden)' if sec['hidden'] else ''}"
            f"{f' [{sec["line_count"]}]' if sec['line_count'] > 0 else ''}"
            f"{id_tag(sec['id'], 'section_id')}"
        )

    body = [
        f"{s['position']}. {s['name']}{' (default)' if s['is_default'] else ''} — "
        f"{plural(s['line_count'], 'line')}{id_tag(s['id'], 'store_id')}\n"
        f"   Sections: {', '.join(section_text(sec) for sec in s['sections']) or 'none'}"
        for s in stores
    ]
    text = (
        f"No stores yet. {header} Add one with create_store."
        if not stores
        else "\n".join([header, *body])
    )
    return text, {
        "default_store_id": prefs.default_store_id,
        "use_usual_store": prefs.use_usual_store,
        "stores": stores,
    }


# ---- creating


async def _insert_section(
    tx: Tx,
    household_id: str,
    store_id: str,
    name: str,
    sort_order: int,
    *,
    is_other: bool = False,
) -> Section:
    return _section(
        await repo.insert_section(
            tx,
            {
                "id": new_id(),
                "household_id": household_id,
                "store_id": store_id,
                "name": name,
                "sort_order": sort_order,
                "hidden": False,
                "is_other": is_other,
            },
        )
    )


async def create_store(
    actor: Actor, household_id: str, name: str, section_names: Sequence[str] | None
) -> tuple[Store, list[Section]]:
    """``createStoreWithSections``: the default aisles, or the ones named, with
    Other always last."""
    trimmed = js_trim(name)
    if not trimmed:
        raise KitchenInputError("Enter a store name.")
    wanted: list[str] = []
    for raw in section_names or ():
        section = js_trim(raw)
        if not section:
            raise KitchenInputError("Enter a section name.")
        if any(same_name(w, section) for w in wanted):
            raise KitchenInputError("A section is listed twice.")
        wanted.append(section)
    async with run(actor) as tx:
        existing = await list_stores(tx, household_id)
        if store_name_taken(existing, trimmed):
            raise KitchenInputError("That store already exists.")
        if section_names is None:
            ordered = list(DEFAULT_STORE_SECTIONS)
            other = "Other"
        else:
            other = next((w for w in wanted if same_name(w, "other")), "Other")
            ordered = [*(w for w in wanted if not same_name(w, "other")), other]
        store = _store(
            await repo.insert_store(
                tx,
                {
                    "id": new_id(),
                    "household_id": household_id,
                    "name": trimmed,
                    "sort_order": max((s.sort_order for s in existing), default=-1) + 1,
                },
            )
        )
        sections = [
            await _insert_section(tx, household_id, store.id, n, i, is_other=n == other)
            for i, n in enumerate(ordered)
        ]
        if section_names is None:
            sections = await list_sections(tx, store.id)
    return store, sections


# ---- renaming and the store preferences


async def _save_prefs(tx: Tx, household_id: str, prefs: Prefs) -> Prefs:
    """``saveGroceryPreferences``: the default store must be one of the household's.
    It is key-share locked before the write, so a store delete (which clears the
    default when it names that store) runs before or after, and a default store
    deleted meanwhile is refused as unknown, never left pointing at nothing."""
    if prefs.default_store_id is not None and not any(
        s.id == prefs.default_store_id for s in await list_stores(tx, household_id)
    ):
        raise KitchenInputError("Unknown store.")
    if prefs.default_store_id is not None and prefs.default_store_id not in (
        await repo.lock_stores(tx, household_id, {prefs.default_store_id: "key share"})
    ):
        raise KitchenInputError("Unknown store.")
    saved = await repo.set_grocery_preferences(
        tx, household_id, prefs.default_store_id, prefs.use_usual_store
    )
    if saved is None:
        raise KitchenInputError("Unknown household.")
    return prefs_from_json(saved)


async def update_store_as_agent(
    caller: ToolCaller,
    store_id: str,
    *,
    name: str | None,
    is_default: bool | None,
    use_usual_store: bool | None,
) -> object | tuple[str, Json]:
    """``update_store`` behind the guard."""

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Json]:
        tx = rec.tx
        stores = await list_stores(tx, household_id)
        store = next((s for s in stores if s.id == store_id), None)
        if store is None:
            raise KitchenInputError(
                f"No store found with id {store_id}. Use list_stores."
            )
        prefs = await preferences(tx, household_id)
        was_default = prefs.default_store_id == store.id
        rename = name is not None and name != store.name
        next_default = was_default if is_default is None else is_default
        next_usual = (
            prefs.use_usual_store if use_usual_store is None else use_usual_store
        )
        prefs_change = (
            next_default != was_default or next_usual != prefs.use_usual_store
        )
        value: Json = {
            "id": store.id,
            "name": store.name,
            "changed": rename or prefs_change,
            "is_default": next_default,
            "use_usual_store": next_usual,
        }
        if not value["changed"]:
            return DestructiveWrite(value, "", changed=False)
        if rename:
            await rec.capture_by_ids("grocery_stores", [store.id], "updated")
        if prefs_change:
            await rec.capture_by_ids("households", [household_id], "updated")
        said: list[str] = []
        if rename and name is not None:
            trimmed = js_trim(name)
            if not trimmed:
                raise KitchenInputError("Enter a store name.")
            if store_name_taken(stores, trimmed, store.id):
                raise KitchenInputError("That store already exists.")
            renamed = await repo.rename_store(tx, household_id, store.id, trimmed)
            if renamed is None:
                raise KitchenInputError("Unknown store.")
            value["name"] = str(renamed["name"])
            said.append(f"renamed {store.name} to {value['name']}")
        if prefs_change:
            await _save_prefs(
                tx,
                household_id,
                Prefs(
                    default_store_id=store.id
                    if next_default
                    else None
                    if was_default
                    else prefs.default_store_id,
                    use_usual_store=next_usual,
                ),
            )
            if next_default != was_default:
                said.append(
                    f"made {value['name']} the default store"
                    if next_default
                    else f"{value['name']} is no longer the default store"
                )
            if next_usual != prefs.use_usual_store:
                said.append(f"usual store first is now {'on' if next_usual else 'off'}")
        return DestructiveWrite(
            value, f"Store {store.name}: {'; '.join(said)}", changed=True
        )

    done = await run_destructive(caller, "update_store", write)
    if isinstance(done, Refused):
        return done.result
    value = done.value
    text = (
        f"Updated store {value['name']}."
        if value["changed"]
        else f"Store {value['name']} already has those settings; nothing changed."
    )
    return with_undo(text, done.undo), value


# ---- deleting


def delete_move_target(
    stores: Sequence[Store], store_id: str, default_store_id: str | None
) -> Store | None:
    """``deleteMoveTarget``: the default store, else the first other one."""
    others = [s for s in stores if s.id != store_id]
    return next((s for s in others if s.id == default_store_id), None) or (
        others[0] if others else None
    )


async def delete_store_as_agent(
    caller: ToolCaller, store_id: str, lines: str | None, move_to: str | None
) -> object | tuple[str, Json]:
    """``delete_store`` behind the guard: its lines move or go with it."""

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Json]:
        tx = rec.tx
        layout = await read_layout(tx, household_id)
        store = next((s for s in layout.stores if s.id == store_id), None)
        if store is None:
            raise KitchenInputError(
                f"No store found with id {store_id}. Use list_stores."
            )
        # The lock order (``repo.lock_places``): this store and the one its lines
        # move to, by id, before any line; then read everything again. No line can
        # be filed into the store once this holds it.
        guess = _guess_move_target(
            layout, store.id, lines, move_to, await preferences(tx, household_id)
        )
        await lock_store_for_delete(
            tx,
            household_id,
            store.id,
            {store.id: "update", **({guess.id: "share"} if guess else {})},
        )
        layout = await read_layout(tx, household_id)
        store = next((s for s in layout.stores if s.id == store_id), None)
        if store is None:
            raise KitchenInputError(
                f"No store found with id {store_id}. Use list_stores."
            )
        every = await list_lines(tx, household_id)
        own = [x for x in every if x.store_id == store.id]
        prefs = await preferences(tx, household_id)
        if own and not lines:
            raise KitchenInputError(
                f"{store.name} has {plural(len(own), 'line')} on the list. Choose "
                f"what to do with {'it' if len(own) == 1 else 'them'}: lines "
                '"move" (to another store) or "delete".'
            )
        if move_to and lines != "move":
            raise KitchenInputError('move_to only applies with lines "move".')
        target: Store | None = None
        if lines == "move" and own:
            target = (
                next((s for s in layout.stores if s.id == move_to), None)
                if move_to
                else delete_move_target(layout.stores, store.id, prefs.default_store_id)
            )
            if target is None:
                raise KitchenInputError(
                    "Unknown store."
                    if move_to
                    else 'There is no other store to move the lines to; use lines "delete".'
                )
            if target.id == store.id:
                raise KitchenInputError("Pick a different store to move the lines to.")
        if target is not None:
            # Held already unless the default store changed since the guess.
            await repo.lock_stores(tx, household_id, {target.id: "share"})
        # The lines, then read again: a line ticked, edited or moved out
        # meanwhile is moved (or deleted) as it is now, not written back stale.
        await repo.lock_lines(tx, household_id, [x.id for x in own])
        own = [x for x in await list_lines(tx, household_id) if x.store_id == store.id]
        moved = 0
        if target is not None:
            moves = _deletion_moves(layout, store.id, target.id, own)
            await rec.capture_by_ids(
                "grocery_lines", [line_id for line_id, _ in moves], "updated"
            )
            for line_id, section_id in moves:
                line = next(x for x in own if x.id == line_id)
                updated = await repo.update_line(
                    tx,
                    {
                        **line_to_row(line),
                        "store_id": target.id,
                        "section_id": section_id,
                    },
                )
                if updated is None:
                    raise KitchenInputError(_CHANGED)
                moved += 1
        report = await rec.capture_cascade("grocery_stores", [{"id": store.id}])
        if target is None:
            await capture_dismissals(
                rec, household_id, dismissed_on("grocery_line", [x.id for x in own])
            )
        clears_default = prefs.default_store_id == store.id
        if clears_default:
            await rec.capture_by_ids("households", [household_id], "updated")
        # ``deleteStore`` re-reads and plans again, as TS does.
        result = await _delete_store(tx, household_id, store.id, target)
        stray = result[0] + result[1] if target is not None else result[1] - len(own)
        if stray != 0:
            raise KitchenInputError(
                f"{store.name} changed while it was being deleted (its lines are not "
                "the ones this call saw). Nothing was changed. Try again."
            )
        value: Json = {
            "deleted": True,
            "id": store.id,
            "name": store.name,
            "moved_lines": moved,
            "deleted_lines": result[1],
            "moved_to": {"id": target.id, "name": target.name} if target else None,
            "cleared_default": result[2],
        }
        what = (
            f" (moved {plural(moved, 'line')} to {target.name})"
            if target is not None
            else f" and its {plural(result[1], 'line')}"
            if result[1] > 0
            else ""
        )
        return DestructiveWrite(
            value,
            f"Deleted store {store.name}{what}{uncaptured_note(report.uncaptured)}",
            changed=True,
        )

    done = await run_destructive(caller, "delete_store", write)
    if isinstance(done, Refused):
        return done.result
    value = done.value
    moved_to = value["moved_to"]
    tail = (
        f" and moved its {plural(value['moved_lines'], 'line')} to {moved_to['name']}"
        if moved_to
        else f" and its {plural(value['deleted_lines'], 'line')}"
        if value["deleted_lines"] > 0
        else " (it had no lines)"
    )
    parts = [
        f"Deleted store {value['name']}{tail}"
        f"{id_tag(moved_to['id'], 'store_id') if moved_to else ''}.",
        "It was the default store, so the household has no default store now."
        if value["cleared_default"]
        else "",
    ]
    return with_undo(" ".join(p for p in parts if p), done.undo), value


def _guess_move_target(
    layout: Layout,
    store_id: str,
    lines: str | None,
    move_to: str | None,
    prefs: Prefs,
) -> Store | None:
    """The store ``delete_store`` would move the lines to, read before its locks
    (the checks and their refusals come after them)."""
    if lines != "move":
        return None
    found = (
        next((s for s in layout.stores if s.id == move_to), None)
        if move_to
        else delete_move_target(layout.stores, store_id, prefs.default_store_id)
    )
    return found if found is not None and found.id != store_id else None


def _deletion_moves(
    layout: Layout, store_id: str, move_to: str, own: Sequence[Line]
) -> list[tuple[str, str]]:
    from_sections = layout.sections_by_store.get(store_id, ())
    to_sections = layout.sections_by_store.get(move_to, ())
    return [
        (x.id, destination_section_id(from_sections, to_sections, x.section_id))
        for x in own
    ]


async def _delete_store(
    tx: Tx, household_id: str, store_id: str, target: Store | None
) -> tuple[int, int, bool]:
    """``deleteStore``: plan from what is there now and apply it. Returns the moved
    and deleted line counts and whether the default store was cleared."""
    layout = await read_layout(tx, household_id)
    if not any(s.id == store_id for s in layout.stores):
        raise KitchenInputError("Unknown store.")
    move_to = target.id if target is not None else None
    if move_to is not None:
        if move_to == store_id:
            raise KitchenInputError("Pick a different store to move the lines to.")
        if not any(s.id == move_to for s in layout.stores):
            raise KitchenInputError("Unknown store.")
    own = [x for x in await list_lines(tx, household_id) if x.store_id == store_id]
    moves = _deletion_moves(layout, store_id, move_to, own) if move_to else []
    deletes = [] if move_to else [x.id for x in own]
    prefs = await preferences(tx, household_id)
    try:
        found = await repo.apply_store_deletion(
            tx, household_id, store_id, move_to, moves, deletes
        )
    except repo.ListChangedError as err:
        raise KitchenInputError(_CHANGED) from err
    if not found:
        raise KitchenInputError("Unknown store.")
    return len(moves), len(deletes), prefs.default_store_id == store_id


# ---- ordering


async def reorder_as_agent(
    caller: ToolCaller, ordered_ids: Sequence[str]
) -> object | tuple[str, Json]:
    """``reorder_stores`` behind the guard."""

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Json]:
        tx = rec.tx
        before = await list_stores(tx, household_id)
        missing = [s for s in before if s.id not in ordered_ids]
        if missing and all(any(s.id == i for s in before) for i in ordered_ids):
            raise KitchenInputError(
                f"List every store once. Missing: {', '.join(s.name for s in missing)}."
            )
        if len(before) == len(ordered_ids) and all(
            s.id == ordered_ids[i] for i, s in enumerate(before)
        ):
            return DestructiveWrite(
                {"changed": False, "stores": _positions(before)}, "", changed=False
            )
        await rec.capture_by_ids("grocery_stores", [s.id for s in before], "updated")
        known = {s.id for s in before}
        seen: set[str] = set()
        for i in ordered_ids:
            if i not in known:
                raise KitchenInputError("Unknown store.")
            if i in seen:
                raise KitchenInputError("A store is listed twice.")
            seen.add(i)
        if len(seen) != len(known):
            raise KitchenInputError("List every store once.")
        if not await repo.write_store_order(tx, household_id, list(ordered_ids)):
            raise KitchenInputError("The stores changed. Try again.")
        stores = _positions(await list_stores(tx, household_id))
        return DestructiveWrite(
            {"changed": True, "stores": stores},
            f"Reordered the stores: {', '.join(s['name'] for s in stores)}",
            changed=True,
        )

    done = await run_destructive(caller, "reorder_stores", write)
    if isinstance(done, Refused):
        return done.result
    value = done.value
    order = ", ".join(s["name"] for s in value["stores"])
    text = (
        f"Stores are now in this order: {order}."
        if value["changed"]
        else f"The stores are already in that order: {order}."
    )
    return with_undo(text, done.undo), value


def _positions(stores: Sequence[Store]) -> list[Json]:
    return [
        {"id": s.id, "name": s.name, "position": i + 1} for i, s in enumerate(stores)
    ]


# ---- sections (``planStoreSectionsChange`` and its apply)


@dataclass(slots=True)
class _Planned:
    ref: tuple[str, str | int]  # ("id", id) or ("added", index)
    name: str
    hidden: bool
    is_other: bool


@dataclass(slots=True)
class SectionsPlan:
    store_id: str
    other_section_id: str
    removals: list[tuple[Section, list[str]]]
    add: list[str] = field(default_factory=lambda: [])
    rename: list[tuple[tuple[str, str | int], str, str]] = field(
        default_factory=lambda: []
    )
    hide: list[tuple[tuple[str, str | int], str]] = field(default_factory=lambda: [])
    show: list[tuple[tuple[str, str | int], str]] = field(default_factory=lambda: [])
    order: list[tuple[str, str | int]] | None = None


@dataclass(frozen=True, slots=True)
class SectionsChange:
    remove: Sequence[str] = ()
    add: Sequence[str] = ()
    rename: Sequence[tuple[str, str]] = ()  # (section ref, new name)
    hide: Sequence[str] = ()
    show: Sequence[str] = ()
    order: Sequence[str] = ()


def plan_sections_change(
    store_id: str,
    store_name: str,
    sections: Sequence[Section],
    lines: Sequence[Line],
    change: SectionsChange,
) -> SectionsPlan:
    """``planStoreSectionsChange``: every refusal before anything is written."""

    def missing(ref: str) -> KitchenInputError:
        return KitchenInputError(f'{store_name} has no section "{ref}".')

    gone: list[Section] = []
    for ref in change.remove:
        found = find_section(sections, ref)
        if found is None:
            raise missing(ref)
        gone.append(found)
    other = next((s for s in sections if s.is_other), None)
    if other is None:
        raise KitchenInputError("That store has no Other section.")
    removals: list[tuple[Section, list[str]]] = []
    for section_id in dict.fromkeys(s.id for s in gone):
        section = next(s for s in sections if s.id == section_id)
        if section.is_other:
            raise KitchenInputError("The Other section cannot be removed.")
        removals.append(
            (
                section,
                [
                    x.id
                    for x in lines
                    if x.store_id == store_id and x.section_id == section_id
                ],
            )
        )
    gone_ids = {s.id for s, _ in removals}
    working = [
        _Planned(("id", s.id), s.name, s.hidden, s.is_other)
        for s in sections
        if s.id not in gone_ids
    ]

    def find(rows: Sequence[_Planned], ref: str) -> _Planned | None:
        trimmed = js_trim(ref)
        return next((r for r in rows if r.ref == ("id", trimmed)), None) or next(
            (r for r in rows if same_name(r.name, trimmed)), None
        )

    def resolve(ref: str) -> _Planned:
        found = find(working, ref)
        if found is None:
            raise missing(ref)
        return found

    plan = SectionsPlan(store_id, other.id, removals)
    for raw in change.add:
        name = js_trim(raw)
        if not name:
            raise KitchenInputError("Enter a section name.")
        created = _Planned(("added", len(plan.add)), name, False, False)
        plan.add.append(name)
        at = next((i for i, r in enumerate(working) if r.is_other), -1)
        if at < 0:
            working.append(created)
        else:
            working.insert(at, created)
    for ref, raw_name in change.rename:
        target = js_trim(raw_name)
        if not target:
            raise KitchenInputError("Enter a section name.")
        section = resolve(ref)
        if section.name == target:
            continue
        plan.rename.append((section.ref, section.name, target))
        section.name = target
    for ref in change.hide:
        section = resolve(ref)
        if section.is_other:
            raise KitchenInputError("The Other section cannot be hidden.")
        if section.hidden:
            continue
        section.hidden = True
        plan.hide.append((section.ref, section.name))
    for ref in change.show:
        section = resolve(ref)
        if not section.hidden:
            continue
        section.hidden = False
        plan.show.append((section.ref, section.name))
    if change.order:
        movable = [r for r in working if not r.hidden and not r.is_other]
        first: list[_Planned] = []
        for ref in change.order:
            found = find(movable, ref)
            if found is None:
                known = find(working, ref)
                if known is None:
                    raise missing(ref)
                why = "Other always stays last" if known.is_other else "it is hidden"
                raise KitchenInputError(f"{known.name} cannot be ordered: {why}.")
            if any(f is found for f in first):
                raise KitchenInputError("A section is listed twice.")
            first.append(found)
        plan.order = [
            r.ref
            for r in [*first, *(m for m in movable if all(m is not f for f in first))]
        ]

    def touched(s: Section) -> bool:
        return s.id in gone_ids or any(
            ref == ("id", s.id) for ref, _f, _t in plan.rename
        )

    claimed: set[str] = set()
    targets: list[tuple[str, tuple[str, str | int]]] = [
        *((name, ("added", i)) for i, name in enumerate(plan.add)),
        *((to, ref) for ref, _f, to in plan.rename),
    ]
    for name, ref in targets:
        holder = next(
            (s for s in sections if same_name(s.name, name) and ref != ("id", s.id)),
            None,
        )
        if holder is not None:
            raise KitchenInputError(
                f'{store_name} has a section named "{holder.name}" when this call '
                "starts, and this call also removes or renames it. Undo could not "
                f'put it back beside a new "{name}". Split it into two calls: first '
                f'remove or rename "{holder.name}", then add or rename to "{name}".'
                if touched(holder)
                else "That section already exists."
            )
        key = name.lower()
        if key in claimed:
            raise KitchenInputError(
                f'The section name "{name}" is used twice in this call.'
            )
        claimed.add(key)
    return plan


async def _write_section_order(tx: Tx, ordered: Sequence[Section]) -> None:
    for index, s in enumerate(ordered):
        if s.sort_order == index:
            continue
        await repo.update_section(tx, _section_row(replace(s, sort_order=index)))


async def _store_sections(tx: Tx, household_id: str, store_id: str) -> list[Section]:
    if not any(s.id == store_id for s in await list_stores(tx, household_id)):
        raise KitchenInputError("Unknown store.")
    return await list_sections(tx, store_id)


async def _get_section(tx: Tx, household_id: str, section_id: str) -> Section | None:
    row = await repo.get_section(tx, household_id, section_id)
    return None if row is None else _section(row)


async def add_section(tx: Tx, household_id: str, store_id: str, name: str) -> Section:
    """``addSection``: just before Other."""
    trimmed = js_trim(name)
    if not trimmed:
        raise KitchenInputError("Enter a section name.")
    existing = await _store_sections(tx, household_id, store_id)
    if any(same_name(s.name, trimmed) for s in existing):
        raise KitchenInputError("That section already exists.")
    # The store's key-share lock, where the insert's foreign key would take it: a
    # store deleted meanwhile is refused as gone, not with the foreign key's error.
    if store_id not in await repo.lock_stores(
        tx, household_id, {store_id: "key share"}
    ):
        raise KitchenInputError("Unknown store.")
    created = await _insert_section(tx, household_id, store_id, trimmed, len(existing))
    at = next((i for i, s in enumerate(existing) if s.is_other), -1)
    ordered = (
        [*existing, created] if at < 0 else [*existing[:at], created, *existing[at:]]
    )
    await _write_section_order(tx, ordered)
    return await _get_section(tx, household_id, created.id) or created


async def _rename_section(
    tx: Tx, household_id: str, section_id: str, name: str
) -> None:
    trimmed = js_trim(name)
    if not trimmed:
        raise KitchenInputError("Enter a section name.")
    current = await _get_section(tx, household_id, section_id)
    if current is None:
        raise KitchenInputError("Unknown section.")
    siblings = await list_sections(tx, current.store_id)
    if any(s.id != section_id and s.name == trimmed for s in siblings):
        raise KitchenInputError("That section already exists.")
    if (
        await repo.update_section(tx, _section_row(replace(current, name=trimmed)))
        is None
    ):
        raise KitchenInputError("Unknown section.")


async def _set_hidden(tx: Tx, household_id: str, section_id: str, hidden: bool) -> None:
    current = await _get_section(tx, household_id, section_id)
    if current is None:
        raise KitchenInputError("Unknown section.")
    if hidden and current.is_other:
        raise KitchenInputError("The Other section cannot be hidden.")
    if (
        await repo.update_section(tx, _section_row(replace(current, hidden=hidden)))
        is None
    ):
        raise KitchenInputError("Unknown section.")


async def _reorder_sections(
    tx: Tx, household_id: str, store_id: str, ordered_ids: Sequence[str]
) -> None:
    every = await _store_sections(tx, household_id, store_id)
    movable = [s for s in every if not s.hidden and not s.is_other]
    known = {s.id for s in movable}
    seen: set[str] = set()
    for i in ordered_ids:
        if i not in known:
            raise KitchenInputError("Unknown section.")
        if i in seen:
            raise KitchenInputError("A section is listed twice.")
        seen.add(i)
    if len(seen) != len(known):
        raise KitchenInputError("List every section once.")
    by_id = {s.id: s for s in movable}
    queue = iter(ordered_ids)
    ordered = [s if s.hidden or s.is_other else by_id[next(queue)] for s in every]
    await _write_section_order(tx, ordered)


def _signature(rows: Sequence[Section]) -> list[tuple[str, str, int, bool]]:
    return [(s.id, s.name, s.sort_order, s.hidden) for s in rows]


def _reordered(before: Sequence[Section], after: Sequence[Section]) -> bool:
    def kept(rows: Sequence[Section], other: Sequence[Section]) -> list[str]:
        ids = {s.id for s in other}
        return [s.id for s in rows if s.id in ids]

    return kept(before, after) != kept(after, before)


def _net_renames(
    plan: SectionsPlan, before: Sequence[Section], after: Sequence[Section]
) -> list[Json]:
    out: list[Json] = []
    seen: set[str] = set()
    for ref, start, to in plan.rename:
        if ref[0] != "id":
            out.append({"from": start, "to": to})
            continue
        section_id = str(ref[1])
        if section_id in seen:
            continue
        seen.add(section_id)
        first = next((s for s in before if s.id == section_id), None)
        last = next((s for s in after if s.id == section_id), None)
        if first and last and first.name != last.name:
            out.append({"from": first.name, "to": last.name})
    return out


async def set_sections_as_agent(
    caller: ToolCaller, store_id: str, change: SectionsChange
) -> object | tuple[str, Json]:
    """``set_store_sections`` behind the guard."""

    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[Json]:
        tx = rec.tx
        store = next(
            (s for s in await list_stores(tx, household_id) if s.id == store_id), None
        )
        if store is None:
            raise KitchenInputError(
                f"No store found with id {store_id}. Use list_stores."
            )
        start = await list_sections(tx, store.id)
        plan = plan_sections_change(
            store.id, store.name, start, await list_lines(tx, household_id), change
        )
        gone_ids = {s.id for s, _ in plan.removals}
        await rec.capture_by_ids(
            "grocery_sections", [s.id for s in start if s.id not in gone_ids], "updated"
        )
        removed: list[Json] = [
            {"name": s.name, "moved_lines": len(ids)} for s, ids in plan.removals
        ]
        uncaptured: Sequence[str] = ()
        if plan.removals:
            await repo.lock_lines(
                tx, household_id, [i for _, ids in plan.removals for i in ids]
            )
            await rec.capture_by_ids(
                "grocery_lines",
                [i for _, ids in plan.removals for i in ids],
                "updated",
            )
            current = {x.id: x for x in await list_lines(tx, household_id)}
            for _, ids in plan.removals:
                for line_id in ids:
                    line = current.get(line_id)
                    if line is None:
                        raise KitchenInputError(_CHANGED)
                    await repo.update_line(
                        tx, {**line_to_row(line), "section_id": plan.other_section_id}
                    )
            report = await rec.capture_cascade(
                "grocery_sections", [{"id": s.id} for s, _ in plan.removals]
            )
            uncaptured = report.uncaptured
            if report.captured != len(plan.removals):
                raise KitchenInputError(
                    f"{store.name} changed while its sections were being removed. "
                    "Nothing was changed. Try again."
                )
            for section, _ in plan.removals:
                try:
                    deleted = await repo.delete_section(tx, household_id, section.id)
                except repo.ListChangedError as err:
                    raise KitchenInputError(_CHANGED) from err
                if not deleted:
                    raise KitchenInputError(_CHANGED)
        added: list[Section] = []
        for name in plan.add:
            created = await add_section(tx, household_id, plan.store_id, name)
            rec.inserted("grocery_sections", [created.id])
            added.append(created)

        def id_of(ref: tuple[str, str | int]) -> str:
            return str(ref[1]) if ref[0] == "id" else added[int(ref[1])].id

        for ref, _start, to in plan.rename:
            await _rename_section(tx, household_id, id_of(ref), to)
        for ref, _name in plan.hide:
            await _set_hidden(tx, household_id, id_of(ref), True)
        for ref, _name in plan.show:
            await _set_hidden(tx, household_id, id_of(ref), False)
        if plan.order is not None:
            await _reorder_sections(
                tx, household_id, plan.store_id, [id_of(r) for r in plan.order]
            )
        end = await list_sections(tx, store.id)
        changed = _signature(start) != _signature(end)
        reordered = _reordered(start, end)
        renamed = _net_renames(plan, start, end)
        hidden = [name for _, name in plan.hide]
        shown = [name for _, name in plan.show]
        counts = line_counts(await list_lines(tx, household_id))
        value: Json = {
            "store_id": store.id,
            "store": store.name,
            "changed": changed,
            "added": [s.name for s in added],
            "renamed": renamed,
            "hidden": hidden,
            "shown": shown,
            "removed": removed,
            "reordered": reordered,
            "sections": sections_wire(end, counts.by_section),
        }
        said = [
            s
            for s in (
                "removed "
                + ", ".join(
                    f"{r['name']} ({plural(r['moved_lines'], 'line')} moved to Other)"
                    for r in removed
                )
                if removed
                else "",
                f"added {', '.join(value['added'])}" if value["added"] else "",
                "renamed " + ", ".join(f"{r['from']} to {r['to']}" for r in renamed)
                if renamed
                else "",
                f"hid {', '.join(hidden)}" if hidden else "",
                f"showed {', '.join(shown)}" if shown else "",
                "reordered" if reordered else "",
            )
            if s
        ]
        return DestructiveWrite(
            value,
            f"Sections of {store.name}: {'; '.join(said) or 'changed'}"
            f"{uncaptured_note(uncaptured)}",
            changed=changed,
        )

    done = await run_destructive(caller, "set_store_sections", write)
    if isinstance(done, Refused):
        return done.result
    value = done.value
    order = ", ".join(
        f"{s['name']}{' (hidden)' if s['hidden'] else ''}{id_tag(s['id'], 'section_id')}"
        for s in value["sections"]
    )
    text = (
        f"Updated the sections of {value['store']}. They are now: {order}."
        if value["changed"]
        else f"{value['store']} already has those sections; nothing changed."
    )
    return with_undo(text, done.undo), value


# ======== what the foods domain reads and repoints ========
# foods reads the fridge and the list for its usuals and names, and a food merge
# repoints the kitchen's rows; it asks here, in its own transaction, and never runs
# SQL on the kitchen's tables.

FOOD_REF_TABLES = repo.FOOD_REF_TABLES


async def fridge_stock_rows(tx: Tx, household_id: str) -> list[dict[str, Any]]:
    """The fridge's items, oldest first, as the restock rules read them."""
    return await repo.stock_rows(tx, household_id)


async def grocery_line_food_rows(tx: Tx, household_id: str) -> list[dict[str, Any]]:
    """The grocery lines' foods and ticks, oldest first."""
    return await repo.grocery_line_foods(tx, household_id)


async def store_rows(tx: Tx, household_id: str) -> list[dict[str, Any]]:
    """The household's stores, in order."""
    return await repo.list_stores(tx, household_id)


async def fridge_item_names(tx: Tx, household_id: str) -> list[str]:
    """The fridge's item names (``householdFoodNames``' fridge half)."""
    return await repo.item_display_names(tx, household_id)


async def newest_purchases(
    tx: Tx, household_id: str, product_ids: Iterable[str]
) -> dict[str, datetime]:
    """When each of these foods was last bought: the newest ``purchase`` movement of
    the stock ledger, which a put-away writes for the food it stocks. A food never
    bought is not in the answer, and a text that is not a uuid names no food."""
    ids = [i for i in dict.fromkeys(product_ids) if is_pg_uuid(i)]
    return {
        str(row["food_id"]): row["at"]
        for row in await repo.newest_purchases(tx, household_id, ids)
    }


async def food_ref_counts(tx: Tx, household_id: str) -> dict[str, int]:
    """How many fridge items, grocery lines and movements name each food."""
    return await repo.food_ref_counts(tx, household_id)


async def food_item_and_line_counts(tx: Tx, household_id: str) -> dict[str, int]:
    """How many fridge items and grocery lines name each food, without the movements
    ``food_ref_counts`` adds: what an automatic merge weighs a food by."""
    return await repo.food_item_and_line_counts(tx, household_id)


async def food_ref_ids(
    tx: Tx, table: str, household_id: str, food_id: str
) -> list[str]:
    """The ids of one kitchen table's rows that name the food, as a merge records them."""
    return await repo.food_ref_ids(tx, table, household_id, food_id)


async def lock_food_refs(tx: Tx, household_id: str, food_id: str) -> None:
    """A food merge's locks on the kitchen rows it repoints, up front and in the one
    lock order: the food's items, then its lines, each by id. The merge then reads
    them again (its capture and its repoint), so it never writes from a read made
    before the lock."""
    await repo.lock_items(
        tx,
        household_id,
        await repo.food_ref_ids(tx, "fridge_items", household_id, food_id),
    )
    await repo.lock_lines(
        tx,
        household_id,
        await repo.food_ref_ids(tx, "grocery_lines", household_id, food_id),
    )


async def repoint_food(
    tx: Tx, table: str, household_id: str, from_id: str, to_id: str
) -> None:
    """A food merge's repoint of one kitchen table."""
    await repo.repoint_food(tx, table, household_id, from_id, to_id)


# ======== a person's own writes (the web's, through ``routes.py``) ========
# A person acting in the app is not an agent: these run outside the agent-action
# guard, as the TypeScript web routes do, and still go through the ledger.


async def get_item(actor: Actor, household_id: str, item_id: str) -> Item | None:
    async with run(actor) as tx:
        return next(
            (i for i in await list_items(tx, household_id) if i.id == item_id), None
        )


async def change_item(
    actor: Actor,
    household_id: str,
    item_id: str,
    *,
    amount: float | None,
    unit: str | None,
    location_id: str | None,
    actor_user_id: str,
) -> Item | None:
    """The REST change: a new amount (recorded as an adjustment) and/or a new
    place, in one transaction, with every refusal (an unknown place, a bad amount
    or unit) before any write, so a refused change changes nothing.

    The web form (``POST /kitchen/fridge/items/:id``) saves the amount, then moves
    the item, each step committed alone, so an unknown place there keeps the new
    amount and shows the error. A REST client reads a 4xx as "nothing changed", so
    the api checks the place first and commits both or neither."""
    async with run(actor) as tx:
        if location_id is not None:
            await _require_location(tx, household_id, location_id)
        changed: Item | None = None
        if amount is not None:
            # Joins this transaction: the same actor's run.
            changed = await update_quantity(
                actor, household_id, item_id, amount, unit, actor_user_id
            )
            if changed is None:
                return None
        if location_id is not None:
            changed = await _move_item(tx, household_id, item_id, location_id)
        return changed


async def delete_item(
    actor: Actor, household_id: str, item_id: str, actor_user_id: str
) -> bool:
    """The web's delete: ``deleteFridgeItemAdjust``, as the person."""
    async with run(actor) as tx:
        return await _delete_item_adjust(tx, household_id, item_id, actor_user_id)


async def discard(
    actor: Actor,
    household_id: str,
    item_id: str,
    amount: float | None,
    actor_user_id: str,
) -> tuple[Applied, Item | None]:
    """``discardFridgeItem`` as the person: what it took, and what is left of the
    item (``None`` once it is all gone)."""
    async with run(actor) as tx:
        tossed, _ = await _take(
            tx, household_id, item_id, amount, "discard", actor_user_id
        )
        left = next(
            (i for i in await list_items(tx, household_id) if i.id == item_id), None
        )
    return tossed, left


async def get_line(actor: Actor, household_id: str, line_id: str) -> Line | None:
    async with run(actor) as tx:
        return next(
            (x for x in await list_lines(tx, household_id) if x.id == line_id), None
        )


async def delete_line(actor: Actor, household_id: str, line_id: str) -> bool:
    """The web's delete: ``deleteLine``; a line already gone is ``False``."""
    async with run(actor) as tx:
        return await repo.delete_line(tx, household_id, line_id)


async def clear_checked(actor: Actor, household_id: str) -> int:
    """``clearCheckedLines``: delete every ticked line; how many went."""
    async with run(actor) as tx:
        checked = [x for x in await list_lines(tx, household_id) if x.checked]
        await repo.lock_lines(tx, household_id, [x.id for x in checked])
        # Again after the locks: a line unticked meanwhile stays.
        checked = [x for x in await list_lines(tx, household_id) if x.checked]
        removed = 0
        for line in checked:
            if await repo.delete_line(tx, household_id, line.id):
                removed += 1
    return removed


# A ticked line covers a low or expiring family for this many days after its stamp.
TICKED_COVERS_LOW_DAYS = foods.TICKED_COVERS_LOW_DAYS


def _add_days(iso: str, days: int) -> str:
    return (date.fromisoformat(iso) + timedelta(days=days)).isoformat()


# ---- the restock plan (``restockPlan``), pure; the runner in ``jobs.py`` and the
# household digest both read it


@dataclass(frozen=True, slots=True)
class RestockCounts:
    skipped_on_list: int = 0
    skipped_fresh: int = 0
    skipped_dismissed: int = 0


@dataclass(frozen=True, slots=True)
class RestockPlan:
    lines: list[Line]
    counts: RestockCounts


@dataclass(frozen=True, slots=True)
class RestockPlanInput:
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


def _restock_family(food: foods.Food) -> str:
    return foods.family_of(food)


def _item_family(item: Item, by_id: Mapping[str, foods.EffectiveFood]) -> str | None:
    if not item.food_id:
        return None
    row = by_id.get(item.food_id)
    return _restock_family(row.food) if row else item.food_id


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
    family = _restock_family(food)
    return family in listed.open or (
        trigger == "low"
        and family in listed.ticked
        and _tick_is_recent(food.last_restocked_on, today)
    )


def _place(
    plan: RestockPlanInput, plain: foods.Food, family_by_id: Mapping[str, str]
) -> tuple[str, str] | None:
    """``placeRestockLine``: the store and section; None when the store has none."""
    store_id, _ = pick_store(
        usual_store_id=plain.usual_store_id,
        stores=plan.stores,
        lines=plan.lines,
        food_id=plain.id,
        family_by_id=family_by_id,
        prefs=plan.prefs,
    )
    store_sections = [s for s in plan.sections if s.store_id == store_id]
    suggested = suggest_section(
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
    amount, unit, _ = pick_amount(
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
    plain_eff = by_id.get(plain.id)
    per_serving = (
        plain_eff.food.quick_logged if plain_eff is not None else plain.quick_logged
    )
    for item in due:
        row = by_id.get(item.food_id) if item.food_id else None
        merged = Factors(
            grams_per_each=row.food.grams_per_each
            if row is not None and row.food.grams_per_each is not None
            else plain.grams_per_each,
            grams_per_ml=row.food.grams_per_ml
            if row is not None and row.food.grams_per_ml is not None
            else plain.grams_per_ml,
            per_serving=per_serving,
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
    picked, picked_unit, _ = pick_amount(
        amount=amount,
        unit=unit,
        usual=plain.usual_amount,
        default_unit=plain.default_unit,
    )
    return picked, picked_unit


def restock_plan(plan: RestockPlanInput) -> RestockPlan:
    """``restockPlan``: the lines to add, in the order they are added."""
    if not plan.stores:
        return RestockPlan([], RestockCounts())
    on_list = fresh = dismissed = 0
    window_end = _add_days(plan.today, 6)
    family_by_id = {i: _restock_family(e.food) for i, e in plan.foods_by_id.items()}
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
    return RestockPlan(lines, RestockCounts(on_list, fresh, dismissed))


# ---- the web's fridge sheet: freeze, put on the list, set the expiry


def find_freezer(locations: Sequence[Location]) -> Location | None:
    """``findFreezerLocation``: a place named "Freezer", else one whose name has it."""

    def name(loc: Location) -> str:
        return js_trim(loc.name).lower()

    return next((loc for loc in locations if name(loc) == "freezer"), None) or next(
        (loc for loc in locations if "freezer" in name(loc)), None
    )


def default_freeze_expiry(today: str) -> str:
    """``defaultFreezeExpiry``: three months on, the day clamped to the month's end."""
    if not is_calendar_date(today):
        raise KitchenInputError("Invalid date.")
    y, m0, d = int(today[:4]), int(today[5:7]) - 1, int(today[8:])
    month = m0 + 3
    year = y + month // 12
    month %= 12
    first_of_next = date(year + (month + 1) // 12, (month + 1) % 12 + 1, 1)
    last_day = (first_of_next - timedelta(days=1)).day
    return f"{year:04d}-{month + 1:02d}-{min(d, last_day):02d}"


async def freeze_item(
    actor: Actor, household_id: str, item_id: str, expires_on: str
) -> Item:
    """``freezeFridgeItem``: move the item to the freezer with a new expiry. Not a
    stock change, so no ledger row (as the web form does today)."""
    if not is_calendar_date(expires_on):
        raise KitchenInputError("Enter a valid expiry date.")
    async with run(actor) as tx:
        freezer = find_freezer(await list_locations(tx, household_id))
        if freezer is None:
            raise KitchenInputError("Add a Freezer location first.")
        await repo.lock_items(tx, household_id, [item_id])
        current = next(
            (i for i in await list_items(tx, household_id) if i.id == item_id), None
        )
        if current is None:
            raise KitchenInputError("Unknown fridge item.")
        # The freezer's key-share lock, where the update's foreign key would take it:
        # a freezer deleted since it was found is refused as gone.
        if current.location_id != freezer.id and freezer.id not in (
            await repo.lock_places(tx, household_id, {freezer.id: "key share"})
        ):
            raise KitchenInputError("Add a Freezer location first.")
        saved = await update_item(
            tx, replace(current, location_id=freezer.id, expires_on=expires_on)
        )
        if saved is None:
            raise KitchenInputError("Unknown fridge item.")
        return saved


async def set_item_expiry(
    actor: Actor, household_id: str, item_id: str, expires_on: str | None
) -> Item | None:
    """The edit sheet's expiry: a date, or ``None`` to clear it. Not a stock change."""
    if expires_on is not None and not is_calendar_date(expires_on):
        raise KitchenInputError("Enter a valid expiry date.")
    async with run(actor) as tx:
        await repo.lock_items(tx, household_id, [item_id])
        current = next(
            (i for i in await list_items(tx, household_id) if i.id == item_id), None
        )
        if current is None:
            return None
        return await update_item(tx, replace(current, expires_on=expires_on))


@dataclass(frozen=True, slots=True)
class ToGrocery:
    added: bool
    line: Line


async def add_item_to_grocery(
    actor: Actor, household_id: str, item_id: str
) -> ToGrocery:
    """``addFridgeItemToGrocery``: the item's plain food on the list (its usual
    amount, else the item's own when it is a quantity unit), unless an unticked
    line of its family is already there."""
    async with run(actor) as tx:
        item = next(
            (i for i in await list_items(tx, household_id) if i.id == item_id), None
        )
        if item is None:
            raise KitchenInputError("That item is no longer in the fridge.")
        if item.kind != "food" or item.food_id is None:
            raise KitchenInputError(
                "Only food can be added to the grocery list from here."
            )
        store = FoodsStore(tx)
        try:
            food = await foods.find_food_by_id(store, household_id, item.food_id)
        except foods.FoodsInputError as err:
            raise KitchenInputError(str(err.detail)) from err
        plain_id = foods.family_of(food)
        listed = await foods.list_foods(store, household_id)
        refs = {f.id: FoodRef(f.id, f.generic_food_id) for f in listed}
        for line in await list_lines(tx, household_id):
            if line.checked or line.food_id is None:
                continue
            if _family(line.food_id, refs) == plain_id:
                return ToGrocery(False, line)
        plain = (await foods.effective_foods_by_ids(store, household_id, [plain_id]))[
            plain_id
        ]
    use_own = plain.food.usual_amount is None and is_quantity_unit(item.unit)
    added = await add_line(
        actor,
        household_id,
        kind="food",
        food_id=plain_id,
        amount=item.amount if use_own else None,
        unit=item.unit if use_own else None,
        source="notice",
        source_fridge_item_id=item.id,
    )
    return ToGrocery(True, added.line)


async def remember_alias(
    actor: Actor, household_id: str, food_id: str, alias_name: str
) -> None:
    """``rememberAliasForChoice``: the name the person typed, kept as an alias of
    the food they picked, unless it is the food's own name or a live food's alias."""
    trimmed = js_trim(alias_name)
    alias = foods.normalize_food_name(trimmed) if trimmed else ""
    if not alias:
        return
    async with run(actor) as tx:
        store = FoodsStore(tx)
        food = await foods.get_food(store, household_id, food_id)
        if food is None or alias == food.normalized_name:
            return
        taken = await store.get_alias_food_id(household_id, alias)
        if taken == food_id:
            return
        if taken:
            owner = await foods.get_food(store, household_id, taken)
            if owner is not None and not owner.archived_at:
                return
        await store.set_alias(household_id, alias, food_id)


# ---- the web's grocery sheets: the allergen question, the line sheet's edit


@dataclass(frozen=True, slots=True)
class AllergenPreview:
    food_name: str
    notices: list[Notice]


async def allergen_preview(
    actor: Actor,
    household_id: str,
    *,
    food_id: str | None,
    barcode: str | None,
    name: str,
) -> AllergenPreview:
    """What the add sheet asks before adding a food: who it may not be safe for,
    by the catalog's allergens when the food is known, else by its name (a
    scanned product's name from Open Food Facts when it answers)."""
    preview = name
    allergens: Sequence[str] | None = None
    async with run(actor) as tx:
        members = await allergen_members(tx, household_id)
        if food_id:
            store = FoodsStore(tx)
            try:
                food = await foods.find_food_by_id(store, household_id, food_id)
            except foods.FoodsInputError as err:
                raise KitchenInputError(str(err.detail)) from err
            preview = food.name
            eff = (
                await foods.effective_foods_by_ids(store, household_id, [food_id])
            ).get(food_id)
            allergens = eff.food.allergens if eff else None
    if not food_id and barcode:
        try:
            hit = await lookup_barcode(normalize_barcode(barcode) or barcode)
            if hit is not None and hit.get("name") is not None:
                preview = str(hit["name"])
        except Exception:
            # Open Food Facts unreachable: the question keeps the typed name.
            log.warning("barcode name lookup failed", exc_info=True)
    return AllergenPreview(preview, allergen_notices("", preview, members, allergens))


def notice_out(notice: Notice) -> Json:
    """A notice as the TS ``Notice`` type has it (what the web's sheet draws)."""
    return {
        "code": notice.code,
        "severity": notice.severity,
        "subject": {"kind": notice.subject_kind, "id": notice.subject_id},
        "related": [
            {"kind": r.kind, "id": r.id, "name": r.name} for r in notice.related
        ],
        "params": notice.params,
    }


LINE_UNIT_MAX = 40
LINE_NOTE_MAX = 500


async def edit_line(
    actor: Actor,
    household_id: str,
    line_id: str,
    *,
    amount: float | None,
    unit: str | None,
    note: Any,
    store_id: str | None,
    section: str | None,
) -> Line | None:
    """The line sheet's Save (``planGroceryLineEdit`` then ``applyLineEdit``): only
    what was sent changes, and nothing is written when nothing would change.
    ``None`` when the line is gone."""
    if unit is not None and len(unit) > LINE_UNIT_MAX:
        raise KitchenInputError(
            f"Use {LINE_UNIT_MAX} characters or fewer for the unit."
        )
    if note is not UNSET and note is not None and len(str(note)) > LINE_NOTE_MAX:
        raise KitchenInputError(
            f"Use {LINE_NOTE_MAX} characters or fewer for the note."
        )
    async with run(actor) as tx:
        await repo.lock_lines(tx, household_id, [line_id])
        line = next(
            (x for x in await list_lines(tx, household_id) if x.id == line_id), None
        )
        if line is None:
            return None
        layout = await read_layout(tx, household_id)
        after = plan_edit(
            line,
            layout,
            amount=amount,
            unit=unit,
            note=note,
            store_id=store_id,
            section=section,
        )
        if not _edit_changes(line, after):
            return line
        # A line moved to another store takes that store's key-share lock, where the
        # update's foreign key would take it (after the line's own lock): a store
        # deleted since the layout was read is refused as gone.
        moved = after.section_id != line.section_id
        if (after.store_id != line.store_id or moved) and after.store_id not in (
            await repo.lock_stores(tx, household_id, {after.store_id: "key share"})
        ):
            raise KitchenInputError("Unknown store.")
        # Then its section's, as an add takes them: one removed since the layout
        # was read is refused as gone, not with the foreign key's error.
        if moved and not await hold_section(tx, household_id, after.section_id):
            raise KitchenInputError("Unknown section.")
        saved = await update_line(tx, after)
        if saved is None:
            raise KitchenInputError("The list changed. Try again.")
        return saved


async def remove_location(
    actor: Actor, household_id: str, location_id: str, actor_user_id: str
) -> bool:
    """``removeFridgeLocation`` as the person (Settings > Fridge places): the
    place's items go with it, each through the ledger, in one transaction.
    ``False`` when the place is already gone. Locks as ``delete_location_as_agent``
    does: the items filed there, then the place."""
    async with run(actor) as tx:
        await lock_place_for_delete(tx, household_id, location_id)
        if not any(
            loc.id == location_id for loc in await list_locations(tx, household_id)
        ):
            return False
        filed = [
            i
            for i in await list_items(tx, household_id)
            if i.location_id == location_id
        ]
        for item in filed:
            await _delete_item_adjust(tx, household_id, item.id, actor_user_id)
        return await repo.delete_location(tx, household_id, location_id)


# ---- Settings > Stores, as the person (owner or admin)


def apply_order_move(ids: Sequence[str], move: str) -> list[str]:
    """``applyOrderMove``: ``<id>:up`` or ``<id>:down`` swaps that id with its
    neighbour; a move off either end leaves the order. As the TS did, an id the order
    does not hold moved down stands for an unknown one (``""``), so the write that
    follows refuses it."""
    out = list(ids)
    cut = move.rfind(":")
    if cut < 0:
        return out
    key, direction = move[:cut], move[cut + 1 :]
    at = out.index(key) if key in out else -1
    to = at - 1 if direction == "up" else at + 1 if direction == "down" else -1
    if to < 0 or to >= len(out):
        return out
    if at < 0:
        out[to] = ""
        return out
    out[at], out[to] = out[to], out[at]
    return out


async def rename_store(
    actor: Actor, household_id: str, store_id: str, name: str
) -> Store:
    """``renameStore``."""
    trimmed = js_trim(name)
    if not trimmed:
        raise KitchenInputError("Enter a store name.")
    async with run(actor) as tx:
        stores = await list_stores(tx, household_id)
        if not any(s.id == store_id for s in stores):
            raise KitchenInputError("Unknown store.")
        if store_name_taken(stores, trimmed, store_id):
            raise KitchenInputError("That store already exists.")
        renamed = await repo.rename_store(tx, household_id, store_id, trimmed)
        if renamed is None:
            raise KitchenInputError("Unknown store.")
        return _store(renamed)


_UNSET: Any = object()


async def save_store_preferences(
    actor: Actor,
    household_id: str,
    *,
    default_store_id: str | None = _UNSET,
    use_usual_store: bool | None = None,
) -> Prefs:
    """``saveGroceryPreferences``: what is not passed stays as it is."""
    async with run(actor) as tx:
        current = await preferences(tx, household_id)
        return await _save_prefs(
            tx,
            household_id,
            Prefs(
                default_store_id=current.default_store_id
                if default_store_id is _UNSET
                else default_store_id,
                use_usual_store=current.use_usual_store
                if use_usual_store is None
                else use_usual_store,
            ),
        )


async def reorder_stores(
    actor: Actor, household_id: str, order: Sequence[str] | None, move: str | None
) -> None:
    """``reorderStores``: the whole order, after one step when ``move`` is given
    (applied to ``order``, or to the stored order when there is none)."""
    async with run(actor) as tx:
        stores = await list_stores(tx, household_id)
        current = [s.id for s in stores] if order is None else list(order)
        ordered = apply_order_move(current, move) if move else current
        known = {s.id for s in stores}
        seen: set[str] = set()
        for i in ordered:
            if i not in known:
                raise KitchenInputError("Unknown store.")
            if i in seen:
                raise KitchenInputError("A store is listed twice.")
            seen.add(i)
        if len(seen) != len(known):
            raise KitchenInputError("List every store once.")
        if not await repo.write_store_order(tx, household_id, ordered):
            raise KitchenInputError("The stores changed. Try again.")


def _lines_word(n: int) -> str:
    return f"{n} {'line' if n == 1 else 'lines'}"


async def remove_store(
    actor: Actor,
    household_id: str,
    store_id: str,
    *,
    shown_lines: int | None,
    mode: str | None,
    move_to: str | None,
) -> None:
    """``deleteStore`` from the store page's dialog: refused when the lines it
    quoted (``shown_lines``) are not the ones there now, when there are lines and no
    choice (``mode`` ``move`` or ``delete``), or when ``move`` names no store. Locks
    the store (and the one the lines move to) first, so no line is filed into it
    meanwhile, then its lines."""
    async with run(actor) as tx:
        target_id = move_to if mode == "move" and move_to else None
        locks: dict[str, repo.RowLock] = {store_id: "update"}
        if target_id is not None and target_id != store_id:
            locks[target_id] = "share"
        await lock_store_for_delete(tx, household_id, store_id, locks)
        stores = await list_stores(tx, household_id)
        if not any(s.id == store_id for s in stores):
            raise KitchenInputError("Unknown store.")
        own = [x for x in await list_lines(tx, household_id) if x.store_id == store_id]
        await repo.lock_lines(tx, household_id, [x.id for x in own])
        lines = len(own)
        if shown_lines is not None and shown_lines != lines:
            raise KitchenInputError(
                f"The store changed: it now has {_lines_word(lines)} on the list, "
                f"not {shown_lines}. Check the choices and try again."
            )
        if lines > 0 and mode not in ("move", "delete"):
            raise KitchenInputError(
                f"This store has {_lines_word(lines)} on the list. Choose what to do "
                f"with {'it' if lines == 1 else 'them'}."
            )
        if mode == "move" and not move_to:
            raise KitchenInputError("Pick a store to move the lines to.")
        target = next((s for s in stores if s.id == target_id), None)
        if target_id is not None and target is None:
            raise KitchenInputError("Unknown store.")
        await _delete_store(tx, household_id, store_id, target)


async def create_store_section(
    actor: Actor, household_id: str, store_id: str, name: str
) -> Section:
    """``addSection``: just before Other."""
    async with run(actor) as tx:
        return await add_section(tx, household_id, store_id, name)


async def edit_store_section(
    actor: Actor,
    household_id: str,
    store_id: str,
    section_id: str,
    *,
    name: str | None,
    hidden: bool | None,
) -> Section:
    """``renameSection`` and ``setSectionHidden`` on one of this store's sections (a
    stale or foreign id is "Unknown section.")."""
    async with run(actor) as tx:
        current = await _get_section(tx, household_id, section_id)
        if current is None or current.store_id != store_id:
            raise KitchenInputError("Unknown section.")
        if name is not None:
            await _rename_section(tx, household_id, section_id, name)
        if hidden is not None:
            await _set_hidden(tx, household_id, section_id, hidden)
        return await _get_section(tx, household_id, section_id) or current


async def reorder_store_sections(
    actor: Actor,
    household_id: str,
    store_id: str,
    order: Sequence[str] | None,
    move: str | None,
) -> None:
    """``reorderSections`` over the visible sections (hidden ones and Other keep
    their place), after one step when ``move`` is given: applied to ``order``, or to
    the stored walking order when there is none (a section's ⋯)."""
    async with run(actor) as tx:
        if order is None:
            every = await _store_sections(tx, household_id, store_id)
            current = [s.id for s in every if not s.hidden and not s.is_other]
        else:
            current = list(order)
        ordered = apply_order_move(current, move) if move else current
        await _reorder_sections(tx, household_id, store_id, ordered)
