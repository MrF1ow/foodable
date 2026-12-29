"""The recipes: recipes and their ingredients, each person's version, imports and
drafts, pre-logged meals' missing foods, cooking and sharing.

Ports of ``domain/recipes.ts``, ``domain/recipe-variants.ts``,
``domain/recipe-import.ts`` (and the mention, text, JSON-LD, link and social-reader
modules it uses), the missing-ingredient math of ``domain/plan-week.ts``, the cook half
of ``domain/stock.ts``, ``domain/share.ts`` and ``domain/sharing*.ts``, the recipe codes
of ``copy/notices.ts``, and the handlers of ``mcp/tools/recipes.ts`` and ``sharing.ts``.
``tools.py`` and ``routes.py`` only adapt these.

Transactions. Each TypeScript store call runs in its own ``run()``, and a call made
inside a recipe's edit lock (``withRecipeLock``) joins the lock's transaction. The
``Db`` class below mirrors that call for call: every method opens ``run(actor)``,
which joins an open transaction of the same caller, so an edit commits where the
TypeScript edit commits and the rows one TypeScript transaction writes share its
``now()``.

Locks, in the api's one order (written out in ``domains/kitchen/repository.py``):
a recipe row, then foods, then kitchen rows, then the recipe's lines and versions.
A recipe's edit takes the recipe's align lock shared, then its row
(``repository.lock_recipe_for_edit``), then the foods its lines and versions name
(``hold_recipe_foods``); an align takes the align lock exclusive, then the row,
then those foods; a delete takes the align lock shared, the row ``for update``,
then those foods, before its cascade. A write filing a row under a recipe it does
not edit (a version row, a meal item) key-share locks the recipe first. A
line or version row is written column by column, never back whole from a read. A
cook locks the kitchen rows it changes in the kitchen's one global order (fridge
items, then places and stores, then grocery lines, each by id), all items up front.
"""

import base64
import functools
import hashlib
import itertools
import json
import logging
import math
import re
import unicodedata
import urllib.parse
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from collections.abc import Set as AbstractSet
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal, cast

from psycopg import errors as pg_errors

from foodable_api.core import clock, food_source, recipe_follow, safe_fetch, whatwg_url
from foodable_api.core import flags as feature_flags
from foodable_api.core import guard as guard_mod
from foodable_api.core import parse_ingredient as parse_ingredient_mod
from foodable_api.core.actor import Actor, HouseholdActor, SystemActor
from foodable_api.core.collation import locale_compare
from foodable_api.core.db import (
    DatabaseError,
    Tx,
    advisory_xact_lock,
    failing_as,
    lock_until_stable,
    run,
    widen_set,
)
from foodable_api.core.dismissals import (
    DismissalKey,
    capture_dismissals,
    dismissed_key_set,
    dismissed_on,
    key_string,
    list_for_household_once,
)
from foodable_api.core.errors import CONCURRENT_CHANGE, ApiError, Code
from foodable_api.core.guard import (
    DestructiveWrite,
    Refused,
    SnapshotRecorder,
    ToolCaller,
    run_destructive,
    uncaptured_note,
    with_undo,
)
from foodable_api.core.ids import new_id, secret_bytes
from foodable_api.core.js_date import iso_string, parse_ms
from foodable_api.core.js_number import (
    js_json,
    js_sum,
    math_round,
    number_to_string,
    to_js_string,
    to_number,
)
from foodable_api.core.js_text import (
    EMOJI_PRESENTATION,
    EXTENDED_PICTOGRAPHIC,
    JS_SPACE_RUN,
    JS_WHITESPACE,
    JS_WS,
    JS_WS_BODY,
    js_length,
    js_slice,
    js_trim,
    js_trim_end,
    json_stringify,
    ranges_class,
    to_usv,
    unicode_class,
)
from foodable_api.core.notify import (
    NotificationEvent,
    Notify,
    NotifyQueue,
)
from foodable_api.core.quantity import (
    Factors,
    canonical_factor,
    canonical_unit_text,
    convert_quantity,
    dimension_of,
    is_quantity_unit,
    nutrition_scale_amount,
    placeholder_amount_unit,
    resolve_quantity_unit,
    shared_amount,
    shared_factors,
    stored_food_unit,
    to_grams,
)
from foodable_api.core.tool_context import CallerActor
from foodable_api.domains.foods import service as foods
from foodable_api.domains.foods.repository import FoodLock, FoodsStore, widen_locks
from foodable_api.domains.foods.service import EffectiveFood, Food, id_tag
from foodable_api.domains.household import service as household
from foodable_api.domains.kitchen import service as kitchen
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.profile import service as profile
from foodable_api.domains.recipes import repository as repo
from foodable_api.domains.recipes.schemas import RESOLVED_LINE_MAX
from foodable_api.domains.rules import repository as rules_repo

log = logging.getLogger(__name__)

type Json = Any
type Verification = Literal["verified", "unverified"]
type OnSimilar = Literal["ask", "create"]


def js(value: float | int) -> str:
    """A number as a JS template literal writes it."""
    return number_to_string(float(value))


def round_amount(amount: float) -> float:
    return math_round(amount * 10) / 10


def now_iso() -> str:
    return iso_string(clock.now_ms())


logger = logging.getLogger("foodable.recipes")


# ======== errors


class RecipeInputError(ApiError):
    """``RecipeInputError``: a recipe rule refused the input; the message is the
    person's to read."""

    def __init__(self, message: str) -> None:
        super().__init__(Code.invalid_input, message)


class RecipeForbiddenError(ApiError):
    def __init__(self, message: str) -> None:
        super().__init__(Code.forbidden, message)


RECIPE_DRAFT_REFUSAL = "That recipe is a draft; save it first."
RECIPE_DRAFT_DAYS = 7


class RecipeUnverifiedError(ApiError):
    """A draft refused where only a saved recipe may go."""

    def __init__(self, recipe_name: str) -> None:
        super().__init__(Code.invalid_input, RECIPE_DRAFT_REFUSAL)
        self.recipe_name = recipe_name


# ======== rows


@dataclass(frozen=True, slots=True)
class Quantity:
    amount: float
    unit: str


@dataclass(frozen=True, slots=True)
class Recipe:
    id: str
    household_id: str
    creator_id: str
    name: str
    yield_portions: float
    instructions: str | None
    source_url: str | None
    tags: tuple[str, ...]
    notes: str | None
    prep_minutes: float | None
    cook_minutes: float | None
    verification: Verification
    draft_expires_at: str | None
    updated_at: str | None
    # Made while an MCP tool's handler ran: set on insert by the repository alone
    # (``recipe_to_row`` leaves it out, so an update never changes it) and never sent;
    # a view sends ``ai_icon`` for it.
    ai_made: bool = False


@dataclass(frozen=True, slots=True)
class Ingredient:
    id: str
    household_id: str
    recipe_id: str
    display_name: str
    quantity: Quantity | None
    food_id: str | None
    sort_order: int
    note: str | None
    kind: str = "food"


@dataclass(frozen=True, slots=True)
class Portion:
    recipe_id: str
    household_id: str
    user_id: str
    portion_count: float


NOT_FOUND: Literal["not_found"] = "not_found"


@dataclass(frozen=True, slots=True)
class LineRead:
    """What an import read a line as: its ``name`` and the ``amount``, ``unit`` and
    ``note`` it had, each as the import held it (``None`` for one the line did not
    have). A line no food stands on keeps it beside its words."""

    name: str
    amount: float | None = None
    unit: str | None = None
    note: str | None = None


@dataclass(frozen=True, slots=True)
class Problem:
    """One thing the check found. ``reason`` is set only on an ``unresolved_lines``
    problem, and only to ``NOT_FOUND``: the line was read, and no food stands on it.
    A line left unset could not be read. ``read`` is what a ``NOT_FOUND`` line was
    read as; it is unset on a line that could not be read, and on one an import
    stored before it was kept."""

    code: str
    message: str
    ingredient_id: str | None
    line: str | None
    reason: Literal["not_found"] | None = None
    read: LineRead | None = None


def not_found_message(line: str) -> str:
    return f'"{line}" was not found. Pick a food for it, or add one.'


def not_found_problem(line: str, read: LineRead | None = None) -> Problem:
    trimmed = js_trim(line)
    return Problem(
        "unresolved_lines", not_found_message(trimmed), None, trimmed, NOT_FOUND, read
    )


def unreadable_problem(line: str) -> Problem:
    """What the check says of a line that could not be read as an ingredient."""
    trimmed = js_trim(line)
    return Problem(
        "unresolved_lines",
        f'"{trimmed}" couldn\'t be read as an ingredient.',
        None,
        trimmed,
    )


@dataclass(frozen=True, slots=True)
class RecipeImport:
    recipe_id: str
    household_id: str
    source_kind: str
    source_url: str | None
    source_text: str | None
    source_text_origin: str | None
    transcript: str | None
    credit: str | None
    unresolved_lines: tuple[str, ...]
    problems: tuple[Problem, ...]
    dismissed_mentions: tuple[str, ...]
    imported_at: str


def _blank_none(value: Any) -> str | None:
    return None if value is None or value == "" else str(value)


def _num(value: Any) -> float:
    return float(value)


def recipe_from_row(row: Mapping[str, Any]) -> Recipe:
    expires = row.get("draft_expires_at")
    updated = row.get("updated_at")
    prep = row.get("prep_minutes")
    cook = row.get("cook_minutes")
    return Recipe(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        creator_id=str(row["creator_id"]),
        name=str(row["name"]),
        yield_portions=_num(row["yield_portions"]),
        instructions=_blank_none(row.get("instructions")),
        source_url=_blank_none(row.get("source_url")),
        tags=tuple(str(t) for t in cast("list[Any]", row.get("tags") or [])),
        notes=_blank_none(row.get("notes")),
        prep_minutes=None if prep is None or prep == "" else _num(prep),
        cook_minutes=None if cook is None or cook == "" else _num(cook),
        verification="unverified"
        if row.get("verification") == "unverified"
        else "verified",
        draft_expires_at=None
        if expires is None or expires == ""
        else iso_string(_parse_required(str(expires))),
        updated_at=now_iso() if updated is None or updated == "" else str(updated),
        ai_made=row.get("ai_made") is True,
    )


def _parse_required(text: str) -> float:
    ms = parse_ms(text)
    if ms is None:
        raise ValueError(f"not a date: {text}")
    return float(ms)


def recipe_to_row(r: Recipe) -> dict[str, Any]:
    return {
        "id": r.id,
        "household_id": r.household_id,
        "creator_id": r.creator_id,
        "name": r.name,
        "yield_portions": r.yield_portions,
        "instructions": r.instructions,
        "source_url": r.source_url,
        "tags": list(r.tags),
        "notes": r.notes,
        "prep_minutes": r.prep_minutes,
        "cook_minutes": r.cook_minutes,
        "verification": r.verification,
        "draft_expires_at": r.draft_expires_at,
        "updated_at": r.updated_at,
    }


def ingredient_from_row(row: Mapping[str, Any]) -> Ingredient:
    amount = row.get("amount")
    unit = row.get("unit")
    order = row.get("sort_order")
    return Ingredient(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        recipe_id=str(row["recipe_id"]),
        display_name=str(row["display_name"]),
        quantity=None
        if amount is None or unit is None or unit == ""
        else Quantity(_num(amount), str(unit)),
        food_id=_blank_none(row.get("food_id")),
        sort_order=int(order) if isinstance(order, int | float) and order else 0,
        note=_blank_none(row.get("note")),
    )


def ingredient_to_row(i: Ingredient) -> dict[str, Any]:
    return {
        "id": i.id,
        "household_id": i.household_id,
        "recipe_id": i.recipe_id,
        "kind": i.kind,
        "display_name": i.display_name,
        "amount": i.quantity.amount if i.quantity else None,
        "unit": i.quantity.unit if i.quantity else None,
        "food_id": i.food_id,
        "sort_order": i.sort_order,
        "note": i.note,
    }


def portion_from_row(row: Mapping[str, Any]) -> Portion:
    return Portion(
        recipe_id=str(row["recipe_id"]),
        household_id=str(row["household_id"]),
        user_id=str(row["user_id"]),
        portion_count=_num(row["portion_count"]),
    )


def _string_list(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(_js_string(v) for v in cast("list[Any]", value))


def _js_string(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return js(_as_javascript_number(value))
    if value is None:
        return "null"
    return str(value)


def _as_javascript_number(value: int | float) -> float:
    """A stored JSON number as JavaScript reads it: an integer too large for a float
    is ``Infinity`` (or ``-Infinity``), as ``JSON.parse`` reads it, and not an error."""
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def _amount_read(value: Any) -> float | None:
    """The amount a stored problem keeps: a number, as a float, when it is a finite
    one; none for anything else (a boolean, text, an integer too large for a float, an
    infinity), so no stored value breaks a read."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    amount = _as_javascript_number(value)
    return amount if math.isfinite(amount) else None


def _line_read(row: dict[str, Any]) -> LineRead | None:
    """What a stored ``not_found`` problem says its line was read as: a row stored
    before it was kept, or one that is not a string name, has none."""
    name = row.get("name")
    if row.get("reason") != NOT_FOUND or not isinstance(name, str):
        return None
    amount, unit, note = row.get("amount"), row.get("unit"), row.get("note")
    return LineRead(
        name=name,
        amount=_amount_read(amount),
        unit=unit if isinstance(unit, str) else None,
        note=note if isinstance(note, str) else None,
    )


def _problems(value: Any) -> tuple[Problem, ...]:
    if not isinstance(value, list):
        return ()
    out: list[Problem] = []
    for item in cast("list[Any]", value):
        if not isinstance(item, dict):
            continue
        row = cast(dict[str, Any], item)
        if not isinstance(row.get("code"), str) or not isinstance(
            row.get("message"), str
        ):
            continue
        ingredient = row.get("ingredientId")
        if ingredient is None:
            ingredient = row.get("ingredient_id")
        line = row.get("line")
        out.append(
            Problem(
                code=row["code"],
                message=row["message"],
                ingredient_id=None if ingredient is None else _js_string(ingredient),
                line=None if line is None or line == "" else _js_string(line),
                reason=NOT_FOUND if row.get("reason") == NOT_FOUND else None,
                read=_line_read(row),
            )
        )
    return tuple(out)


def import_from_row(row: Mapping[str, Any]) -> RecipeImport:
    return RecipeImport(
        recipe_id=str(row["recipe_id"]),
        household_id=str(row["household_id"]),
        source_kind=str(row["source_kind"]),
        source_url=_blank_none(row.get("source_url")),
        source_text=_blank_none(row.get("source_text")),
        source_text_origin=_blank_none(row.get("source_text_origin")),
        transcript=_blank_none(row.get("transcript")),
        credit=_blank_none(row.get("credit")),
        unresolved_lines=_string_list(row.get("unresolved_lines")),
        problems=_problems(row.get("problems")),
        dismissed_mentions=_string_list(row.get("dismissed_mentions")),
        imported_at=str(row["imported_at"]),
    )


def line_read_wire(read: LineRead | None) -> dict[str, Any]:
    """What a line was read as, as the keys it is stored and answered by: the name,
    and each of the amount, unit and note the line had."""
    if read is None:
        return {}
    return {
        "name": read.name,
        **({} if read.amount is None else {"amount": read.amount}),
        **({} if read.unit is None else {"unit": read.unit}),
        **({} if read.note is None else {"note": read.note}),
    }


def problem_to_json(p: Problem) -> dict[str, Any]:
    """A problem as TS's ``JSON.stringify`` writes it into ``recipe_imports``; a
    reason and what the line was read as, which TS never wrote, are further keys only
    when there are some, so a row of lines that could not be read is written as it
    always was and code that reads the four keys reads the rest as before."""
    out: dict[str, Any] = {
        "code": p.code,
        "message": p.message,
        "ingredientId": p.ingredient_id,
        "line": p.line,
    }
    if p.reason is not None:
        out["reason"] = p.reason
        if p.reason == NOT_FOUND and p.read is not None:
            out.update(line_read_wire(p.read))
    return out


def import_to_row(r: RecipeImport) -> dict[str, Any]:
    return {
        "recipe_id": r.recipe_id,
        "household_id": r.household_id,
        "source_kind": r.source_kind,
        "source_url": r.source_url,
        "source_text": r.source_text,
        "source_text_origin": r.source_text_origin,
        "transcript": r.transcript,
        "credit": r.credit,
        "unresolved_lines": list(r.unresolved_lines),
        "problems": [problem_to_json(p) for p in r.problems],
        "dismissed_mentions": list(r.dismissed_mentions),
        "imported_at": r.imported_at,
    }


# ======== each person's version: rows


VARIANT_ACTIONS = ("remove", "amount", "food", "add")


@dataclass(frozen=True, slots=True)
class Override:
    id: str
    household_id: str
    recipe_id: str
    user_id: str
    ingredient_id: str | None
    action: str
    amount: float | None
    unit: str | None
    food_id: str | None
    display_name: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class NewOverride:
    household_id: str
    recipe_id: str
    user_id: str
    ingredient_id: str | None
    action: str
    amount: float | None = None
    unit: str | None = None
    food_id: str | None = None
    display_name: str | None = None
    id: str | None = None
    default_unit: str | None = None


def _iso_text(value: Any) -> str:
    """A timestamp as TS's ``overrideFromRow`` writes it (``Date#toISOString``)."""
    text = str(value)
    ms = parse_ms(text)
    return text if ms is None else iso_string(float(ms))


def _ts_iso(value: Any) -> str:
    """TS ``overrideFromRow``'s ``iso``: a ``Date`` as ``toISOString``, text as it is.

    Rows come through ``rows()`` (``json_agg``), so a timestamp is the text
    Postgres's JSON gives it (``...T09:00:00+00:00``), as in the Bun store. A row
    key carries it, and the pages post that key back."""
    if isinstance(value, datetime):
        return iso_string(value.timestamp() * 1000)
    return str(value)


def override_from_row(row: Mapping[str, Any]) -> Override:
    return Override(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        recipe_id=str(row["recipe_id"]),
        user_id=str(row["user_id"]),
        ingredient_id=None
        if row.get("ingredient_id") is None
        else str(row["ingredient_id"]),
        action=str(row["action"]),
        amount=None if row.get("amount") is None else _num(row["amount"]),
        unit=None if row.get("unit") is None else str(row["unit"]),
        food_id=None if row.get("food_id") is None else str(row["food_id"]),
        display_name=None
        if row.get("display_name") is None
        else str(row["display_name"]),
        created_at=_ts_iso(row["created_at"]),
        updated_at=_ts_iso(row["updated_at"]),
    )


def merge_with_earlier(earlier: Override | None, nxt: NewOverride) -> NewOverride:
    """``mergeWithEarlier``: what a store saves for ``nxt`` given the person's
    earlier row on the same base ingredient."""
    default_unit = nxt.default_unit
    row = replace(nxt, default_unit=None)
    if row.action == "amount":
        amount = row.amount
        swapped = earlier if earlier is not None and earlier.action == "food" else None
        unit = row.unit or (swapped.unit if swapped else None) or default_unit or None
        if amount is not None and not unit:
            raise RecipeInputError("Give a unit with the amount.")
        if swapped:
            return replace(
                row,
                action="food",
                amount=amount,
                unit=(unit or "g") if amount is None else unit,
                food_id=swapped.food_id,
                display_name=swapped.display_name,
            )
        return replace(row, amount=amount, unit="g" if amount is None else unit)
    if (
        row.action == "food"
        and row.amount is None
        and earlier is not None
        and earlier.action in ("amount", "food")
    ):
        if earlier.amount is not None:
            return replace(row, amount=earlier.amount, unit=earlier.unit)
        if earlier.action == "amount" or earlier.unit is not None:
            return replace(row, amount=None, unit=earlier.unit or "g")
    return row


# ======== parsing


def _finite(value: object) -> bool:
    return isinstance(value, int | float) and math.isfinite(value)


def parse_amount(amount: float) -> float:
    if not _finite(amount) or amount <= 0:
        raise RecipeInputError("Enter an amount greater than zero.")
    return amount


def parse_yield(yield_portions: float) -> float:
    if not _finite(yield_portions) or yield_portions <= 0:
        raise RecipeInputError("Enter a yield greater than zero.")
    return yield_portions


def parse_optional_text(value: str | None, label: str, maximum: int) -> str | None:
    if value is None:
        return None
    trimmed = js_trim(value)
    if not trimmed:
        return None
    if js_length(trimmed) > maximum:
        raise RecipeInputError(f"{label} is too long.")
    return trimmed


_URL_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")


def _url_protocol(text: str) -> str | None:
    """The scheme ``new URL(text)`` would read: any ``scheme:`` start parses, and a
    text with none throws (None)."""
    cleaned = text.strip("".join(chr(c) for c in range(0x21)))
    cleaned = cleaned.replace("\t", "").replace("\n", "").replace("\r", "")
    found = _URL_SCHEME.match(cleaned)
    return None if found is None else f"{found.group(1).lower()}:"


def parse_source_url(value: str | None) -> str | None:
    text = parse_optional_text(value, "Source URL", 2000)
    if text is None:
        return None
    protocol = _url_protocol(text)
    if protocol is not None and protocol not in ("https:", "http:"):
        raise RecipeInputError("Enter a web link for the source (https://…).")
    return text


def parse_optional_minutes(value: float | None, label: str) -> float | None:
    if value is None:
        return None
    if not _finite(value) or value < 0:
        raise RecipeInputError(f"Enter {label} as zero or more minutes.")
    if value != math.floor(value):
        raise RecipeInputError(f"{label} must be a whole number.")
    return value


def parse_unit(unit: str | None) -> str:
    return canonical_unit_text(unit or "") or "g"


# JS's ``/i`` without ``/u``: ASCII digits, JS's ``\s``, and no U+017F (long s) to ``s`` fold.
_STEP_MARKER = re.compile(
    rf"^(?:step{JS_WS}*[0-9]+{JS_WS}*[:.)-]?|[0-9]+[.)](?={JS_WS}|\Z)|[-*•](?={JS_WS})){JS_WS}*",
    re.IGNORECASE | re.ASCII,
)
_BLANK_LINE = re.compile(f"\n{JS_WS}*\n")
_JS_LINE_BREAKS = re.compile(r"\r\n?")


def _js_trim_lines(text: str) -> list[str]:
    return [js_trim(line) for line in _JS_LINE_BREAKS.sub("\n", text).split("\n")]


def _marked(line: str) -> bool:
    return _STEP_MARKER.search(line) is not None


def recipe_steps(instructions: str | None) -> list[str]:
    """``recipeSteps``: stored instructions as display steps."""
    if not instructions:
        return []
    lines = _js_trim_lines(instructions)
    normalized = js_trim(_JS_LINE_BREAKS.sub("\n", instructions))
    structured = any(_marked(line) for line in lines) or (
        _BLANK_LINE.search(normalized) is not None
    )
    steps: list[str] = []
    current: list[str] = []

    def flush() -> None:
        step = js_trim(" ".join(current))
        if step:
            steps.append(step)
        current.clear()

    for line in lines:
        if not line:
            flush()
            continue
        marked = _marked(line)
        if not structured or marked:
            flush()
        current.append(_STEP_MARKER.sub("", line, count=1) if marked else line)
    flush()
    return steps


def normalize_recipe_tags(tags: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in tags:
        tag = js_trim(raw).lower()
        if not tag:
            continue
        if js_length(tag) > 40:
            raise RecipeInputError("Tags must be 40 characters or fewer.")
        if tag in seen:
            continue
        seen.add(tag)
        out.append(tag)
        if len(out) > 20:
            raise RecipeInputError("A recipe can have at most 20 tags.")
    return out


NOT_MEASURED_PHRASES = (
    "to taste",
    "as needed",
    "as required",
    "as desired",
    "for garnish",
    "to garnish",
    "for serving",
    "to serve",
    "optional",
    "pinch",
    "a pinch",
    "dash",
    "a dash",
    "handful",
    "a handful",
    "some",
    "not measured",
)
_NOT_MEASURED = [
    re.compile(r"(^|[^a-z])" + p.replace(" ", f"{JS_WS}+") + r"([^a-z]|\Z)")
    for p in NOT_MEASURED_PHRASES
]


def is_not_measured_note(note: str | None) -> bool:
    text = js_trim(note).lower() if note else ""
    if not text:
        return False
    return any(p.search(text) for p in _NOT_MEASURED)


def note_for_unmeasured(quantity: Quantity | None, note: str | None) -> str | None:
    if quantity is not None:
        return note
    return note if note and js_trim(note) else "to taste"


def to_taste_note(note: str | None) -> str:
    text = js_trim(note) if note else ""
    if text == "":
        return "to taste"
    return text if is_not_measured_note(text) else f"{text}, to taste"


_TO_TASTE_TAIL = re.compile(rf"(^|,{JS_WS}*)to taste\Z", re.I | re.A)


def measured_note(note: str | None) -> str | None:
    text = js_trim(_TO_TASTE_TAIL.sub("", js_trim(note) if note else "", count=1))
    return None if text == "" else text


def per_portion_amount(total: float, yield_portions: float) -> float:
    return round_amount(total / yield_portions)


def amount_for_portion(total: float, yield_portions: float, portions: float) -> float:
    return round_amount(total * (portions / yield_portions))


# ======== gaps, notices and macros

REQUIRED_MACROS = ("calories", "protein_g", "carbs_g", "fat_g")
MACRO_NUTRIENTS = (
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
)
_NUTRIENT_WORD = {
    "calories": "calories",
    "protein_g": "protein",
    "carbs_g": "carbs",
    "fat_g": "fat",
}

type Catalog = Mapping[str, EffectiveFood | Food]


def _food_of(entry: EffectiveFood | Food | None) -> Food | None:
    if entry is None:
        return None
    return entry.food if isinstance(entry, EffectiveFood) else entry


def _usual_of(entry: EffectiveFood | Food | None) -> tuple[str, str] | None:
    if isinstance(entry, EffectiveFood) and entry.product is not None:
        return entry.product.id, entry.product.name
    return None


def food_factors(food: Food | None) -> Factors | None:
    """What a food converts a line with. ``food`` is read as ``effective_food`` leaves
    it, so ``quick_logged`` there says its own numbers, one serving's, are in use
    (``per_serving``)."""
    if food is None:
        return None
    return Factors(
        grams_per_each=food.grams_per_each,
        grams_per_ml=food.grams_per_ml,
        nutrition_basis=food.nutrition_basis,
        per_serving=food.quick_logged,
    )


def nutrition_of(food: Food) -> dict[str, float | None] | None:
    """``nutritionFromCatalogFood``: per 100, or None when it has none of the four."""
    values: dict[str, float | None] = {
        "calories": food.calories,
        "protein_g": food.protein_g,
        "carbs_g": food.carbs_g,
        "fat_g": food.fat_g,
        "fiber_g": food.fiber_g,
        "sugar_g": food.sugar_g,
        "alcohol_g": food.alcohol_g,
    }
    if all(values[k] is None for k in REQUIRED_MACROS):
        return None
    return values


def format_missing_nutrients(missing: Sequence[str]) -> str:
    words = [_NUTRIENT_WORD.get(k, k) for k in missing]
    if not words:
        return ""
    if len(words) == 1:
        return words[0]
    if len(words) == 2:
        return f"{words[0]} and {words[1]}"
    return f"{', '.join(words[:-1])} and {words[-1]}"


def missing_grams_gap(
    display_name: str, unit: str, food: Factors | None
) -> tuple[str, str] | None:
    if not is_quantity_unit(unit):
        return "unknown_unit", f"{display_name}: unknown unit"
    dim = dimension_of(unit)
    if dim == "mass":
        return None
    if to_grams(1, unit, food) is not None:
        return None
    if dim == "count":
        return "missing_grams_per_each", f"{display_name}: set grams per each"
    return "missing_grams_per_ml", f"{display_name}: set grams per millilitre"


NO_NUTRITION_GAP = "no nutrition — add it, or pick a usual product"


def missing_scale_gap(
    display_name: str, unit: str, food: Factors | None
) -> tuple[str, str] | None:
    if food is not None and food.per_serving:
        # The numbers are one serving's: "each" counts, and a weight or volume of them
        # is the gap a food with no numbers gives, never a gap of grams to set.
        if not is_quantity_unit(unit):
            return "unknown_unit", f"{display_name}: unknown unit"
        if unit == "each":
            return None
        return "no_nutrition", f"{display_name}: {NO_NUTRITION_GAP}"
    if food is None or food.nutrition_basis != "100ml":
        return missing_grams_gap(display_name, unit, food)
    if not is_quantity_unit(unit):
        return "unknown_unit", f"{display_name}: unknown unit"
    if nutrition_scale_amount(1, unit, food) is not None:
        return None
    return missing_grams_gap(display_name, unit, food) or (
        "missing_grams_per_ml",
        f"{display_name}: set grams per millilitre",
    )


@dataclass(frozen=True, slots=True)
class Gap:
    ingredient_id: str
    display_name: str
    food_id: str | None
    reason: str
    missing: tuple[str, ...]
    usual: tuple[str, str] | None
    message: str


def ingredient_gaps(
    ingredient: Ingredient, entry: EffectiveFood | Food | None
) -> list[Gap]:
    """``recipeIngredientGaps``."""
    usual = _usual_of(entry)

    def gap(reason: str, missing: Sequence[str], message: str) -> Gap:
        return Gap(
            ingredient.id,
            ingredient.display_name,
            ingredient.food_id,
            reason,
            tuple(missing),
            usual,
            message,
        )

    if ingredient.quantity is None:
        taste = (js_trim(ingredient.note) if ingredient.note else "") or "to taste"
        return [
            gap(
                "no_amount",
                REQUIRED_MACROS,
                f"{ingredient.display_name} has no amount ({taste}), so it isn't counted.",
            )
        ]
    food = _food_of(entry)
    if not ingredient.food_id or food is None:
        return [gap("no_food", (), f"{ingredient.display_name}: not linked to a food")]
    gaps: list[Gap] = []
    nutrition = nutrition_of(food)
    if nutrition is None:
        gaps.append(
            gap(
                "no_nutrition",
                (),
                f"{ingredient.display_name}: no nutrition — its usual product, "
                f"{usual[1]}, has none either"
                if usual
                else f"{ingredient.display_name}: {NO_NUTRITION_GAP}",
            )
        )
    else:
        missing = [k for k in REQUIRED_MACROS if nutrition[k] is None]
        if missing:
            gaps.append(
                gap(
                    "partial_nutrition",
                    missing,
                    f"{ingredient.display_name}: missing "
                    f"{format_missing_nutrients(missing)}",
                )
            )
    grams = missing_scale_gap(
        ingredient.display_name, ingredient.quantity.unit, food_factors(food)
    )
    if grams and not any(g.reason == grams[0] for g in gaps):
        gaps.append(gap(grams[0], (), grams[1]))
    return gaps


NOTICE_SEVERITY: dict[str, str] = {
    "recipe.allergen": "block",
    "recipe.no_food": "warn",
    "recipe.no_amount": "info",
    "recipe.no_nutrition": "warn",
    "recipe.partial_nutrition": "warn",
    "recipe.unknown_unit": "warn",
    "recipe.missing_grams_per_each": "warn",
    "recipe.missing_grams_per_ml": "warn",
    "plan.missing_ingredient": "warn",
}
_SEVERITY_ORDER = {"block": 0, "warn": 1, "info": 2}


@dataclass(frozen=True, slots=True)
class Notice:
    code: str
    subject_kind: str
    subject_id: str
    params: dict[str, Any]
    related: tuple[kitchen.Related, ...] = ()
    recipe_id: str | None = None

    @property
    def severity(self) -> str:
        return NOTICE_SEVERITY[self.code]


def sort_notices(notices: Iterable[Notice]) -> list[Notice]:
    return sorted(notices, key=lambda n: _SEVERITY_ORDER[n.severity])


def gap_notice(recipe_id: str, g: Gap, ingredient: Ingredient | None = None) -> Notice:
    params: dict[str, Any] = {"name": g.display_name}
    if g.food_id is not None:
        params["foodId"] = g.food_id
    if g.reason == "partial_nutrition" and g.missing:
        params["missing"] = list(g.missing)
    if g.reason == "no_amount" and ingredient is not None:
        params["taste"] = (
            js_trim(ingredient.note) if ingredient.note else ""
        ) or "to taste"
    return Notice(
        code=f"recipe.{g.reason}",
        subject_kind="recipe_ingredient",
        subject_id=g.ingredient_id,
        params=params,
        related=(kitchen.Related("food", g.usual[0], g.usual[1]),) if g.usual else (),
        recipe_id=recipe_id,
    )


def ingredient_notices(
    recipe_id: str, ingredient: Ingredient, entry: EffectiveFood | Food | None
) -> list[Notice]:
    return [
        gap_notice(recipe_id, g, ingredient) for g in ingredient_gaps(ingredient, entry)
    ]


def recipe_notices(
    recipe_id: str, ingredients: Iterable[Ingredient], catalog: Catalog
) -> list[Notice]:
    out: list[Notice] = []
    for ingredient in ingredients:
        entry = catalog.get(ingredient.food_id) if ingredient.food_id else None
        out.extend(ingredient_notices(recipe_id, ingredient, entry))
    return out


def notice_sentence(n: Notice) -> str:
    p = n.params
    name = _js_string(p.get("name"))
    if n.code in ("recipe.allergen", "grocery.allergen"):
        label = kitchen.format_allergen_list(list(p.get("allergens") or []))
        return f"Contains {label} — {', '.join(r.name for r in n.related)}."
    if n.code == "recipe.no_food":
        return f"{name}: not linked to a food"
    if n.code == "recipe.no_amount":
        taste = p.get("taste")
        return (
            f"{name} has no amount "
            f"({'to taste' if taste is None else _js_string(taste)}), so it isn't counted."
        )
    if n.code == "recipe.no_nutrition":
        usual = n.related[0].name if n.related else None
        return (
            f"{name}: no nutrition — its usual product, {usual}, has none either"
            if usual
            else f"{name}: no nutrition — add it, or pick a usual product"
        )
    if n.code == "recipe.partial_nutrition":
        return (
            f"{name}: missing {format_missing_nutrients(list(p.get('missing') or []))}"
        )
    if n.code == "recipe.unknown_unit":
        return f"{name}: unknown unit"
    if n.code == "recipe.missing_grams_per_each":
        return f"{name}: set grams per each"
    if n.code == "recipe.missing_grams_per_ml":
        return f"{name}: set grams per millilitre"
    return plan_missing_sentence(n)


_WEEKDAYS_SHORT = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def weekday_short_utc(day: str) -> str:
    return _WEEKDAYS_SHORT[datetime.fromisoformat(day[:10]).weekday()]


def _digest(n: Notice) -> dict[str, Any]:
    p = n.params
    if n.code in ("recipe.allergen", "grocery.allergen"):
        allergens = list(p.get("allergens") or [])
        return {
            "title": allergens[0] if allergens else "Allergen",
            "detail": ", ".join(r.name for r in n.related) or None,
            "detail_tone": None,
            "group_key": "household",
            "group_label": "Household",
            "dot_tone": "over",
        }
    if n.code == "plan.missing_ingredient":
        return plan_missing_digest(n)
    title = p["name"] if isinstance(p.get("name"), str) else "Item"
    recipe_name = p["recipeName"] if isinstance(p.get("recipeName"), str) else "Recipe"
    planned_on = p["plannedOn"] if isinstance(p.get("plannedOn"), str) else ""
    detail: str | None = recipe_name
    if planned_on:
        detail = f"{weekday_short_utc(planned_on)} · {recipe_name.lower()}"
    if n.code == "recipe.no_amount":
        taste = p["taste"] if isinstance(p.get("taste"), str) else "to taste"
        detail = f"{taste} — {recipe_name}"
    elif n.code == "recipe.partial_nutrition":
        detail = (
            f"{format_missing_nutrients(list(p.get('missing') or []))} — {recipe_name}"
        )
    elif n.code == "recipe.unknown_unit":
        detail = f"unknown unit — {recipe_name}"
    elif n.code in ("recipe.missing_grams_per_each", "recipe.missing_grams_per_ml"):
        detail = f"missing conversion — {recipe_name}"
    return {
        "title": title,
        "detail": detail,
        "detail_tone": None,
        "group_key": "recipe_gaps",
        "group_label": "Missing for planned meals" if planned_on else "Recipes",
        "dot_tone": "warn" if n.severity == "warn" else "dim",
    }


def notice_to_wire(n: Notice) -> dict[str, Any]:
    """``noticeToWire`` for the recipe codes (none is dismissible but the missing-food one)."""
    digest = _digest(n)
    if n.code == "plan.missing_ingredient":
        return plan_missing_wire(n, digest)
    return {
        "code": n.code,
        "severity": n.severity,
        "subject": {
            "kind": n.subject_kind,
            "id": n.subject_id,
            "recipe_id": n.recipe_id if n.subject_kind == "recipe_ingredient" else None,
        },
        "related": [{"kind": r.kind, "id": r.id, "name": r.name} for r in n.related],
        "message": notice_sentence(n),
        "action": {"label": "Pick usual product"}
        if n.code == "recipe.no_nutrition"
        else None,
        "title": digest["title"],
        "detail": digest["detail"],
        "group_key": digest["group_key"],
        "group_label": digest["group_label"],
        "dot_tone": digest["dot_tone"],
        "detail_tone": digest["detail_tone"],
        "can_dismiss": False,
        "dismiss_label": "Dismiss",
        "dismiss": None,
    }


def macros_for_person(
    ingredients: Iterable[Ingredient],
    yield_portions: float,
    portion_count: float,
    catalog: Catalog,
) -> dict[str, Any]:
    """``macrosForPerson``: an ingredient with any notice makes the sum incomplete and
    adds nothing; the eaten share is exact and the totals round to 0.1 at the end."""
    has_gaps = False
    total: dict[str, float | None] = dict.fromkeys(MACRO_NUTRIENTS)
    for ingredient in ingredients:
        entry = catalog.get(ingredient.food_id) if ingredient.food_id else None
        if ingredient_gaps(ingredient, entry):
            has_gaps = True
            continue
        if ingredient.quantity is None:
            continue
        # No gap: the food is in the catalog and has its nutrition.
        food = cast(Food, _food_of(entry))
        nutrition = cast(dict[str, float | None], nutrition_of(food))
        eaten = ingredient.quantity.amount * (portion_count / yield_portions)
        scale = nutrition_scale_amount(
            eaten, ingredient.quantity.unit, food_factors(food)
        )
        if scale is None:
            continue
        factor = scale / 100
        for key in MACRO_NUTRIENTS:
            value = nutrition[key]
            if value is None:
                continue
            total[key] = (total[key] or 0) + value * factor
    out: dict[str, Any] = {
        key: None if total[key] is None else round_amount(cast(float, total[key]))
        for key in MACRO_NUTRIENTS
    }
    out["incomplete"] = has_gaps
    return out


# ======== the check (``verifyRecipe``)


def is_draft(recipe: Recipe) -> bool:
    return recipe.verification == "unverified"


def draft_expiry_from(now_ms: float) -> str:
    return iso_string(now_ms + RECIPE_DRAFT_DAYS * 24 * 60 * 60 * 1000)


def _amount_ok(ingredient: Ingredient) -> bool:
    return ingredient.quantity is not None or is_not_measured_note(ingredient.note)


def _needs_macros_problem(
    line: Ingredient, short: foods.ShortFood, *, archived: bool, in_version: bool
) -> Problem:
    """What a line's food lacks, naming the row to fill as ``needs_macros`` does: a line
    that is not named as that row is (a usual product, or a food a merge put in) says
    its own name first. Only ways that exist are offered: the numbers go on that row,
    or the line takes another food or goes (nothing restores an archived food). A line
    in a person's own version is theirs, or the household owner's, to swap or remove."""
    name = line.display_name
    same = foods.normalize_food_name(name) == foods.normalize_food_name(short.label)
    lead = (
        f"{name} needs its {short.words}."
        if same
        else f"{name}: {short.label} needs its {short.words}."
    )
    if archived and in_version:
        return Problem(
            "ingredient_no_macros",
            f"{lead} It is archived, and the line is in a person's own version of the "
            "recipe: that person or the household's owner can swap it to another food "
            "or remove it.",
            line.id,
            None,
        )
    if archived:
        return Problem(
            "ingredient_no_macros",
            f"{lead} It is archived. Swap the line to another food or remove it.",
            line.id,
            None,
        )
    fill = (
        "Give the food its numbers"
        if short.of is None
        else "Give that product its numbers"
    )
    by = (
        "the person whose version it is or the household's owner can swap the line to "
        "another food"
        if in_version
        else "swap the line to another food"
    )
    return Problem("ingredient_no_macros", f"{lead} {fill}, or {by}.", line.id, None)


def _recorded_lines(import_row: RecipeImport) -> dict[str, list[Problem]]:
    """What the import row recorded of each unresolved line, by the line's trimmed
    text, in the order recorded: the recorded problems are the only place a line's
    kind, and what a line not found was read as, are kept, and a row written before
    kinds existed records none (every such line reads as one that could not be read).
    The nth line of a text takes the nth recorded problem of that text; equal texts
    are always the same kind in an import, but two lines read differently can make
    the same words, so this decides which read is whose."""
    recorded: dict[str, list[Problem]] = {}
    for p in import_row.problems:
        if p.code == "unresolved_lines" and p.line is not None:
            recorded.setdefault(p.line, []).append(p)
    return recorded


def verify_recipe(
    recipe: Recipe,
    ingredients: Sequence[Ingredient],
    import_row: RecipeImport | None,
    *,
    short_foods: Mapping[str, foods.ShortFood] | None = None,
    archived_food_ids: frozenset[str] = frozenset(),
    variant_lines: Sequence[Ingredient] = (),
) -> list[Problem]:
    """The check. ``short_foods`` are the foods whose numbers hold fewer than four
    macros (by food id, each as ``short_food_of`` describes it) and ``variant_lines``
    the lines a person's version of the recipe changes or adds; the caller that checks
    a draft while ``strict-macros`` is on works them out (this loads nothing). They
    make ``ingredient_no_macros`` for a draft's measured lines, never for a to-taste
    line and never for a saved recipe."""
    problems: list[Problem] = []
    if not js_trim(recipe.name):
        problems.append(Problem("no_name", "Add a recipe name.", None, None))
    if not ingredients:
        problems.append(
            Problem("no_ingredients", "Add at least one ingredient.", None, None)
        )
    for ingredient in ingredients:
        if not ingredient.food_id:
            problems.append(
                Problem(
                    "ingredient_no_food",
                    f"{ingredient.display_name} is not linked to a food.",
                    ingredient.id,
                    None,
                )
            )
        if not _amount_ok(ingredient):
            problems.append(
                Problem(
                    "ingredient_no_amount",
                    f'{ingredient.display_name} has no amount. Add one, or note "to taste".',
                    ingredient.id,
                    None,
                )
            )
    if import_row:
        recorded = _recorded_lines(import_row)
        for line in import_row.unresolved_lines:
            trimmed = js_trim(line)
            if not trimmed:
                continue
            seen = recorded.get(trimmed)
            kept = seen.pop(0) if seen else None
            if kept is not None and kept.reason == NOT_FOUND:
                problems.append(not_found_problem(trimmed, kept.read))
                continue
            problems.append(unreadable_problem(trimmed))
    if not recipe_steps(recipe.instructions):
        problems.append(Problem("no_instructions", "Add the steps.", None, None))
    if short_foods and is_draft(recipe):
        named: set[tuple[str, str]] = set()
        for in_version, lines in ((False, ingredients), (True, variant_lines)):
            for line in lines:
                short = short_foods.get(line.food_id or "")
                if line.quantity is None or short is None or not line.food_id:
                    continue
                if (line.id, line.food_id) in named:
                    continue
                named.add((line.id, line.food_id))
                problems.append(
                    _needs_macros_problem(
                        line,
                        short,
                        archived=line.food_id in archived_food_ids,
                        in_version=in_version,
                    )
                )
    return problems


def _problem_key(p: Problem) -> str:
    return f"{p.code}:{p.ingredient_id or ''}:{p.line or ''}"


class RecipeEditBreaksCheckError(RecipeInputError):
    def __init__(self, problems: Sequence[Problem]) -> None:
        super().__init__(
            "That change would break this saved recipe: "
            + " ".join(p.message for p in problems)
        )
        self.problems = list(problems)


def assert_edit_keeps_check(
    before: tuple[Recipe, Sequence[Ingredient]],
    after: tuple[Recipe, Sequence[Ingredient]],
    import_row: RecipeImport | None,
) -> None:
    if is_draft(before[0]):
        return
    had = {_problem_key(p) for p in verify_recipe(before[0], before[1], import_row)}
    added = [
        p
        for p in verify_recipe(after[0], after[1], import_row)
        if _problem_key(p) not in had
    ]
    if added:
        raise RecipeEditBreaksCheckError(added)


# ======== the store: one ``run`` per TypeScript store call


class Db:
    """``liveRecipesStore`` and ``liveRecipeVariantsStore`` for one caller. Each
    method runs in its own transaction, or in the caller's open one (an edit lock)."""

    def __init__(self, actor: Actor | None, tx: Tx | None = None) -> None:
        self.actor = actor
        self._fixed = tx

    @asynccontextmanager
    async def tx(self) -> AsyncGenerator[Tx]:
        """The caller's transaction: a guarded write's own (``rec.tx``), else
        ``run(actor)``, which joins an open one of the same caller."""
        if self._fixed is not None:
            yield self._fixed
            return
        if self.actor is None:
            raise RuntimeError("a store without a caller needs its transaction")
        async with run(self.actor) as tx:
            yield tx

    # -- recipes

    async def list_recipes(
        self, household_id: str, verification: str = "verified"
    ) -> list[Recipe]:
        async with self.tx() as tx:
            rows = await repo.list_recipes(tx, household_id, verification)
        return [recipe_from_row(r) for r in rows]

    async def list_expired_drafts(
        self, household_id: str, now_ms: float
    ) -> list[Recipe]:
        async with self.tx() as tx:
            rows = await repo.list_expired_drafts(tx, household_id, iso_string(now_ms))
        return [recipe_from_row(r) for r in rows]

    async def get_recipe(self, household_id: str, recipe_id: str) -> Recipe | None:
        if not repo.is_uuid(recipe_id):
            return None
        async with self.tx() as tx:
            row = await repo.get_recipe(tx, household_id, recipe_id)
        return None if row is None else recipe_from_row(row)

    async def insert_recipe(self, recipe: Recipe) -> Recipe:
        async with self.tx() as tx:
            return recipe_from_row(await repo.insert_recipe(tx, recipe_to_row(recipe)))

    async def update_recipe(self, recipe: Recipe) -> Recipe | None:
        async with self.tx() as tx:
            row = await repo.update_recipe(tx, recipe_to_row(recipe), now_iso())
        return None if row is None else recipe_from_row(row)

    async def delete_recipe(self, household_id: str, recipe_id: str) -> bool:
        async with self.tx() as tx:
            await _lock_for_delete(tx, household_id, recipe_id)
            return await repo.delete_recipe(
                tx, household_id, recipe_id, draft_only=False
            )

    async def delete_draft(self, household_id: str, recipe_id: str) -> bool:
        async with self.tx() as tx:
            await _lock_for_delete(tx, household_id, recipe_id)
            return await repo.delete_recipe(
                tx, household_id, recipe_id, draft_only=True
            )

    async def promote_draft(self, household_id: str, recipe_id: str) -> bool:
        async with self.tx() as tx:
            return await repo.promote_draft(tx, household_id, recipe_id)

    async def find_by_source_url(
        self, household_id: str, urls: Sequence[str]
    ) -> Recipe | None:
        async with self.tx() as tx:
            row = await repo.find_by_source_url(tx, household_id, urls)
        return None if row is None else recipe_from_row(row)

    # -- ingredients

    async def list_ingredients(
        self, household_id: str, recipe_id: str
    ) -> list[Ingredient]:
        async with self.tx() as tx:
            rows = await repo.list_ingredients(tx, household_id, recipe_id)
        return [ingredient_from_row(r) for r in rows]

    async def list_household_ingredients(self, household_id: str) -> list[Ingredient]:
        async with self.tx() as tx:
            rows = await repo.list_household_ingredients(tx, household_id)
        return [ingredient_from_row(r) for r in rows]

    async def insert_ingredient(self, ingredient: Ingredient) -> Ingredient:
        async with self.tx() as tx:
            row = await repo.insert_ingredient(tx, ingredient_to_row(ingredient))
        return ingredient_from_row(row)

    async def update_ingredient(
        self, ingredient: Ingredient, columns: Iterable[str]
    ) -> Ingredient | None:
        """Writes ``columns`` of ``ingredient`` and nothing else, so a column another
        write changed meanwhile (a merge's ``food_id``) is never written back."""
        row = ingredient_to_row(ingredient)
        async with self.tx() as tx:
            saved = await repo.update_ingredient(
                tx,
                ingredient.household_id,
                ingredient.recipe_id,
                ingredient.id,
                {c: row[c] for c in columns},
            )
        return None if saved is None else ingredient_from_row(saved)

    async def hold_food(self, household_id: str, food_id: str) -> None:
        """Step 0 for a recipe write, after the recipe row: a key-share lock on the
        food a line or version row is filed under, then the food read again. One
        merged away or archived meanwhile is "Unknown food.", as a write made after
        the merge is; the line is never filed under it."""
        async with self.tx() as tx:
            live = await FoodsStore(tx).lock_foods(household_id, {food_id: "key share"})
        if not live.get(food_id):
            raise RecipeInputError("Unknown food.")

    async def delete_ingredient(self, household_id: str, ingredient_id: str) -> bool:
        async with self.tx() as tx:
            return await repo.delete_ingredient(tx, household_id, ingredient_id)

    # -- portions, imports, favourites

    async def get_portion(
        self, household_id: str, recipe_id: str, user_id: str
    ) -> Portion | None:
        async with self.tx() as tx:
            row = await repo.get_portion(tx, household_id, recipe_id, user_id)
        return None if row is None else portion_from_row(row)

    async def upsert_portion(self, portion: Portion) -> Portion:
        """The recipe row first (key share): one deleted since the caller read it is
        "Unknown recipe.", as a portion set after the delete is."""
        async with self.tx() as tx:
            if not await repo.hold_recipe(tx, portion.household_id, portion.recipe_id):
                raise RecipeInputError("Unknown recipe.")
            row = await repo.upsert_portion(
                tx,
                {
                    "recipe_id": portion.recipe_id,
                    "household_id": portion.household_id,
                    "user_id": portion.user_id,
                    "portion_count": portion.portion_count,
                },
            )
        return portion_from_row(row)

    async def get_import(
        self, household_id: str, recipe_id: str
    ) -> RecipeImport | None:
        async with self.tx() as tx:
            row = await repo.get_import(tx, household_id, recipe_id)
        return None if row is None else import_from_row(row)

    async def list_imports(self, household_id: str) -> list[RecipeImport]:
        async with self.tx() as tx:
            rows = await repo.list_imports(tx, household_id)
        return [import_from_row(r) for r in rows]

    async def upsert_import(self, row: RecipeImport) -> RecipeImport:
        async with self.tx() as tx:
            return import_from_row(await repo.upsert_import(tx, import_to_row(row)))

    async def add_dismissed_mention(
        self, household_id: str, recipe_id: str, key: str
    ) -> bool:
        async with self.tx() as tx:
            return await repo.add_dismissed_mention(tx, household_id, recipe_id, key)

    async def record_problems(
        self, household_id: str, recipe_id: str, problems: Sequence[Problem]
    ) -> None:
        async with self.tx() as tx:
            await repo.record_problems(
                tx, household_id, recipe_id, [problem_to_json(p) for p in problems]
            )

    async def set_favourite(
        self, household_id: str, user_id: str, recipe_id: str, on: bool
    ) -> bool:
        async with self.tx() as tx:
            return await repo.set_favourite(tx, household_id, user_id, recipe_id, on)

    async def list_favourites(self, household_id: str, user_id: str) -> list[str]:
        async with self.tx() as tx:
            return await repo.list_favourites(tx, household_id, user_id)

    async def recipe_activity(self, household_id: str) -> dict[str, float]:
        async with self.tx() as tx:
            rows = await repo.recipe_activity(tx, household_id)
        out: dict[str, float] = {}
        for r in rows:
            ms = parse_ms(str(r["activity_at"]))
            out[str(r["id"])] = math.nan if ms is None else float(ms)
        return out

    # -- versions

    async def list_overrides(self, household_id: str, recipe_id: str) -> list[Override]:
        if not repo.is_uuid(recipe_id):
            return []
        async with self.tx() as tx:
            rows = await repo.list_overrides(tx, household_id, recipe_id)
        return [override_from_row(r) for r in rows]

    async def list_overrides_for_recipes(
        self, household_id: str, recipe_ids: Sequence[str]
    ) -> list[Override]:
        if not recipe_ids:
            return []
        async with self.tx() as tx:
            rows = await repo.list_overrides_for_recipes(tx, household_id, recipe_ids)
        return [override_from_row(r) for r in rows]

    async def list_overrides_by_food(
        self, household_id: str, food_id: str
    ) -> list[Override]:
        if not repo.is_uuid(food_id):
            return []
        async with self.tx() as tx:
            rows = await repo.list_overrides_by_food(tx, household_id, food_id)
        return [override_from_row(r) for r in rows]

    async def save_override(
        self, given: NewOverride, *, named_food: bool = True
    ) -> Override:
        """``saveOverride``: the align lock shared; a row on a base ingredient merges
        with the person's earlier one under that ingredient's version lock.
        ``named_food`` is a food the person picked, refused when it was merged away
        meanwhile; an align rewriting another person's row only locks theirs."""
        async with self.tx() as tx:
            with failing_as("save recipe version"):
                await repo.lock_versions(tx, given.recipe_id)
                # The lock order: the recipe, then the food the row is filed
                # under, then the base line it is about, then the person's row
                # itself. A recipe or line deleted since the caller read it is
                # refused as a change sent after the delete is.
                if not await repo.hold_recipe(tx, given.household_id, given.recipe_id):
                    raise RecipeInputError("Unknown recipe.")
                if given.food_id is not None and named_food:
                    await self.hold_food(given.household_id, given.food_id)
                elif given.food_id is not None:
                    await repo.key_share_foods(
                        tx, given.household_id, frozenset({given.food_id})
                    )
                if given.ingredient_id is not None and not await repo.hold_ingredient(
                    tx, given.household_id, given.recipe_id, given.ingredient_id
                ):
                    raise RecipeInputError(UNKNOWN_BASE_INGREDIENT)
                row = given
                if given.ingredient_id is not None:
                    earlier = await repo.read_override_for_ingredient(
                        tx,
                        given.household_id,
                        given.recipe_id,
                        given.user_id,
                        given.ingredient_id,
                    )
                    row = merge_with_earlier(
                        None if earlier is None else override_from_row(earlier), given
                    )
                saved = await repo.insert_override(
                    tx,
                    {
                        "id": row.id or new_id(),
                        "household_id": row.household_id,
                        "recipe_id": row.recipe_id,
                        "user_id": row.user_id,
                        "ingredient_id": row.ingredient_id,
                        "action": row.action,
                        "amount": row.amount,
                        "unit": row.unit,
                        "food_id": row.food_id,
                        "display_name": row.display_name,
                    },
                )
        return override_from_row(saved)

    async def delete_override(
        self, household_id: str, recipe_id: str, user_id: str, ref: str
    ) -> bool:
        if not repo.is_uuid(ref):
            return False
        async with self.tx() as tx:
            return await repo.delete_override(tx, household_id, recipe_id, user_id, ref)

    async def clear_variant(
        self, household_id: str, recipe_id: str, user_id: str
    ) -> int:
        async with self.tx() as tx:
            await repo.lock_versions(tx, recipe_id)
            if await repo.hold_recipe(tx, household_id, recipe_id):
                await hold_recipe_foods(tx, household_id, [recipe_id])
            return await repo.clear_variant(tx, household_id, recipe_id, user_id)


async def hold_recipe_foods(
    tx: Tx, household_id: str, recipe_ids: Sequence[str]
) -> frozenset[str]:
    """Step 0 for a write holding these recipes: a key-share lock on every food
    their lines and versions are filed under, before any line or version row is
    touched. A merge locks its foods and then repoints those rows, so a write that
    touched two of them before the food (a reorder, a delete's cascade, a reset)
    would cross it. The set is read without a lock and read again once held
    (``lock_until_stable``): a line a merge moved to its kept food meanwhile
    brings that food in, in id order. Only a merge or an archive waits."""

    async def plan() -> frozenset[str]:
        return await repo.foods_named_by_recipes(tx, household_id, recipe_ids)

    async def lock(ids: frozenset[str]) -> None:
        await repo.key_share_foods(tx, household_id, ids)

    return await lock_until_stable(tx, plan, lock, widen_set)


async def hold_resolved_foods[T](
    tx: Tx,
    household_id: str,
    resolve: Callable[[], Awaitable[T]],
    food_ids: Callable[[T], Iterable[str]],
) -> T:
    """Step 0 for a write that files new rows under foods it finds by name, id or
    barcode (an import's lines): a key-share lock on each food ``resolve`` found,
    then ``resolve`` read again (``lock_until_stable``). A merge holding one is
    waited for, and the lines are then found again: a name the merge moved to its
    kept food finds that one, a food deleted meanwhile is made again, and an id
    whose food went is "Unknown food.", each as an import made after it. So a line
    is never filed under a food merged away, and a food deleted meanwhile never
    reaches the foreign key. Returns the last resolution, read with every food it
    names held."""
    latest: list[T] = []

    async def plan() -> frozenset[str]:
        got = await resolve()
        latest[:] = [got]
        return frozenset(f for f in food_ids(got) if f)

    async def lock(ids: frozenset[str]) -> None:
        await repo.key_share_foods(tx, household_id, ids)

    await lock_until_stable(tx, plan, lock, widen_set)
    return latest[-1]


async def hold_import_names(tx: Tx, household_id: str, names: Iterable[str]) -> None:
    """The names an import may make a food under, each held by an advisory lock in
    one fixed order (normalized name, as ``foods_household_name_uniq`` keys them),
    before it resolves its lines in their own order. Two imports at once that make
    the same new foods in opposite orders would each hold one name on that unique
    index while waiting for the other's (a deadlock, "Try again"); holding the
    names first, in order, makes the second wait for the first and then find its
    foods, so both go through as d9caf985's one-by-one writes did. A write that
    makes one food by name never waits on a second, so it needs no such lock."""
    keys = sorted({foods.normalize_food_name(js_trim(n)) for n in names} - {""})
    for key in keys:
        await advisory_xact_lock(tx, f"food-name:{household_id}:{key}")


@dataclass(frozen=True, slots=True)
class FoodNumbers:
    """A person's recipe write checks the foods it names for all four macros
    (``foods.require_numbers``), and saves ``macros`` on one that is short. Held only
    inside ``checking_numbers``' transaction."""

    macros: foods.MacroFields | None = None


@asynccontextmanager
async def checking_numbers(
    db: Db, household_id: str, macros: foods.MacroFields | None
) -> AsyncGenerator[FoodNumbers | None]:
    """The person's add or edit of a line, while ``strict-macros`` is on or when it
    came with ``macros``: one transaction around the whole write (the food it makes,
    the numbers it saves and the line), so a refusal leaves nothing behind, and the
    recipes that read a food whose numbers it saved follow once it has committed.
    Yields what the write must pass on (``numbers=``), or ``None`` (and opens nothing)
    when the write is not checked, which is how it ran before."""
    actor = db.actor
    if actor is None or (
        macros is None and not await foods.strict_macros_on(household_id)
    ):
        yield None
        return
    try:
        async with run(actor):
            yield FoodNumbers(macros)
    finally:
        await recipe_follow.after_food_write(actor, household_id, [])


async def hold_recipe_and_checked_foods(
    tx: Tx,
    household_id: str,
    recipe_ids: Sequence[str],
    wanted: Callable[[], Awaitable[Iterable[str]]],
) -> None:
    """``hold_recipe_foods`` with the foods the write checks (``wanted``, read without
    a lock) in the same run: the recipe's foods ``key share`` and the checked ones
    (and their usual products) ``no key update``, every one in id order in one step,
    so a food is never taken after one that sorts above it."""
    store = FoodsStore(tx)

    async def plan() -> dict[str, FoodLock]:
        locks = await foods.numbers_locks(store, household_id, await wanted())
        for food_id in await repo.foods_named_by_recipes(tx, household_id, recipe_ids):
            locks.setdefault(food_id, "key share")
        return locks

    await foods.lock_foods_until_stable(store, household_id, plan)


async def with_recipe_lock[T](
    db: Db,
    household_id: str,
    recipe_id: str,
    fn: Callable[[], Awaitable[T]],
    *,
    resnapshot: bool = True,
    counted: list[int] | None = None,
    check_foods: Callable[[], Awaitable[Iterable[str]]] | None = None,
) -> T:
    """The recipe's edit lock (``withRecipeLock``): its align lock shared, its row,
    then the foods its lines and versions name (``hold_recipe_foods``), in the
    api's lock order, before ``fn`` reads or writes anything. After ``fn`` the
    recipe's meals dated today or later are re-snapshotted in the same transaction
    (``resnapshot_recipe_meals``), so an edit that fails there is refused whole; a
    write that cannot change a macro passes ``resnapshot=False``. ``counted``, when
    given, gets how many meal items that re-snapshot changed. ``check_foods`` names
    the foods the write checks for numbers: they are locked with the recipe's, in
    the same step (``hold_recipe_and_checked_foods``)."""
    async with db.tx() as tx:
        await repo.lock_recipe_for_edit(tx, household_id, recipe_id)
        if repo.is_uuid(recipe_id):
            if check_foods is None:
                await hold_recipe_foods(tx, household_id, [recipe_id])
            else:
                await hold_recipe_and_checked_foods(
                    tx, household_id, [recipe_id], check_foods
                )
        result = await fn()
        if resnapshot and repo.is_uuid(recipe_id):
            changed = await resnapshot_recipe_meals(tx, household_id, [recipe_id])
            if counted is not None:
                counted.append(changed)
        return result


async def _lock_for_delete(tx: Tx, household_id: str, recipe_id: str) -> None:
    """A delete's locks before its cascade takes the lines and versions: the
    recipe ``for update`` (its align lock shared first), then their foods."""
    if repo.is_uuid(recipe_id):
        await repo.lock_recipes_for_delete(tx, household_id, [recipe_id])
        await hold_recipe_foods(tx, household_id, [recipe_id])


async def with_foods[T](db: Db, fn: Callable[[FoodsStore], Awaitable[T]]) -> T:
    """A ``liveFoodsStore`` call: its own transaction, or the caller's open one."""
    async with db.tx() as tx:
        return await fn(FoodsStore(tx))


# ======== recipes


async def require_recipe(db: Db, household_id: str, recipe_id: str) -> Recipe:
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None:
        raise RecipeInputError("Unknown recipe.")
    return recipe


async def create_recipe(
    db: Db,
    *,
    household_id: str,
    creator_id: str,
    name: str,
    yield_portions: float,
    instructions: str | None = None,
    source_url: str | None = None,
    tags: Sequence[str] | None = None,
    notes: str | None = None,
    prep_minutes: float | None = None,
    cook_minutes: float | None = None,
    verification: Verification = "verified",
    draft_expires_at: str | None = None,
) -> Recipe:
    trimmed = js_trim(name)
    if not trimmed:
        raise RecipeInputError("Enter a recipe name.")
    checked_yield = parse_yield(yield_portions)
    stamp = now_iso()
    return await db.insert_recipe(
        Recipe(
            id=new_id(),
            household_id=household_id,
            creator_id=creator_id,
            name=trimmed,
            yield_portions=checked_yield,
            instructions=parse_optional_text(instructions, "Instructions", 20_000),
            source_url=parse_source_url(source_url),
            tags=tuple(normalize_recipe_tags(tags or [])),
            notes=parse_optional_text(notes, "Notes", 5_000),
            prep_minutes=parse_optional_minutes(prep_minutes, "prep time"),
            cook_minutes=parse_optional_minutes(cook_minutes, "cook time"),
            verification=verification,
            draft_expires_at=draft_expires_at,
            updated_at=stamp,
        )
    )


def assert_can_delete(recipe: Recipe, user_id: str, is_owner: bool) -> None:
    if recipe.creator_id != user_id and not is_owner:
        raise RecipeForbiddenError(
            "Only the creator or household owner can delete this recipe."
        )


async def verify_loaded_recipe(
    db: Db,
    household_id: str,
    recipe: Recipe,
    ingredients: Sequence[Ingredient],
    import_row: RecipeImport | None,
) -> list[Problem]:
    """``verify_recipe`` for a caller that checks a recipe it may be saving: a draft,
    while ``strict-macros`` is on, also has its measured lines' foods (and the foods a
    person's version puts in) looked at, and the ones short of a macro are passed on.
    A saved recipe, and a draft with the flag off, read nothing more."""
    if not is_draft(recipe) or not await foods.strict_macros_on(household_id):
        return verify_recipe(recipe, ingredients, import_row)
    overrides = await db.list_overrides(household_id, recipe.id)
    variant_lines: list[Ingredient] = []
    for user_id in dict.fromkeys(o.user_id.lower() for o in overrides):
        variant_lines.extend(
            v.line
            for v in variant_for(recipe.id, ingredients, overrides, user_id).lines
            if v.change is not None
        )
    wanted = [
        line.food_id
        for line in (*ingredients, *variant_lines)
        if line.quantity is not None and line.food_id
    ]
    named = (
        await with_foods(
            db, lambda store: foods.effective_foods_by_ids(store, household_id, wanted)
        )
        if wanted
        else {}
    )
    short = {
        food_id: lacking
        for food_id, eff in named.items()
        if eff.food.kind != "supply" and (lacking := foods.short_food_of(eff))
    }
    return verify_recipe(
        recipe,
        ingredients,
        import_row,
        short_foods=short,
        archived_food_ids=frozenset(
            i for i in short if named[i].food.archived_at is not None
        ),
        variant_lines=variant_lines,
    )


async def problems_to_show(
    db: Db,
    household_id: str,
    recipe: Recipe,
    ingredients: Sequence[Ingredient],
    import_row: RecipeImport | None,
) -> list[Problem]:
    """The problems a reader shows. A saved recipe shows what it recorded. A draft shows
    what Save would answer now (``verify_loaded_recipe``), because what the check
    depends on (a food's numbers, a merge, the usual, the flag) changes outside the
    recipe and a recorded problem goes stale. A draft with an import row, read while
    the flag is off, keeps what it recorded (less the numbers problem a flag that was
    on recorded), so that read adds no food or version read; one with no row (a
    share's) has nothing recorded and is always checked."""
    recorded = list(import_row.problems) if import_row else []
    if not is_draft(recipe):
        return recorded
    if import_row is not None and not await foods.strict_macros_on(household_id):
        return [p for p in recorded if p.code != "ingredient_no_macros"]
    return await verify_loaded_recipe(db, household_id, recipe, ingredients, import_row)


async def recheck_recipe(
    db: Db, household_id: str, recipe_id: str
) -> tuple[list[Problem], Verification]:
    """``recheckRecipe``: run the check and record its problems on the import row."""

    async def body() -> tuple[list[Problem], Verification]:
        recipe = await db.get_recipe(household_id, recipe_id)
        if recipe is None:
            raise RecipeInputError("Unknown recipe.")
        ingredients = await db.list_ingredients(household_id, recipe_id)
        import_row = await db.get_import(household_id, recipe_id)
        problems = await verify_loaded_recipe(
            db, household_id, recipe, ingredients, import_row
        )
        if import_row:
            await db.record_problems(household_id, recipe_id, problems)
        return problems, recipe.verification

    return await with_recipe_lock(db, household_id, recipe_id, body, resnapshot=False)


async def edit_under_lock[T](
    db: Db,
    household_id: str,
    recipe_id: str,
    edit: Callable[[Recipe], Awaitable[T]],
    *,
    check_foods: Callable[[], Awaitable[Iterable[str]]] | None = None,
) -> T:
    """``editUnderLock``: read the recipe inside its edit lock, edit it, and record a
    draft's problems before letting go. ``check_foods``: see ``with_recipe_lock``."""

    async def body() -> T:
        recipe = await require_recipe(db, household_id, recipe_id)
        result = await edit(recipe)
        if is_draft(recipe):
            await recheck_recipe(db, household_id, recipe_id)
        return result

    return await with_recipe_lock(
        db, household_id, recipe_id, body, check_foods=check_foods
    )


async def guard_base_edit(
    db: Db,
    recipe: Recipe,
    propose: Callable[[list[Ingredient]], tuple[Recipe | None, list[Ingredient]]],
) -> None:
    if is_draft(recipe):
        return
    ingredients = await db.list_ingredients(recipe.household_id, recipe.id)
    import_row = await db.get_import(recipe.household_id, recipe.id)
    next_recipe, next_ingredients = propose(ingredients)
    assert_edit_keeps_check(
        (recipe, ingredients), (next_recipe or recipe, next_ingredients), import_row
    )


_UNSET: Any = object()


async def update_recipe(
    db: Db,
    household_id: str,
    recipe_id: str,
    *,
    name: str | None = _UNSET,
    yield_portions: float | None = _UNSET,
    instructions: str | None = _UNSET,
    source_url: str | None = _UNSET,
    tags: Sequence[str] | None = _UNSET,
    notes: str | None = _UNSET,
    prep_minutes: float | None = _UNSET,
    cook_minutes: float | None = _UNSET,
) -> Recipe:
    """``updateRecipe``: an argument left out keeps the recipe's value."""

    async def edit(recipe: Recipe) -> Recipe:
        nxt = replace(
            recipe,
            name=recipe.name if name is _UNSET else js_trim(cast(str, name)),
            yield_portions=recipe.yield_portions
            if yield_portions is _UNSET
            else parse_yield(cast(float, yield_portions)),
            instructions=recipe.instructions
            if instructions is _UNSET
            else parse_optional_text(instructions, "Instructions", 20_000),
            source_url=recipe.source_url
            if source_url is _UNSET
            else parse_source_url(source_url),
            tags=recipe.tags
            if tags is _UNSET
            else tuple(normalize_recipe_tags(cast(Sequence[str], tags))),
            notes=recipe.notes
            if notes is _UNSET
            else parse_optional_text(notes, "Notes", 5_000),
            prep_minutes=recipe.prep_minutes
            if prep_minutes is _UNSET
            else parse_optional_minutes(prep_minutes, "prep time"),
            cook_minutes=recipe.cook_minutes
            if cook_minutes is _UNSET
            else parse_optional_minutes(cook_minutes, "cook time"),
        )
        if not nxt.name:
            raise RecipeInputError("Enter a recipe name.")
        await guard_base_edit(db, recipe, lambda ingredients: (nxt, ingredients))
        saved = await db.update_recipe(nxt)
        if saved is None:
            raise RecipeInputError("Unknown recipe.")
        return saved

    await edit_under_lock(db, household_id, recipe_id, edit)
    after = await db.get_recipe(household_id, recipe_id)
    if after is None:
        raise RecipeInputError("Unknown recipe.")
    return after


async def require_ingredient(
    db: Db, household_id: str, recipe_id: str, ingredient_id: str
) -> Ingredient:
    await require_recipe(db, household_id, recipe_id)
    for row in await db.list_ingredients(household_id, recipe_id):
        if row.id == ingredient_id:
            return row
    raise RecipeInputError("Unknown ingredient.")


def _replace_line(rows: list[Ingredient], line: Ingredient) -> list[Ingredient]:
    return [line if r.id == line.id else r for r in rows]


async def update_recipe_ingredient(
    db: Db,
    household_id: str,
    recipe_id: str,
    ingredient_id: str,
    *,
    amount: float | None = _UNSET,
    unit: str | None = None,
    note: str | None = _UNSET,
    numbers: FoodNumbers | None = None,
) -> Ingredient:
    """``updateRecipeIngredient``: ``amount`` None is "to taste"; left out keeps it.
    With ``numbers`` (a person's edit, inside ``checking_numbers``) a line that ends
    measured needs its food's four macros."""

    async def edit(recipe: Recipe) -> Ingredient:
        ingredient = await require_ingredient(
            db, household_id, recipe_id, ingredient_id
        )
        new_note = (
            ingredient.note
            if note is _UNSET
            else parse_optional_text(note, "Ingredient note", 500)
        )
        unit_in = unit if unit is not None and js_trim(unit) else None
        quantity: Quantity | None
        if amount is None:
            quantity = None
        elif amount is _UNSET:
            if ingredient.quantity is None:
                quantity = None
            else:
                quantity = Quantity(
                    ingredient.quantity.amount,
                    ingredient.quantity.unit
                    if unit_in is None
                    else parse_unit(unit_in),
                )
        else:
            checked = parse_amount(amount)
            if unit_in is not None:
                chosen = parse_unit(unit_in)
            elif ingredient.quantity is not None and ingredient.quantity.unit:
                chosen = ingredient.quantity.unit
            elif ingredient.food_id:
                food = await with_foods(
                    db,
                    lambda store: foods.get_food(
                        store, household_id, cast(str, ingredient.food_id)
                    ),
                )
                chosen = parse_unit(
                    stored_food_unit(None, food.default_unit if food else "g")
                )
            else:
                chosen = parse_unit(None)
            quantity = Quantity(checked, chosen)
        proposed = replace(
            ingredient,
            quantity=quantity,
            note=note_for_unmeasured(quantity, new_note),
        )
        checked = _line_check(numbers, quantity is not None)
        if checked is not None and ingredient.food_id:
            await _require_line_numbers(db, household_id, ingredient.food_id, checked)
        await _require_version_numbers(db, ingredient, proposed, numbers)
        await guard_base_edit(
            db, recipe, lambda rows: (None, _replace_line(rows, proposed))
        )
        saved = await db.update_ingredient(proposed, ("amount", "unit", "note"))
        if saved is None:
            raise RecipeInputError("Unknown ingredient.")
        return saved

    async def line_foods() -> list[str]:
        return await _foods_on_line(db, household_id, recipe_id, ingredient_id)

    return await edit_under_lock(
        db,
        household_id,
        recipe_id,
        edit,
        check_foods=None if numbers is None else line_foods,
    )


def _line_check(numbers: FoodNumbers | None, measured: bool) -> FoodNumbers | None:
    """What a line's food is checked with: a measured line is checked, a to-taste one
    is not. ``macros`` sent with either are saved on a short food (``None`` when the
    line is to taste with none): they are never refused, and the line stays unchecked."""
    if numbers is None:
        return None
    return numbers if measured or numbers.macros is not None else None


async def _foods_on_line(
    db: Db, household_id: str, recipe_id: str, ingredient_id: str
) -> list[str]:
    """What an edit of a base line may check, for the first lock step: the line's own
    food and the ones people swapped in for it."""
    rows = await db.list_ingredients(household_id, recipe_id)
    versions = await db.list_overrides(household_id, recipe_id)
    return [
        *(r.food_id for r in rows if r.id == ingredient_id and r.food_id),
        *(
            v.food_id
            for v in versions
            if v.ingredient_id == ingredient_id and v.food_id
        ),
    ]


async def _require_version_numbers(
    db: Db, line: Ingredient, proposed: Ingredient, numbers: FoodNumbers | None
) -> None:
    """The versions that follow a base line are checked with it: a food the edit
    leaves measured in someone's version, where it was not before, needs its four
    macros. Runs under the recipe's edit lock, which a checked version change takes
    too, after the line's own food is checked: ``macros`` sent are that food's only."""
    if numbers is None or not await foods.strict_macros_on(line.household_id):
        return
    left: list[str] = []
    for row in await db.list_overrides(line.household_id, line.recipe_id):
        if row.ingredient_id != line.id:
            continue
        food_id, measured = after = _version_line(proposed, row)
        if food_id and measured and after != _version_line(line, row):
            left.append(food_id)
    if not left:
        return

    async def check(store: FoodsStore) -> None:
        named = await foods.effective_foods_by_ids(store, line.household_id, left)
        live: list[Food] = []
        for eff in named.values():
            if not eff.food.archived_at:
                live.append(eff.food)
            elif not foods.has_all_macros(eff.food):
                # It can be given no numbers while archived.
                raise RecipeInputError(
                    f"{eff.food.name} is archived, and someone's version of this "
                    "recipe would use it here. Change that version first."
                )
        await foods.require_numbers_all(
            store, line.household_id, [(food, None) for food in live]
        )

    await with_foods(db, check)


async def _require_line_numbers(
    db: Db, household_id: str, food_id: str, numbers: FoodNumbers
) -> None:
    """The food a measured line names ends with all four macros, or the write is
    refused (inside the transaction and the locks of the edit that calls it)."""
    try:
        await with_foods(
            db,
            lambda store: _require_numbers_of(store, household_id, food_id, numbers),
        )
    except foods.UsualInputError:
        raise  # a bad macro names its own input (``field``)
    except foods.FoodsInputError as err:
        raise _wrap_foods(err) from err


async def _require_numbers_of(
    store: FoodsStore, household_id: str, food_id: str, numbers: FoodNumbers
) -> Food:
    food = await foods.find_food_by_id(store, household_id, food_id)
    return await foods.require_numbers(store, household_id, food, numbers.macros)


async def remove_recipe_ingredient(
    db: Db, household_id: str, recipe_id: str, ingredient_id: str
) -> bool:
    async def edit(recipe: Recipe) -> bool:
        await require_ingredient(db, household_id, recipe_id, ingredient_id)
        await guard_base_edit(
            db, recipe, lambda rows: (None, [r for r in rows if r.id != ingredient_id])
        )
        return await db.delete_ingredient(household_id, ingredient_id)

    return await edit_under_lock(db, household_id, recipe_id, edit)


async def reorder_recipe_ingredients(
    db: Db, household_id: str, recipe_id: str, ordered: Sequence[str]
) -> list[Ingredient]:
    async def edit(_recipe: Recipe) -> list[Ingredient]:
        ingredients = await db.list_ingredients(household_id, recipe_id)
        refusal = "Send every ingredient id exactly once to reorder."
        if len(ordered) != len(ingredients):
            raise RecipeInputError(refusal)
        by_id = {r.id: r for r in ingredients}
        seen: set[str] = set()
        for ref in ordered:
            if ref not in by_id or ref in seen:
                raise RecipeInputError(refusal)
            seen.add(ref)
        out: list[Ingredient] = []
        for index, ref in enumerate(ordered):
            saved = await db.update_ingredient(
                replace(by_id[ref], sort_order=index), ("sort_order",)
            )
            if saved is not None:
                out.append(saved)
        return out

    return await edit_under_lock(db, household_id, recipe_id, edit)


def _wrap_foods(err: foods.FoodsInputError) -> RecipeInputError:
    return RecipeInputError(str(err.detail))


def _quantity_for_new(
    amount: float | None, unit: str | None, food: Food
) -> Quantity | None:
    if amount is None:
        return None
    return Quantity(parse_amount(amount), stored_food_unit(unit, food.default_unit))


async def _append_line(
    db: Db,
    household_id: str,
    recipe: Recipe,
    food: Food,
    quantity: Quantity | None,
    note: str | None,
) -> Ingredient:
    """The line added to the recipe, inside its edit lock."""
    await db.hold_food(household_id, food.id)
    existing = await db.list_ingredients(household_id, recipe.id)
    proposed = Ingredient(
        id=new_id(),
        household_id=household_id,
        recipe_id=recipe.id,
        display_name=food.name,
        quantity=quantity,
        food_id=food.id,
        sort_order=len(existing),
        note=note_for_unmeasured(quantity, note),
    )
    await guard_base_edit(db, recipe, lambda rows: (None, [*rows, proposed]))
    return await db.insert_ingredient(proposed)


async def append_ingredient_under_lock(
    db: Db,
    household_id: str,
    recipe_id: str,
    food: Food,
    quantity: Quantity | None,
    note: str | None,
    numbers: FoodNumbers | None = None,
) -> Ingredient:
    checked = _line_check(numbers, quantity is not None)

    async def edit(recipe: Recipe) -> Ingredient:
        if checked is not None:
            await _require_line_numbers(db, household_id, food.id, checked)
        return await _append_line(db, household_id, recipe, food, quantity, note)

    async def checked_food() -> list[str]:
        return [food.id]

    return await edit_under_lock(
        db,
        household_id,
        recipe_id,
        edit,
        check_foods=None if checked is None else checked_food,
    )


async def append_resolved_ingredient(
    db: Db,
    household_id: str,
    recipe_id: str,
    *,
    resolve: Callable[[FoodsStore], Awaitable[Food]],
    landing: Callable[[FoodsStore], Awaitable[Iterable[str]]],
    amount: float | None,
    unit: str | None,
    numbers: FoodNumbers,
) -> Ingredient:
    """A person's checked add of a line whose food is found or made by barcode or by
    name (inside ``checking_numbers``): the recipe is locked first, then every food the
    write takes, in one step by id (``landing``: the food the barcode or name lands
    on, read and never written), and only then is the food filled or made
    (``resolve``) and checked. The food step of an unchecked add commits before the
    recipe is locked; here it shares the transaction, so a food it wrote or made
    before the recipe's lock would deadlock with a write that holds the recipe and
    waits for that food."""

    async def edit(recipe: Recipe) -> Ingredient:
        try:
            food = await with_foods(db, resolve)
            quantity = _quantity_for_new(amount, unit, food)
        except foods.FoodsInputError as err:
            raise _wrap_foods(err) from err
        checked = _line_check(numbers, quantity is not None)
        if checked is not None:
            await _require_line_numbers(db, household_id, food.id, checked)
        return await _append_line(db, household_id, recipe, food, quantity, None)

    async def landed() -> Iterable[str]:
        return await with_foods(db, landing)

    return await edit_under_lock(db, household_id, recipe_id, edit, check_foods=landed)


async def add_ingredient_by_id(
    db: Db,
    household_id: str,
    recipe_id: str,
    food_id: str,
    *,
    amount: float | None = None,
    unit: str | None = None,
    note: str | None = None,
    numbers: FoodNumbers | None = None,
) -> Ingredient:
    await require_recipe(db, household_id, recipe_id)
    try:
        food = await with_foods(
            db, lambda store: foods.find_food_by_id(store, household_id, food_id)
        )
        if food.kind != "food":
            raise RecipeInputError("That catalog item is a supply.")
        quantity = _quantity_for_new(amount, unit, food)
    except foods.FoodsInputError as err:
        raise _wrap_foods(err) from err
    return await append_ingredient_under_lock(
        db, household_id, recipe_id, food, quantity, note, numbers
    )


async def add_ingredient_by_barcode(
    db: Db,
    household_id: str,
    recipe_id: str,
    barcode: str,
    *,
    amount: float | None = None,
    unit: str | None = None,
    lookup: foods.BarcodeLookup | None = None,
    filled: list[str] | None = None,
    numbers: FoodNumbers | None = None,
) -> Ingredient:
    """The line by barcode. ``filled`` collects a food Open Food Facts filled: the
    line's own recipe follows its edit, but the other recipes that read the food
    are told by the caller once the add has committed. With ``numbers`` (inside
    ``checking_numbers``) the recipe and the foods are locked before the food is
    filled (``append_resolved_ingredient``)."""
    await require_recipe(db, household_id, recipe_id)
    if numbers is not None:
        answer = foods.barcode_answer(barcode, lookup)

        async def landing(store: FoodsStore) -> list[str]:
            landed = (
                None if answer is None else await answer.landing(store, household_id)
            )
            return [] if landed is None else [landed.id]

        return await append_resolved_ingredient(
            db,
            household_id,
            recipe_id,
            resolve=lambda store: foods.find_or_create_food_by_barcode(
                store,
                household_id,
                barcode,
                lookup if answer is None else answer.asked,
                filled=filled,
            ),
            landing=landing,
            amount=amount,
            unit=unit,
            numbers=numbers,
        )
    try:
        food = await with_foods(
            db,
            lambda store: foods.find_or_create_food_by_barcode(
                store, household_id, barcode, lookup, filled=filled
            ),
        )
        quantity = _quantity_for_new(amount, unit, food)
    except foods.FoodsInputError as err:
        raise _wrap_foods(err) from err
    return await append_ingredient_under_lock(
        db, household_id, recipe_id, food, quantity, None, numbers
    )


async def add_manual_ingredient(
    db: Db,
    household_id: str,
    recipe_id: str,
    name: str,
    *,
    amount: float | None = None,
    unit: str | None = None,
    on_similar: OnSimilar = "create",
    numbers: FoodNumbers | None = None,
) -> Ingredient:
    """The line by name. With ``numbers`` (inside ``checking_numbers``) the recipe is
    locked before a new food is made (``append_resolved_ingredient``)."""
    await require_recipe(db, household_id, recipe_id)
    if numbers is not None:

        async def landing(store: FoodsStore) -> list[str]:
            found = await foods.find_manual_food(store, household_id, "food", name)
            return [] if found is None else [found.id]

        return await append_resolved_ingredient(
            db,
            household_id,
            recipe_id,
            resolve=lambda store: foods.find_or_create_manual_food(
                store, household_id, "food", name, on_similar=on_similar
            ),
            landing=landing,
            amount=amount,
            unit=unit,
            numbers=numbers,
        )
    try:
        food = await with_foods(
            db,
            lambda store: foods.find_or_create_manual_food(
                store, household_id, "food", name, on_similar=on_similar
            ),
        )
        quantity = _quantity_for_new(amount, unit, food)
    except foods.FoodsInputError as err:
        raise _wrap_foods(err) from err
    return await append_ingredient_under_lock(
        db, household_id, recipe_id, food, quantity, None, numbers
    )


async def swap_ingredient_food(
    db: Db,
    household_id: str,
    recipe_id: str,
    ingredient_id: str,
    food_id: str,
    *,
    amount: float | None = None,
    unit: str | None = None,
    note: str | None = _UNSET,
    numbers: FoodNumbers | None = None,
) -> Ingredient:
    await require_ingredient(db, household_id, recipe_id, ingredient_id)
    try:
        food = await with_foods(
            db, lambda store: foods.find_food_by_id(store, household_id, food_id)
        )
        if food.kind != "food":
            raise RecipeInputError("That catalog item is a supply.")
        quantity = _quantity_for_new(amount, unit, food)
    except foods.FoodsInputError as err:
        raise _wrap_foods(err) from err
    checked = _line_check(numbers, quantity is not None)

    async def edit(recipe: Recipe) -> Ingredient:
        ingredient = await require_ingredient(
            db, household_id, recipe.id, ingredient_id
        )
        if checked is not None:
            await _require_line_numbers(db, household_id, food.id, checked)
        await db.hold_food(household_id, food.id)
        new_note = (
            ingredient.note
            if note is _UNSET
            else parse_optional_text(note, "Ingredient note", 500)
        )
        proposed = replace(
            ingredient,
            food_id=food.id,
            display_name=food.name,
            quantity=quantity,
            note=note_for_unmeasured(quantity, new_note),
        )
        await _require_version_numbers(db, ingredient, proposed, numbers)
        await guard_base_edit(
            db, recipe, lambda rows: (None, _replace_line(rows, proposed))
        )
        saved = await db.update_ingredient(
            proposed, ("food_id", "display_name", "amount", "unit", "note")
        )
        if saved is None:
            raise RecipeInputError("Unknown ingredient.")
        return saved

    async def checked_foods() -> list[str]:
        on_line = await _foods_on_line(db, household_id, recipe_id, ingredient_id)
        return [food.id, *on_line]

    return await edit_under_lock(
        db,
        household_id,
        recipe_id,
        edit,
        check_foods=None if numbers is None else checked_foods,
    )


async def edit_recipe_ingredient(
    db: Db,
    household_id: str,
    recipe_id: str,
    ingredient_id: str,
    *,
    amount: float | None = _UNSET,
    unit: str | None = None,
    note: str | None = _UNSET,
    food_id: str | None = None,
    food_name: str | None = None,
    on_similar: OnSimilar = "create",
    numbers: FoodNumbers | None = None,
) -> Ingredient:
    """``editRecipeIngredient``: amount, unit and note, and the food when another is
    named (by id, or by a name resolved as an agent's). With ``numbers`` (inside
    ``checking_numbers``) a line that ends measured needs its food's four macros."""

    async def body() -> Ingredient:
        ingredient = await require_ingredient(
            db, household_id, recipe_id, ingredient_id
        )
        food: Food | None = None
        try:
            if food_id is not None:
                by_id = food_id
                food = await with_foods(
                    db,
                    lambda store: foods.find_food_by_id(store, household_id, by_id),
                )
            elif food_name is not None and js_trim(food_name):
                by_name = food_name
                current = (
                    await with_foods(
                        db,
                        lambda store: foods.get_food(
                            store, household_id, cast(str, ingredient.food_id)
                        ),
                    )
                    if ingredient.food_id
                    else None
                )
                same = current is not None and foods.normalize_food_name(
                    current.name
                ) == foods.normalize_food_name(food_name)
                if not same:
                    food = await with_foods(
                        db,
                        lambda store: foods.find_or_create_manual_food(
                            store,
                            household_id,
                            "food",
                            by_name,
                            on_similar=on_similar,
                        ),
                    )
        except foods.FoodsInputError as err:
            raise _wrap_foods(err) from err
        if food is not None and food.id != ingredient.food_id:
            keep = amount is _UNSET
            q = ingredient.quantity
            return await swap_ingredient_food(
                db,
                household_id,
                recipe_id,
                ingredient_id,
                food.id,
                amount=(q.amount if q else None) if keep else amount,
                unit=unit
                if unit is not None and js_trim(unit)
                else (q.unit if keep and q else None),
                note=note,
                numbers=numbers,
            )
        return await update_recipe_ingredient(
            db,
            household_id,
            recipe_id,
            ingredient_id,
            amount=amount,
            unit=unit,
            note=note,
            numbers=numbers,
        )

    async def checked_foods() -> list[str]:
        """The foods on the line and the one it may be given, all locked in the first
        step: the food a name finds is read (a new one is made inside, under its own
        row)."""
        ids = await _foods_on_line(db, household_id, recipe_id, ingredient_id)
        if food_id is not None:
            ids.append(food_id)
        elif food_name is not None and js_trim(food_name):
            named = js_trim(food_name)
            found = await with_foods(
                db,
                lambda store: foods.find_manual_food(
                    store, household_id, "food", named
                ),
            )
            if found is not None:
                ids.append(found.id)
        return ids

    return await with_recipe_lock(
        db,
        household_id,
        recipe_id,
        body,
        check_foods=None if numbers is None else checked_foods,
    )


async def set_person_portion(
    db: Db, household_id: str, recipe_id: str, user_id: str, portion_count: float
) -> Portion:
    await require_recipe(db, household_id, recipe_id)
    checked = parse_amount(portion_count)
    return await db.upsert_portion(Portion(recipe_id, household_id, user_id, checked))


# ======== each person's version (``recipe-variants.ts``)


@dataclass(frozen=True, slots=True)
class VariantLine:
    line: Ingredient
    base_ingredient_id: str | None
    change: str | None


@dataclass(frozen=True, slots=True)
class Variant:
    user_id: str
    lines: list[VariantLine]
    removed: list[Ingredient]
    override_count: int


def same_member(a: str, b: str) -> bool:
    return a.lower() == b.lower()


def _base_line(ingredient: Ingredient) -> VariantLine:
    return VariantLine(ingredient, ingredient.id, None)


def _js_compare(a: str, b: str) -> int:
    return locale_compare(a, b)


def variant_for(
    recipe_id: str,
    ingredients: Sequence[Ingredient],
    overrides: Sequence[Override],
    user_id: str,
) -> Variant:
    """``variantFor``: ``user_id``'s version; overrides of a base ingredient the
    recipe no longer has are ignored."""
    mine = [
        r
        for r in overrides
        if r.recipe_id == recipe_id and same_member(r.user_id, user_id)
    ]
    by_ingredient: dict[str, Override] = {}
    added: list[Override] = []
    for r in mine:
        if r.action == "add" or r.ingredient_id is None:
            if r.action == "add":
                added.append(r)
            continue
        by_ingredient[r.ingredient_id] = r
    lines: list[VariantLine] = []
    removed: list[Ingredient] = []
    applied = 0
    for base in ingredients:
        r = by_ingredient.get(base.id)
        if r is None:
            lines.append(_base_line(base))
            continue
        applied += 1
        if r.action == "remove":
            removed.append(base)
            continue
        base_unit = base.quantity.unit if base.quantity else None
        if r.action == "amount":
            lines.append(
                VariantLine(
                    replace(
                        base,
                        quantity=None
                        if r.amount is None
                        else Quantity(r.amount, r.unit or base_unit or "g"),
                    ),
                    base.id,
                    "amount",
                )
            )
            continue
        if r.amount is None:
            quantity = None if r.unit is not None else base.quantity
        else:
            quantity = Quantity(r.amount, r.unit or base_unit or "g")
        lines.append(
            VariantLine(
                replace(
                    base,
                    food_id=r.food_id if r.food_id is not None else base.food_id,
                    display_name=r.display_name
                    if r.display_name is not None
                    else base.display_name,
                    quantity=quantity,
                ),
                base.id,
                "food",
            )
        )
    ordered = sorted(
        added,
        key=functools.cmp_to_key(
            lambda a, b: (
                _js_compare(a.created_at, b.created_at) or _js_compare(a.id, b.id)
            )
        ),
    )
    sort_order = max((r.sort_order for r in ingredients), default=-1)
    for r in ordered:
        applied += 1
        sort_order += 1
        lines.append(
            VariantLine(
                Ingredient(
                    id=r.id,
                    household_id=r.household_id,
                    recipe_id=r.recipe_id,
                    display_name=r.display_name or "",
                    quantity=None
                    if r.amount is None
                    else Quantity(r.amount, r.unit or "g"),
                    food_id=r.food_id,
                    sort_order=sort_order,
                    note=None,
                ),
                None,
                "add",
            )
        )
    return Variant(user_id, lines, removed, applied)


@dataclass(frozen=True, slots=True)
class MemberPortion:
    user_id: str
    portions: float


@dataclass(frozen=True, slots=True)
class NeedLine:
    display_name: str
    food_id: str | None
    quantity: Quantity | None


def family_id_of(food_id: str, catalog: Catalog) -> str:
    food = _food_of(catalog.get(food_id))
    return (food.generic_food_id if food else None) or food_id


def _convert_need(
    amount: float,
    unit: str,
    to: str,
    from_food: EffectiveFood | None,
    to_food: EffectiveFood | None,
) -> float | None:
    if unit == to:
        return amount
    if (
        is_quantity_unit(unit)
        and is_quantity_unit(to)
        and unit != "each"
        and to != "each"
        and dimension_of(unit) == dimension_of(to)
    ):
        return amount * canonical_factor(unit) / canonical_factor(to)
    return kitchen.amount_in_unit(amount, unit, to, from_food, to_food)


def recipe_needs(
    *,
    ingredients: Sequence[Ingredient],
    yield_portions: float,
    overrides: Sequence[Override],
    members: Sequence[MemberPortion],
    total_portions: float,
    recipe_id: str | None = None,
    catalog: Mapping[str, EffectiveFood] | None = None,
) -> list[NeedLine]:
    """``recipeNeeds``: each member's portions from their version, the rest from the
    base; one line per ingredient and unit, then one per food where units convert. The
    catalog says which foods' numbers are one serving's (``own_weights_of`` for a
    listing of rows)."""
    rid = recipe_id or (ingredients[0].recipe_id if ingredients else "")
    member_sum = js_sum(m.portions for m in members)
    base_portions = max(0.0, total_portions - member_sum)
    shares: list[tuple[str | None, float]] = []
    if base_portions > 0:
        shares.append((None, base_portions))
    shares.extend((m.user_id, m.portions) for m in members)

    @dataclass(slots=True)
    class _Line:
        group: str
        rank: int
        display_name: str
        food_id: str | None
        unit: str | None
        amount: float
        measured: bool

    lines: dict[str, _Line] = {}
    order: list[str] = []
    base_rank = {r.id: i for i, r in enumerate(ingredients)}
    add_rank = len(ingredients)
    for user_id, portions in shares:
        lineup = (
            [_base_line(r) for r in ingredients]
            if user_id is None
            else variant_for(rid, ingredients, overrides, user_id).lines
        )
        for vl in lineup:
            line = vl.line
            rank = (
                add_rank
                if vl.base_ingredient_id is None
                else base_rank.get(vl.base_ingredient_id, add_rank)
            )
            unit = line.quantity.unit if line.quantity else None
            group = (
                f"add:{line.food_id if line.food_id is not None else line.display_name}"
                if vl.base_ingredient_id is None
                else f"{vl.base_ingredient_id}\0{line.food_id}"
            )
            key = f"{group}\0{unit}"
            into = lines.get(key)
            if into is None:
                into = _Line(
                    group,
                    rank,
                    line.display_name,
                    line.food_id,
                    unit,
                    0.0,
                    line.quantity is not None,
                )
                lines[key] = into
                order.append(key)
            if line.quantity is not None:
                into.amount += line.quantity.amount * (portions / yield_portions)
    measured_groups = {ln.group for ln in lines.values() if ln.measured}
    kept = [
        ln
        for _, ln in sorted(
            (
                (i, lines[k])
                for i, k in enumerate(order)
                if lines[k].measured or lines[k].group not in measured_groups
            ),
            key=lambda pair: (pair[1].rank, pair[0]),
        )
    ]
    by_id: Mapping[str, EffectiveFood] = catalog or {}
    merged: list[_Line] = []
    for ln in kept:
        if ln.measured and ln.unit is not None and ln.food_id is not None:
            family = family_id_of(ln.food_id, by_id)
            target = next(
                (
                    o
                    for o in merged
                    if o.measured
                    and o.unit is not None
                    and o.food_id is not None
                    and family_id_of(o.food_id, by_id) == family
                    and _convert_need(
                        1, ln.unit, o.unit, by_id.get(ln.food_id), by_id.get(o.food_id)
                    )
                    is not None
                ),
                None,
            )
            if target is not None:
                target.amount += cast(
                    float,
                    _convert_need(
                        ln.amount,
                        ln.unit,
                        cast(str, target.unit),
                        by_id.get(ln.food_id),
                        by_id.get(cast(str, target.food_id)),
                    ),
                )
                continue
        merged.append(replace(ln))
    return [
        NeedLine(
            ln.display_name,
            ln.food_id,
            Quantity(ln.amount, ln.unit)
            if ln.measured and ln.unit is not None
            else None,
        )
        for ln in merged
    ]


def _positive(value: float, label: str) -> float:
    if not _finite(value) or value <= 0:
        raise RecipeInputError(f"{label} must be greater than zero.")
    return value


UNKNOWN_BASE_INGREDIENT = (
    "Unknown ingredient: use the id of one of the recipe's ingredients."
)


def _version_line(
    ingredient: Ingredient | None, row: NewOverride | Override
) -> tuple[str | None, bool]:
    """The food a version row cooks and whether its line is measured, as
    ``variant_for`` reads the row over its base line (``None`` for an added one)."""
    food_id = row.food_id or (ingredient.food_id if ingredient else None)
    follows_base = (
        row.action == "food"
        and row.unit is None
        and ingredient is not None
        and ingredient.quantity is not None
    )
    return food_id, row.amount is not None or follows_base


async def _save_version_change(
    db: Db,
    given: NewOverride,
    ingredient: Ingredient | None,
    numbers: FoodNumbers | None,
) -> Override:
    """``save_override`` of a person's add, swap or amount. With ``numbers`` the food
    of a line the change leaves measured needs its four macros, judged on the row as it
    is saved: an amount keeps the food the person swapped in, and a swap the amount
    they set (``merge_with_earlier``). Their earlier row is read before the food is
    locked, so one saved meanwhile refuses the change instead of passing unchecked."""
    if numbers is None:
        return await db.save_override(given)
    earlier = None
    if ingredient is not None:
        rows = await db.list_overrides(given.household_id, given.recipe_id)
        earlier = next(
            (
                r
                for r in rows
                if r.ingredient_id == ingredient.id
                and same_member(r.user_id, given.user_id)
            ),
            None,
        )
    line = _version_line(ingredient, merge_with_earlier(earlier, given))
    food_id, measured = line
    check = _line_check(numbers, measured)
    if check is not None and food_id:
        await _require_line_numbers(db, given.household_id, food_id, check)
    saved = await db.save_override(given)
    left = _version_line(ingredient, saved)
    if left[1] and left != line:
        raise RecipeInputError("That version just changed. Look at it and try again.")
    return saved


async def set_recipe_variant(
    db: Db,
    *,
    household_id: str,
    recipe_id: str,
    user_id: str,
    action: str,
    ingredient_id: str | None = None,
    amount: float | None = None,
    unit: str | None = None,
    food_id: str | None = None,
    numbers: FoodNumbers | None = None,
) -> Override:
    """``setRecipeVariant``: one change to the person's version of a recipe. With
    ``numbers`` (inside ``checking_numbers``) the food of a line the change leaves
    measured needs its four macros (``_save_version_change``)."""
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None:
        raise RecipeInputError("Unknown recipe.")
    if numbers is not None:
        # The recipe's edit lock before the base line is read: an edit of the line
        # checks the versions on it, so neither may miss what the other saves.
        async with db.tx() as tx:
            await repo.lock_recipe_for_edit(tx, household_id, recipe.id)
    base = await db.list_ingredients(household_id, recipe.id)
    ref = (js_trim(ingredient_id) if ingredient_id is not None else "") or None
    ingredient: Ingredient | None = None
    if action == "add":
        if ref:
            raise RecipeInputError(
                "An added ingredient is not on the base recipe: leave out ingredient_id."
            )
    else:
        ingredient = next((r for r in base if r.id == ref), None)
        if ingredient is None:
            raise RecipeInputError(UNKNOWN_BASE_INGREDIENT)
    unit_text = None if unit is None else canonical_unit_text(unit)
    if action == "remove":
        return await db.save_override(
            NewOverride(household_id, recipe.id, user_id, ref, "remove")
        )
    if action == "amount":
        checked = None if amount is None else _positive(amount, "Amount")
        return await _save_version_change(
            db,
            NewOverride(
                household_id,
                recipe.id,
                user_id,
                ref,
                "amount",
                amount=checked,
                unit=unit_text,
                default_unit=ingredient.quantity.unit
                if ingredient and ingredient.quantity
                else None,
            ),
            ingredient,
            numbers,
        )
    if not food_id:
        raise RecipeInputError("Say which food: pass food_id.")
    try:
        food = await with_foods(
            db, lambda store: foods.find_food_by_id(store, household_id, food_id)
        )
    except foods.FoodsInputError as err:
        raise _wrap_foods(err) from err
    if food.kind != "food":
        raise RecipeInputError("That catalog item is a supply.")
    checked = None if amount is None else _positive(amount, "Amount")
    chosen = (
        None
        if checked is None
        else (
            unit_text
            or (
                ingredient.quantity.unit
                if action == "food" and ingredient and ingredient.quantity
                else None
            )
            or None
        )
    )
    if checked is not None and not chosen:
        raise RecipeInputError("Give a unit with the amount.")
    return await _save_version_change(
        db,
        NewOverride(
            household_id,
            recipe.id,
            user_id,
            ref,
            action,
            amount=checked,
            unit=chosen,
            food_id=food.id,
            display_name=food.name,
        ),
        ingredient,
        numbers,
    )


async def clear_recipe_variant(
    db: Db,
    *,
    household_id: str,
    recipe_id: str,
    user_id: str,
    ingredient_id: str | None = None,
) -> int:
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None:
        raise RecipeInputError("Unknown recipe.")
    if ingredient_id is not None and js_trim(ingredient_id) == "":
        raise RecipeInputError(
            "Name the change to clear, or leave ingredient_id out to clear the whole "
            "version."
        )
    ref = js_trim(ingredient_id) if ingredient_id is not None else ""
    if ref:
        return (
            1 if await db.delete_override(household_id, recipe.id, user_id, ref) else 0
        )
    return await db.clear_variant(household_id, recipe.id, user_id)


# ======== aligning versions with the base (``alignChange``, ``previewReset``,
# ``resetVariant`` in ``domain/recipe-variants.ts``)


@dataclass(frozen=True, slots=True)
class VersionDifference:
    """How one person's version differs from the base at one place. ``ref`` names
    the change to ``align_change``: the base ingredient's id, or, for an added line,
    the id of the person's own row. ``row_key`` names that row as it was read."""

    kind: Literal["removed", "amount", "swapped", "added"]
    ref: str
    row_key: str
    ingredient_id: str | None
    display_name: str
    base: Quantity | None = None
    version: Quantity | None = None
    food_id: str | None = None
    food_name: str | None = None


def override_key(row: Override) -> str:
    """``overrideKey``: the row's id and when it was last saved."""
    return f"{row.id}@{row.updated_at}"


def _differences_of(
    ingredients: Sequence[Ingredient],
    version: Variant,
    overrides: Sequence[Override],
) -> list[VersionDifference]:
    def key_of(ref: str, added: bool) -> str:
        for r in overrides:
            if same_member(r.user_id, version.user_id) and (
                r.id == ref if added else r.ingredient_id == ref
            ):
                return override_key(r)
        return ""

    out: list[VersionDifference] = []
    gone = {row.id for row in version.removed}
    for base in ingredients:
        if base.id in gone:
            out.append(
                VersionDifference(
                    "removed",
                    base.id,
                    key_of(base.id, False),
                    base.id,
                    base.display_name,
                    base=base.quantity,
                )
            )
            continue
        line = next(
            (v for v in version.lines if v.base_ingredient_id == base.id and v.change),
            None,
        )
        if line is not None and line.change == "amount":
            out.append(
                VersionDifference(
                    "amount",
                    base.id,
                    key_of(base.id, False),
                    base.id,
                    base.display_name,
                    base=base.quantity,
                    version=line.line.quantity,
                )
            )
        elif line is not None and line.change == "food":
            out.append(
                VersionDifference(
                    "swapped",
                    base.id,
                    key_of(base.id, False),
                    base.id,
                    base.display_name,
                    base=base.quantity,
                    version=line.line.quantity,
                    food_id=line.line.food_id,
                    food_name=line.line.display_name,
                )
            )
    for v in version.lines:
        if v.change != "add":
            continue
        out.append(
            VersionDifference(
                "added",
                v.line.id,
                key_of(v.line.id, True),
                None,
                v.line.display_name,
                version=v.line.quantity,
                food_id=v.line.food_id,
            )
        )
    return out


def version_differences(
    recipe_id: str,
    ingredients: Sequence[Ingredient],
    overrides: Sequence[Override],
    user_id: str,
) -> list[VersionDifference]:
    """``versionDifferences``: every difference, base order first."""
    return _differences_of(
        ingredients, variant_for(recipe_id, ingredients, overrides, user_id), overrides
    )


@dataclass(frozen=True, slots=True)
class MemberVersion:
    user_id: str
    override_count: int
    differences: list[VersionDifference]


@dataclass(frozen=True, slots=True)
class VersionsCompare:
    recipe_id: str
    base: list[Ingredient]
    versions: list[MemberVersion]
    using_base: list[str]


def compare_versions(
    recipe_id: str,
    ingredients: Sequence[Ingredient],
    overrides: Sequence[Override],
    member_ids: Sequence[str],
) -> VersionsCompare:
    """``compareVersions``: only ``member_ids`` are looked at, so a row left by
    someone who has since left the household shows nowhere."""
    versions: list[MemberVersion] = []
    using_base: list[str] = []
    for user_id in member_ids:
        version = variant_for(recipe_id, ingredients, overrides, user_id)
        if version.override_count == 0:
            using_base.append(user_id)
            continue
        versions.append(
            MemberVersion(
                user_id,
                version.override_count,
                _differences_of(ingredients, version, overrides),
            )
        )
    return VersionsCompare(recipe_id, list(ingredients), versions, using_base)


def _same_quantity(a: Quantity | None, b: Quantity | None) -> bool:
    if a is None or b is None:
        return a is None and b is None

    def close(x: float, y: float) -> bool:
        return abs(x - y) <= 1e-6 * max(1, abs(x), abs(y))

    ua, ub = canonical_unit_text(a.unit), canonical_unit_text(b.unit)
    if ua == ub:
        return close(a.amount, b.amount)
    if is_quantity_unit(ua) and is_quantity_unit(ub):
        return dimension_of(ua) == dimension_of(ub) and close(
            a.amount * canonical_factor(ua), b.amount * canonical_factor(ub)
        )
    return False


def _same_line(a: Ingredient, b: Ingredient) -> bool:
    return a.food_id == b.food_id and _same_quantity(a.quantity, b.quantity)


@dataclass(slots=True)
class AlignResult:
    kind: Literal["amount", "swapped", "added"]
    ingredient_id: str
    removed: int = 0
    converted: int = 0
    kept: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])


def _override_row(row: Override) -> dict[str, Any]:
    return {
        "id": row.id,
        "recipe_id": row.recipe_id,
        "user_id": row.user_id,
        "action": row.action,
        "amount": row.amount,
        "unit": row.unit,
        "food_id": row.food_id,
        "display_name": row.display_name,
    }


async def _catalog_food(db: Db, household_id: str, food_id: str) -> Food:
    try:
        food = await with_foods(
            db, lambda store: foods.find_food_by_id(store, household_id, food_id)
        )
    except foods.FoodsInputError as err:
        raise _wrap_foods(err) from err
    if food.kind != "food":
        raise RecipeInputError("That catalog item is a supply.")
    return food


async def align_change(
    actor: Actor,
    *,
    household_id: str,
    recipe_id: str,
    user_id: str,
    ref: str,
    row_key: str,
) -> AlignResult:
    """``alignChange`` in ``recipeAlignTransaction``: pushes one person's change
    into the base recipe, for everyone, in one transaction that holds the align
    lock exclusive and then the recipe row. A removal is refused; another
    person's row goes only when the new base gives them the same with no row, and
    one the change would alter is rewritten to say what they had."""
    async with run(actor) as tx:
        await repo.lock_align(tx, recipe_id)
        db = Db(actor, tx)
        # The foods the recipe's lines and versions name, before any of those rows
        # (the lock order). Then the base ingredient, before anything is read and
        # before any override row is touched (the order removing it takes).
        if repo.is_uuid(recipe_id):
            await hold_recipe_foods(tx, household_id, [recipe_id])
        await repo.lock_base_ingredient(tx, household_id, ref)
        recipe = await db.get_recipe(household_id, recipe_id)
        if recipe is None:
            raise RecipeInputError("Unknown recipe.")
        base = await db.list_ingredients(household_id, recipe.id)
        all_rows = await db.list_overrides(household_id, recipe.id)
        chosen = next(
            (
                r
                for r in all_rows
                if same_member(r.user_id, user_id)
                and (
                    r.id == ref
                    if r.action == "add"
                    else r.ingredient_id == ref
                    and any(b.id == r.ingredient_id for b in base)
                )
            ),
            None,
        )
        if chosen is None:
            raise RecipeInputError("That change no longer exists.")
        if override_key(chosen) != row_key:
            raise RecipeInputError("Their change changed; look again.")
        if chosen.action == "remove":
            raise RecipeInputError(
                "A removed ingredient can't be aligned: take it out of the recipe "
                "itself."
            )
        is_new = chosen.action == "add"
        old = None if is_new else next(r for r in base if r.id == chosen.ingredient_id)
        food = (
            None
            if chosen.food_id is None
            else await _catalog_food(db, household_id, chosen.food_id)
        )
        if old is None:
            quantity = (
                None
                if chosen.amount is None
                else Quantity(chosen.amount, chosen.unit or "g")
            )
            target = Ingredient(
                id=new_id(),
                household_id=household_id,
                recipe_id=recipe.id,
                display_name=(food.name if food else None) or chosen.display_name or "",
                quantity=quantity,
                food_id=chosen.food_id,
                sort_order=max((r.sort_order for r in base), default=-1) + 1,
                note=note_for_unmeasured(quantity, None),
            )
            proposed = [*base, target]
        else:
            line = next(
                v.line
                for v in variant_for(recipe.id, base, [chosen], chosen.user_id).lines
                if v.base_ingredient_id == old.id
            )
            target = replace(
                old,
                food_id=line.food_id,
                display_name=food.name if food else line.display_name,
                quantity=line.quantity,
                note=note_for_unmeasured(line.quantity, old.note),
            )
            proposed = _replace_line(base, target)
        # A saved recipe must not break, and the person's row stays when it would.
        assert_edit_keeps_check(
            (recipe, base),
            (recipe, proposed),
            await db.get_import(household_id, recipe.id),
        )
        if target.food_id is None:
            raise RecipeInputError("That change names no food.")

        result = AlignResult(
            "added" if is_new else "swapped" if chosen.action == "food" else "amount",
            target.id,
        )

        async def drop(row: Override, counted: bool = True) -> None:
            if not await repo.delete_override_if_unchanged(
                tx, household_id, _override_row(row)
            ):
                raise RecipeInputError(
                    "A version changed while it was being aligned. Nothing was "
                    "changed; try again."
                )
            if counted:
                result.removed += 1

        await drop(chosen)
        amount = target.quantity.amount if target.quantity else None
        unit = target.quantity.unit if target.quantity else None
        if old is None:
            target = await add_ingredient_by_id(
                db, household_id, recipe.id, target.food_id, amount=amount, unit=unit
            )
            result.ingredient_id = target.id
            proposed = [*base, target]
        elif chosen.action == "food":
            await swap_ingredient_food(
                db, household_id, recipe.id, old.id, target.food_id,
                amount=amount, unit=unit,
            )  # fmt: skip
        else:
            await update_recipe_ingredient(
                db, household_id, recipe.id, old.id, amount=amount, unit=unit
            )
        if old is not None:
            saved = next(
                (
                    r
                    for r in await db.list_ingredients(household_id, recipe.id)
                    if r.id == old.id
                ),
                None,
            )
            if saved is not None:
                target = saved
                proposed = _replace_line(base, saved)

        for row in all_rows:
            if row.id == chosen.id:
                continue
            if is_new:
                if row.action != "add" or row.food_id != chosen.food_id:
                    continue
                theirs = (
                    None
                    if row.amount is None
                    else Quantity(row.amount, row.unit or "g")
                )
                if _same_quantity(theirs, target.quantity):
                    await drop(row)
                    continue
                await drop(row, counted=False)
                await db.save_override(  # an amount row: no food
                    NewOverride(
                        household_id,
                        recipe.id,
                        row.user_id,
                        target.id,
                        "amount",
                        amount=row.amount,
                        unit=row.unit,
                        default_unit=target.quantity.unit if target.quantity else None,
                    )
                )
                result.converted += 1
                result.kept.append((row.user_id, "amount"))
                continue
            if row.ingredient_id != target.id or row.action == "add":
                continue
            if row.action == "remove":
                result.kept.append((row.user_id, row.action))
                continue

            def line_of(ingredients: Sequence[Ingredient], row: Override) -> Ingredient:
                return next(
                    v.line
                    for v in variant_for(
                        recipe.id, ingredients, [row], row.user_id
                    ).lines
                    if v.base_ingredient_id == target.id
                )

            cooked_before = line_of(base, row)
            if _same_line(cooked_before, target):
                await drop(row)
                continue
            if _same_line(line_of(proposed, row), cooked_before):
                result.kept.append((row.user_id, row.action))
                continue
            keeps_food = cooked_before.food_id == target.food_id
            quantity = cooked_before.quantity
            await drop(row, counted=False)
            await db.save_override(
                NewOverride(
                    household_id,
                    recipe.id,
                    row.user_id,
                    target.id,
                    "amount" if keeps_food else "food",
                    amount=quantity.amount if quantity else None,
                    # No amount with a unit is "to taste".
                    unit=quantity.unit if quantity else "g",
                    food_id=None if keeps_food else cooked_before.food_id,
                    display_name=None if keeps_food else cooked_before.display_name,
                ),
                named_food=False,
            )
            result.kept.append((row.user_id, "amount" if keeps_food else "food"))
        return result


async def _own_rows(
    db: Db, household_id: str, recipe_id: str, user_id: str
) -> tuple[Recipe, list[Override], list[Override]]:
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None:
        raise RecipeInputError("Unknown recipe.")
    all_rows = await db.list_overrides(household_id, recipe.id)
    mine = [r for r in all_rows if same_member(r.user_id, user_id)]
    if not mine:
        raise RecipeInputError("That person has no version of this recipe.")
    return recipe, all_rows, mine


@dataclass(frozen=True, slots=True)
class ResetPreview:
    user_id: str
    override_count: int
    row_keys: list[str]
    differences: list[VersionDifference]


async def preview_reset(
    db: Db, *, household_id: str, recipe_id: str, user_id: str
) -> ResetPreview:
    """``previewReset``: what a reset would take back, changing nothing."""
    recipe, all_rows, mine = await _own_rows(db, household_id, recipe_id, user_id)
    base = await db.list_ingredients(household_id, recipe.id)
    return ResetPreview(
        mine[0].user_id,
        len(mine),
        [override_key(r) for r in mine],
        version_differences(recipe.id, base, all_rows, user_id),
    )


async def reset_variant(
    actor: Actor,
    *,
    household_id: str,
    recipe_id: str,
    user_id: str,
    row_keys: Sequence[str],
) -> int:
    """``resetVariant`` in ``recipeAlignTransaction``: takes back exactly the rows
    the admin was shown, or nothing when they are no longer those."""
    async with run(actor) as tx:
        await repo.lock_align(tx, recipe_id)
        if repo.is_uuid(recipe_id):
            await hold_recipe_foods(tx, household_id, [recipe_id])
        db = Db(actor, tx)
        _recipe, _all, mine = await _own_rows(db, household_id, recipe_id, user_id)
        shown = set(row_keys)
        changed = RecipeInputError("Their version changed; look again.")
        if len(shown) != len(mine) or any(override_key(r) not in shown for r in mine):
            raise changed
        for row in mine:
            if not await repo.delete_override_if_unchanged(
                tx, household_id, _override_row(row)
            ):
                raise changed
        return len(mine)


# ======== the recipe as one person sees it (``getRecipeView``)


@dataclass(frozen=True, slots=True)
class ViewLine:
    line: Ingredient
    change: str | None
    per_portion_amount: float | None
    person_amount: float | None


@dataclass(frozen=True, slots=True)
class RecipeView:
    recipe: Recipe
    portion_count: float
    lines: list[ViewLine]
    variant: Variant | None

    @property
    def ingredients(self) -> list[Ingredient]:
        return [v.line for v in self.lines]


async def get_recipe_view(
    db: Db, household_id: str, recipe_id: str, user_id: str, *, variants: bool = True
) -> RecipeView:
    recipe = await require_recipe(db, household_id, recipe_id)
    base = await db.list_ingredients(household_id, recipe_id)
    portion = await db.get_portion(household_id, recipe_id, user_id)
    overrides = await db.list_overrides(household_id, recipe_id) if variants else []
    portion_count = portion.portion_count if portion else 1
    version = variant_for(recipe_id, base, overrides, user_id)
    has_version = version.override_count > 0
    lineup = version.lines if has_version else [_base_line(r) for r in base]
    return RecipeView(
        recipe=recipe,
        portion_count=portion_count,
        variant=version if has_version else None,
        lines=[
            ViewLine(
                vl.line,
                vl.change,
                None
                if vl.line.quantity is None
                else per_portion_amount(vl.line.quantity.amount, recipe.yield_portions),
                None
                if vl.line.quantity is None
                else amount_for_portion(
                    vl.line.quantity.amount, recipe.yield_portions, portion_count
                ),
            )
            for vl in lineup
        ],
    )


def resolve_total_portions(member_portions: float, total: float | None) -> float:
    if total is None:
        if not member_portions > 0:
            raise RecipeInputError("Select who this is for, or enter total portions.")
        return member_portions
    if not _finite(total) or total <= 0:
        raise RecipeInputError("Enter total portions greater than zero.")
    if total < member_portions:
        raise RecipeInputError(
            f"Total portions ({js(total)}) can't be less than the portions for people "
            f"({js(member_portions)})."
        )
    return total


# ======== drafts: save, resolve lines, refuse


async def save_recipe_draft(
    db: Db, household_id: str, recipe_id: str
) -> tuple[bool, bool, list[Problem], Recipe]:
    """``saveRecipeDraft``: (saved, already_saved, problems, recipe)."""

    async def body() -> tuple[bool, bool, list[Problem], Recipe]:
        recipe = await db.get_recipe(household_id, recipe_id)
        if recipe is None:
            raise RecipeInputError("Unknown recipe.")
        if not is_draft(recipe):
            return True, True, [], recipe
        ingredients = await db.list_ingredients(household_id, recipe_id)
        import_row = await db.get_import(household_id, recipe_id)
        problems = await verify_loaded_recipe(
            db, household_id, recipe, ingredients, import_row
        )
        if problems:
            if import_row:
                await db.record_problems(household_id, recipe_id, problems)
            return False, False, problems, recipe
        if not await db.promote_draft(household_id, recipe_id):
            raise RecipeInputError("Unknown recipe.")
        if import_row:
            await db.record_problems(household_id, recipe_id, [])
        saved = await db.get_recipe(household_id, recipe_id) or replace(
            recipe, verification="verified", draft_expires_at=None
        )
        return True, False, [], saved

    return await with_recipe_lock(db, household_id, recipe_id, body)


def _without_one_line_each(
    import_row: RecipeImport, lines: Sequence[str]
) -> RecipeImport:
    """The import row with ONE stored line taken out for each text in ``lines``: the
    first line of that text, and the first problem recorded for that text, which is the
    one ``_recorded_lines`` pairs with it. The line that stays keeps its own recorded
    problem (its kind, what it was read as), as the nth line of a text takes the nth
    problem of that text."""
    stored = list(import_row.unresolved_lines)
    recorded = list(import_row.problems)
    for text in (js_trim(x) for x in lines):
        at = next(
            (i for i, x in enumerate(stored) if text and js_trim(x) == text), None
        )
        if at is None:
            continue
        del stored[at]
        for i, p in enumerate(recorded):
            if p.code == "unresolved_lines" and p.line == text:
                del recorded[i]
                break
    return replace(import_row, unresolved_lines=tuple(stored), problems=tuple(recorded))


async def resolve_unresolved_lines(
    db: Db,
    household_id: str,
    recipe_id: str,
    lines: Sequence[str],
    *,
    one: bool = False,
) -> tuple[list[Problem], Verification, int]:
    """``resolveUnresolvedLines``: (problems, verification, removed). Every stored line
    with a given text goes (the agent's ``resolved_lines``, so a second call changes
    nothing); with ``one``, a person's settling or dropping of a line, one stored line
    goes for each text sent and an equal line stays until it is settled too."""

    async def body() -> tuple[list[Problem], Verification, int]:
        import_row = await db.get_import(household_id, recipe_id)
        removed = 0
        if import_row:
            if one:
                changed = _without_one_line_each(import_row, lines)
                remaining = changed.unresolved_lines
            else:
                done = {js_trim(x) for x in lines if js_trim(x)}
                remaining = tuple(
                    x for x in import_row.unresolved_lines if js_trim(x) not in done
                )
                changed = replace(import_row, unresolved_lines=remaining)
            removed = len(import_row.unresolved_lines) - len(remaining)
            if removed > 0:
                await db.upsert_import(changed)
        problems, verification = await recheck_recipe(db, household_id, recipe_id)
        return problems, verification, removed

    return await with_recipe_lock(db, household_id, recipe_id, body)


async def assert_recipe_verified(db: Db, household_id: str, recipe_id: str) -> None:
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None or not is_draft(recipe):
        return
    raise RecipeUnverifiedError(recipe.name)


# ======== the destructive recipe writes, through the agent-action guard


async def delete_recipe(
    db: Db,
    household_id: str,
    recipe_id: str,
    user_id: str,
    is_owner: bool,
    notify: Notify | None = None,
) -> bool:
    """``deleteRecipe``: a saved recipe's removal tells the household."""
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None:
        return False
    assert_can_delete(recipe, user_id, is_owner)
    deleted = await db.delete_recipe(household_id, recipe_id)
    if deleted and not is_draft(recipe) and notify is not None:
        await notify(
            NotificationEvent(
                kind="recipe_changes",
                subject_kind="recipe",
                subject_id=recipe.id,
                payload={"recipeName": recipe.name},
            )
        )
    return deleted


def _recipe_dismissals(
    recipe_id: str, ingredient_ids: Sequence[str]
) -> Callable[[Any], bool]:
    on_recipe = dismissed_on("recipe", [recipe_id])
    on_lines = dismissed_on("recipe_ingredient", ingredient_ids)
    return lambda d: on_recipe(d) or on_lines(d)


async def delete_recipe_as_agent(
    caller: ToolCaller, me: CallerActor, recipe_id: str
) -> object:
    target = await Db(caller.actor).get_recipe(me.household_id, recipe_id)
    if target is not None and is_draft(target):
        raise ValueError(
            f"{target.name} is a draft: discard it with discard_recipe_draft instead."
        )

    async def write(
        rec: SnapshotRecorder, _household_id: str, notify: Notify
    ) -> DestructiveWrite[bool]:
        db = Db(caller.actor, rec.tx)

        async def body() -> tuple[Recipe | None, tuple[str, ...], bool]:
            recipe = await db.get_recipe(me.household_id, recipe_id)
            ingredient_ids = [
                r.id for r in await db.list_ingredients(me.household_id, recipe_id)
            ]
            uncaptured: tuple[str, ...] = ()
            if recipe is not None:
                report = await rec.capture_cascade("recipes", [{"id": recipe_id}])
                uncaptured = tuple(report.uncaptured)
            await capture_dismissals(
                rec, me.household_id, _recipe_dismissals(recipe_id, ingredient_ids)
            )
            deleted = await delete_recipe(
                db, me.household_id, recipe_id, me.user_id, me.is_owner, notify
            )
            return recipe, uncaptured, deleted

        recipe, uncaptured, deleted = await with_recipe_lock(
            db, me.household_id, recipe_id, body, resnapshot=False
        )
        return DestructiveWrite(
            value=deleted,
            summary=f"Deleted recipe {recipe.name if recipe else recipe_id}"
            f"{uncaptured_note(uncaptured)}",
            changed=deleted,
        )

    done = await run_destructive(caller, "delete_recipe", write)
    if isinstance(done, Refused):
        return done.result
    return with_undo(
        f"Deleted recipe {recipe_id}."
        if done.value
        else f"No recipe found with id {recipe_id}.",
        done.undo,
    )


async def discard_draft_as_agent(
    caller: ToolCaller, me: CallerActor, recipe_id: str
) -> object:
    db0 = Db(caller.actor)
    recipe = await db0.get_recipe(me.household_id, recipe_id)
    if recipe is None:
        raise ValueError(f"No recipe found with id {recipe_id}.")
    if not is_draft(recipe):
        raise ValueError(
            f"{recipe.name} is saved, not a draft: delete it with delete_recipe."
        )
    assert_can_delete(recipe, me.user_id, me.is_owner)
    found = recipe

    async def write(
        rec: SnapshotRecorder, _household_id: str, _notify: Notify
    ) -> DestructiveWrite[bool]:
        db = Db(caller.actor, rec.tx)

        async def body() -> tuple[tuple[str, ...], bool]:
            ingredient_ids = [
                r.id for r in await db.list_ingredients(me.household_id, found.id)
            ]
            report = await rec.capture_cascade("recipes", [{"id": found.id}])
            await capture_dismissals(
                rec, me.household_id, _recipe_dismissals(found.id, ingredient_ids)
            )
            deleted = await db.delete_draft(me.household_id, found.id)
            return tuple(report.uncaptured), deleted

        uncaptured, deleted = await with_recipe_lock(
            db, me.household_id, found.id, body, resnapshot=False
        )
        return DestructiveWrite(
            value=deleted,
            summary=f"Discarded draft {found.name}{uncaptured_note(uncaptured)}",
            changed=deleted,
        )

    done = await run_destructive(caller, "discard_recipe_draft", write)
    if isinstance(done, Refused):
        return done.result
    if done.value:
        text = f"Discarded the draft {found.name}."
    elif await db0.get_recipe(me.household_id, found.id):
        text = f"{found.name} was already saved, so it was not discarded."
    else:
        text = f"No recipe found with id {recipe_id}."
    return with_undo(text, done.undo)


async def remove_ingredient_as_agent(
    caller: ToolCaller, recipe_id: str, ingredient_id: str
) -> object:
    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[bool]:
        db = Db(caller.actor, rec.tx)

        # The recipe's lock (its row, then its foods) before the captures lock the
        # line and the recipe row, in the api's lock order.
        async def body() -> tuple[Recipe | None, Ingredient | None, bool]:
            recipe = await db.get_recipe(household_id, recipe_id)
            ingredient = next(
                (
                    r
                    for r in await db.list_ingredients(household_id, recipe_id)
                    if r.id == ingredient_id
                ),
                None,
            )
            await rec.capture_cascade("recipe_ingredients", [{"id": ingredient_id}])
            await capture_dismissals(
                rec, household_id, dismissed_on("recipe_ingredient", [ingredient_id])
            )
            await rec.capture_by_ids("recipes", [recipe_id], "updated")
            await rec.capture_by_keys(
                "recipe_imports", [{"recipe_id": recipe_id}], "updated"
            )
            removed = await remove_recipe_ingredient(
                db, household_id, recipe_id, ingredient_id
            )
            return recipe, ingredient, removed

        recipe, ingredient, removed = await with_recipe_lock(
            db, household_id, recipe_id, body
        )
        return DestructiveWrite(
            value=removed,
            summary=f"Removed {ingredient.display_name if ingredient else ingredient_id} "
            f"from recipe {recipe.name if recipe else recipe_id}",
            changed=removed,
        )

    done = await run_destructive(caller, "remove_recipe_ingredient", write)
    if isinstance(done, Refused):
        return done.result
    return with_undo(
        f"Removed ingredient {ingredient_id}."
        if done.value
        else f"No ingredient {ingredient_id}.",
        done.undo,
    )


async def clear_variant_as_agent(
    caller: ToolCaller,
    me_user_id: str,
    recipe_id: str,
    member_id: str,
    ingredient_id: str | None,
) -> object:
    async def write(
        rec: SnapshotRecorder, household_id: str, _notify: Notify
    ) -> DestructiveWrite[int]:
        db = Db(caller.actor, rec.tx)
        await repo.lock_versions(rec.tx, recipe_id)
        if await repo.hold_recipe(rec.tx, household_id, recipe_id):
            await hold_recipe_foods(rec.tx, household_id, [recipe_id])
        ref = js_trim(ingredient_id).lower() if ingredient_id is not None else ""
        mine = [
            r
            for r in await db.list_overrides(household_id, recipe_id)
            if r.user_id.lower() == member_id.lower()
            and (
                not ref
                or r.id.lower() == ref
                or (r.ingredient_id is not None and r.ingredient_id.lower() == ref)
            )
        ]
        await rec.capture_by_ids(
            "recipe_variant_overrides", [r.id for r in mine], "deleted"
        )
        cleared = await clear_recipe_variant(
            db,
            household_id=household_id,
            recipe_id=recipe_id,
            user_id=member_id,
            ingredient_id=ingredient_id,
        )
        return DestructiveWrite(
            value=cleared,
            summary=f"Cleared {cleared} change{'' if cleared == 1 else 's'} to a recipe "
            "version",
            changed=cleared > 0,
        )

    done = await run_destructive(
        caller,
        "clear_recipe_variant",
        write,
        target=member_id,
        others_action="recipe.edit_person",
    )
    if isinstance(done, Refused):
        return done.result
    n = done.value
    changes = f"{n} change{'' if n == 1 else 's'}"
    if member_id == me_user_id:
        text = (
            f"Cleared {changes}: your version of the recipe is the base again."
            if n > 0
            else "You had no changes to take back."
        )
    else:
        text = (
            f"Cleared {changes}: the version of {member_id} is the base again."
            if n > 0
            else f"{member_id} had no changes to take back."
        )
    return with_undo(text, done.undo)


# ======== wire shapes shared by the tools and routes


def recipe_fields(recipe: Recipe) -> dict[str, Any]:
    """``recipeFields``."""
    return js_json(
        {
            "id": recipe.id,
            "name": recipe.name,
            "yield_portions": recipe.yield_portions,
            "creator_id": recipe.creator_id,
            "instructions": recipe.instructions,
            "source_url": recipe.source_url,
            "tags": list(recipe.tags),
            "notes": recipe.notes,
            "prep_minutes": recipe.prep_minutes,
            "cook_minutes": recipe.cook_minutes,
            "verification": recipe.verification,
            "draft_expires_at": recipe.draft_expires_at
            if recipe.verification == "unverified"
            else None,
        }
    )


# ======== cooking (the cook half of ``stock.ts``)


@dataclass(frozen=True, slots=True)
class CookShortfall:
    food_id: str
    display_name: str
    amount: float
    unit: str
    unknown_factor: bool = False


@dataclass(frozen=True, slots=True)
class Unmeasured:
    food_id: str | None
    display_name: str


@dataclass(frozen=True, slots=True)
class CookStep:
    kind: Literal["unlinked", "draw"]
    display_name: str
    food_id: str
    need: float
    unit: str


def plan_cook_steps(
    lines: Sequence[NeedLine | Ingredient],
    yield_portions: float,
    total_portions: float,
    deduct_stock: bool = True,
) -> tuple[list[CookStep], list[Unmeasured]]:
    """``planCookSteps``: what each ingredient asks of the fridge."""
    steps: list[CookStep] = []
    unmeasured: list[Unmeasured] = []
    scale = total_portions / yield_portions
    for line in lines:
        if line.quantity is None:
            unmeasured.append(Unmeasured(line.food_id, line.display_name))
            continue
        if not deduct_stock:
            continue
        need = round_amount(line.quantity.amount * scale)
        if not line.food_id:
            steps.append(
                CookStep("unlinked", line.display_name, "", need, line.quantity.unit)
            )
            continue
        if not need > 0:
            continue
        steps.append(
            CookStep("draw", line.display_name, line.food_id, need, line.quantity.unit)
        )
    return steps, unmeasured


async def _load_cookable(
    db: Db,
    household_id: str,
    recipe_id: str,
    total_portions: float,
    members: Sequence[MemberPortion],
) -> tuple[Recipe, list[NeedLine], float]:
    """``loadCookableRecipe`` and ``cookBasis``: the lines (each person's version
    totalled), and the yield they scale by (the total itself)."""
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None:
        raise kitchen.StockInputError("Unknown recipe.")
    if recipe.verification == "unverified":
        await assert_recipe_verified(db, household_id, recipe_id)
    if not _finite(total_portions) or total_portions <= 0:
        raise kitchen.StockInputError("Enter portions greater than zero.")
    base = await db.list_ingredients(household_id, recipe.id)
    overrides = await db.list_overrides(household_id, recipe.id) if members else []
    listed = await with_foods(db, lambda store: foods.list_foods(store, household_id))
    lines = recipe_needs(
        ingredients=base,
        yield_portions=recipe.yield_portions,
        overrides=overrides,
        members=members,
        total_portions=total_portions,
        recipe_id=recipe.id,
        catalog=own_weights_of(listed),
    )
    return recipe, lines, total_portions


@dataclass(frozen=True, slots=True)
class CookResult:
    total_portions: float
    shortfalls: list[CookShortfall]
    unmeasured: list[Unmeasured]
    # ``submit_key`` named a cook that already ran: nothing was taken.
    already_cooked: bool = False
    # The meals the cook logged (Ate it), in the order of ``CookLog.people``.
    meal_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CookLog:
    """Ate it: the meals a cook logs for these people now, in the cook's own
    transaction, each at their portions of their own version, under ``meal_type``."""

    people: Sequence[MemberPortion]
    meal_type: str


async def cook_recipe(
    actor: Actor,
    household_id: str,
    recipe_id: str,
    total_portions: float,
    *,
    members: Sequence[MemberPortion] = (),
    deduct_stock: bool = True,
    actor_user_id: str | None = None,
    submit_key: str | None = None,
    log: CookLog | None = None,
    meal_id: str | None = None,
) -> CookResult:
    """``cookRecipe``: take each ingredient from the fridge through the ledger.

    ``meal_id`` (Cooked it from Today's ⋯) is the recipe meal the cook started from,
    on any day: it must be a meal of this household that holds this recipe, and every
    ledger row the cook writes carries it, so the readers of what the meals miss
    count that meal (and its recipe, day and slot) as cooked, not whatever else the
    recipe has on the day of the press (``cooked_meal_ids``). Ate it (``log``) takes
    no ``meal_id``: its meals are logged now, each on its person's own today, and
    its rows name no meal, so the press-day rule ticks every one of them.

    ``log`` (Ate it) logs one meal per person in the same transaction, after the
    stock moves, under ``<submit key>:<member>:<today>`` (else a fresh key): a
    cook that is refused logs nothing, and a repeat of its submit logs nothing
    more. Its people are checked before any stock moves.

    ``submit_key`` is one submit of the cook sheet: it names the ledger rows the
    cook writes (``kitchen.cook_movement_id``), so a second cook under it finds
    them and takes nothing (``already_cooked``). It is read after the item locks,
    so of two submits in flight the second waits for the first and then sees it.

    One transaction. Before any write it takes the api's lock order (foods, then
    items; ``kitchen.lock_foods_then_items``): a key-share lock on every food its
    lines and the cooking members' versions draw (and the food of every item it may
    draw from, a product's included), then every fridge item it could draw from, by
    id. The recipe and its lines are read again once those are held, so a merge of
    one of its foods is waited for (or waits for the cook) and a line the merge
    repointed is cooked from the kept food's stock, as a cook after the merge is;
    each draw then takes the oldest expiry first as TS's does. A cook and any other
    api write on the same foods and items queue in one order and never deadlock."""
    logged_for: list[MemberPortion] = []
    log_slot = ""
    if log is not None:
        if meal_id is not None:
            raise RecipeInputError(
                "Ate it logs its own meals; only Cooked it names a meal."
            )
        logged_for = check_log_people(log.people)
        log_slot = check_log_slot(log.meal_type)
        await require_household_people(actor, household_id, logged_for)
    async with run(actor) as tx:
        if meal_id is not None and not await nutrition.meal_holds_recipe(
            tx, household_id, meal_id, recipe_id
        ):
            raise RecipeInputError("That meal does not have this recipe.")
        db = Db(actor, tx)
        store = FoodsStore(tx)
        loaded: list[tuple[Recipe, list[CookStep], list[Unmeasured]]] = []

        async def plan() -> kitchen.FoodsAndItems:
            recipe, lines, yield_portions = await _load_cookable(
                db, household_id, recipe_id, total_portions, members
            )
            steps, unmeasured = plan_cook_steps(
                lines, yield_portions, total_portions, deduct_stock
            )
            loaded[:] = [(recipe, steps, unmeasured)]
            draws = [s for s in steps if s.kind == "draw"]
            if not draws:
                return (frozenset(), frozenset())
            items = await kitchen.list_items(tx, household_id)
            ids = list(
                dict.fromkeys(
                    [
                        *(i.food_id for i in items if i.food_id),
                        *(s.food_id for s in draws),
                    ]
                )
            )
            family = await foods.foods_by_ids(store, household_id, ids)
            pool = [
                item
                for step in draws
                for item in kitchen.decrement_pool(items, family, step.food_id, None)
            ]
            return (
                frozenset(
                    [
                        *(s.food_id for s in draws),
                        *(i.food_id for i in pool if i.food_id),
                    ]
                ),
                frozenset(i.id for i in pool),
            )

        if log is not None:
            # The meals Ate it writes hold the recipe ``for share``. A recipe comes
            # before its foods (``kitchen/repository.py``), so the cook takes it
            # first: after the foods it would wait for a Saved bulk delete that holds
            # the recipe and wants those foods, a deadlock.
            await repo.share_recipe(tx, household_id, recipe_id)
        await kitchen.lock_foods_then_items(tx, household_id, plan)
        recipe, steps, unmeasured = loaded[-1]
        try:
            for step in steps:
                if step.kind == "draw":
                    await foods.find_food_by_id(store, household_id, step.food_id)
        except foods.FoodsInputError as err:
            raise kitchen.StockInputError(str(err.detail)) from err
        key = submit_key or None
        if key is not None and await kitchen.has_movement(
            tx, household_id, kitchen.cook_claim_id(household_id, recipe.id, key)
        ):
            return CookResult(total_portions, [], unmeasured, already_cooked=True)
        ordinal = itertools.count()
        mint = (
            None
            if key is None
            else lambda: kitchen.cook_movement_id(
                household_id, recipe.id, key, next(ordinal)
            )
        )
        shortfalls: list[CookShortfall] = []
        for step in steps:
            if step.kind == "unlinked":
                shortfalls.append(
                    CookShortfall(step.food_id, step.display_name, step.need, step.unit)
                )
                continue
            applied = await kitchen.apply_movement_in(
                tx,
                kitchen.MovementInput(
                    household_id=household_id,
                    food_id=step.food_id,
                    delta=-step.need,
                    unit=step.unit,
                    reason="cook",
                    recipe_id=recipe.id,
                    meal_id=meal_id,
                    actor_user_id=actor_user_id,
                    new_movement_id=mint,
                ),
            )
            if applied.shortfall is not None:
                s = applied.shortfall
                shortfalls.append(
                    CookShortfall(s.food_id, s.display_name, s.amount, s.unit)
                )
        meal_ids: list[str] = []
        if log is not None:
            now = clock.now()
            days: dict[str, list[profile.RangeDay]] = {}
            for person in logged_for:
                tz = await nutrition.viewer_timezone(actor, person.user_id)
                days[person.user_id] = [
                    profile.RangeDay(profile.date_in_tz(now, tz), profile.js_iso(now))
                ]
            written = await write_recipe_meals(
                actor,
                tx,
                household_id,
                recipe.id,
                people=logged_for,
                days=days,
                meal_type=log_slot,
                log_batch_id=None,
                key_prefix=key,
            )
            # Ate it's cook rows name no meal: its meals are logged now, each on its
            # person's own today, so the press-day rule ticks every one of them,
            # whatever their zones (a stamped first meal would tick only its day).
            meal_ids = [str(w.meal["id"]) for w in written]
    return CookResult(total_portions, shortfalls, unmeasured, meal_ids=tuple(meal_ids))


@dataclass(frozen=True, slots=True)
class PreviewLine:
    food_id: str
    display_name: str
    from_item_id: str
    unit: str
    before: float
    after: float


@dataclass(frozen=True, slots=True)
class CookPreview:
    total_portions: float
    lines: list[PreviewLine]
    shortfalls: list[CookShortfall]
    unmeasured: list[Unmeasured]


def cook_preview(
    lines: Sequence[NeedLine | Ingredient],
    yield_portions: float,
    servings: float,
    items: Sequence[kitchen.Item],
    catalog: Mapping[str, Food],
    effective: Mapping[str, EffectiveFood],
) -> CookPreview:
    """``cookPreview``: the dry run of a cook, against a copy of the stock that each
    earlier ingredient has already drawn down."""
    if not _finite(servings) or servings <= 0:
        raise kitchen.StockInputError("Enter portions greater than zero.")
    steps, unmeasured = plan_cook_steps(lines, yield_portions, servings)
    family = {
        fid: replace(food, quick_logged=effective[fid].food.quick_logged)
        if food.quick_logged and fid in effective
        else food
        for fid, food in catalog.items()
    }
    stock = list(items)
    out: list[PreviewLine] = []
    shortfalls: list[CookShortfall] = []
    for step in steps:
        if step.kind == "unlinked":
            shortfalls.append(
                CookShortfall(step.food_id, step.display_name, step.need, step.unit)
            )
            continue
        food = catalog.get(step.food_id)
        if food is None or food.archived_at:
            raise kitchen.StockInputError("Unknown food.")
        eff = effective.get(step.food_id)
        plan = kitchen.plan_decrement(
            stock,
            family,
            food,
            eff.food if eff else food,
            step.food_id,
            -step.need,
            step.unit,
            None,
        )
        by_id = {e.item.id: e for e in plan.steps}
        for e in plan.steps:
            if not e.counted:
                continue
            out.append(
                PreviewLine(
                    e.item.food_id or step.food_id,
                    e.item.display_name,
                    e.item.id,
                    e.item.unit,
                    e.amount_before,
                    e.amount_after,
                )
            )
        nxt: list[kitchen.Item] = []
        for item in stock:
            e = by_id.get(item.id)
            if e is None:
                nxt.append(item)
            elif not e.remove:
                nxt.append(replace(item, amount=e.amount_after))
        stock = nxt
        if plan.shortfall > 0:
            shortfalls.append(
                CookShortfall(
                    food.id,
                    food.name,
                    plan.shortfall,
                    plan.unit,
                    plan.skipped_for_units,
                )
            )
    return CookPreview(servings, out, shortfalls, unmeasured)


def is_cook_preview_unavailable(err: BaseException) -> bool:
    return isinstance(
        err,
        kitchen.StockInputError
        | RecipeInputError
        | RecipeUnverifiedError
        | foods.FoodsInputError,
    )


async def preview_cook_recipe(
    db: Db,
    household_id: str,
    recipe_id: str,
    total_portions: float,
    members: Sequence[MemberPortion] = (),
) -> CookPreview:
    _recipe, lines, yield_portions = await _load_cookable(
        db, household_id, recipe_id, total_portions, members
    )
    async with db.tx() as tx:
        items = await kitchen.list_items(tx, household_id)
        ids = [*(i.food_id for i in items), *(line.food_id for line in lines)]
        store = FoodsStore(tx)
        catalog = await foods.foods_by_ids(store, household_id, ids)
        effective = await foods.effective_foods_by_ids(store, household_id, ids)
    return cook_preview(
        lines, yield_portions, total_portions, items, catalog, effective
    )


def cook_preview_wire(p: CookPreview) -> dict[str, Any]:
    return js_json(
        {
            "total_portions": p.total_portions,
            "lines": [
                {
                    "food_id": ln.food_id,
                    "display_name": ln.display_name,
                    "from_item_id": ln.from_item_id,
                    "unit": ln.unit,
                    "before": ln.before,
                    "after": ln.after,
                }
                for ln in p.lines
            ],
            "shortfalls": [
                {
                    "food_id": s.food_id or None,
                    "display_name": s.display_name,
                    "amount": s.amount,
                    "unit": s.unit,
                    "unknown_factor": s.unknown_factor,
                }
                for s in p.shortfalls
            ],
            "unmeasured": [
                {"food_id": u.food_id, "display_name": u.display_name}
                for u in p.unmeasured
            ],
            "cookable": not p.shortfalls,
        }
    )


# ---- step mentions (``domain/recipe-mentions.ts``, ``recipe-mention-words.ts``)
#
# Foods a recipe's steps name that its ingredient list does not. Pure and
# deterministic. A warning is advice, never a verification problem, and the matcher
# would rather miss a gap than raise a false one. Offsets are JS (UTF-16) offsets on
# the wire, as TS's are.


def _split(text: str) -> list[str]:
    return text.split("|")


_M_NEVER_FLAGGED = frozenset(_split("water|ice"))

_M_VERB_LIKE_FOODS = tuple(
    _split("bread|butter|cream|flour|oil|pepper|salt|squash|sugar")
)

_M_OBJECT_OPENERS = frozenset(_split("a|an|it|that|the|them|this|your"))

_M_ORANGE_LEADS = frozenset(_split("a|an|each|half|of|some|the|with"))

_M_EQUIPMENT_WORDS = frozenset(
    _split(
        "board|bowl|brush|cooker|cutter|cloth|dish|filter|glass|grater|grinder|keeper|"
        "knife|knives|maker|masher|mill|mold|mould|pan|paper|peeler|pot|press|rack|ring|"
        "scale|shaker|slicer|spoon|squeezer|steamer|timer"
    )
)

_M_LEAVE_OUT_CUES = frozenset(_split("avoid|no|not|omit|skip|without"))

_M_NEGATIONS = frozenset(_split("cannot|never|not"))

_M_INCLUSION_VERBS = frozenset(
    _split(
        "add|adding|buy|buying|get|getting|have|having|include|including|need|needing|"
        "put|putting|use|using|want|wanting"
    )
)

_M_INCLUSION_IN_VERBS = frozenset(_split("fold|mix|pour|stir|toss|whisk"))

_M_TIMING_WORDS = frozenset(_split("after|before|first|until|yet"))

_M_TIMING_PHRASES = (
    ("too", "early"),
    ("too", "soon"),
    ("all", "at", "once"),
    ("at", "once"),
    ("right", "away"),
)

_M_CUE_FILLERS = frozenset(_split("a|an|any|extra|more|some|the"))

_M_NEGATION_ADVERBS = frozenset(_split("also|ever|even|have|just|need|really|to|want"))

_M_SUBSTITUTION_WORDS = frozenset(
    _split("substitute|substituted|substituting|substitution")
)

_M_HYPHEN_AFTER_MODIFIERS = frozenset(
    _split(
        "based|brown|color|colored|colour|coloured|crusted|filled|flavored|flavoured|"
        "free|friendly|glazed|gold|golden|green|infused|less|like|pink|red|rich|safe|"
        "scented|shaped|size|sized|stuffed|style|yellow"
    )
)

_M_SIZE_WORDS = frozenset(_split("size|sized"))

_M_COMPARISON_NOUNS = frozenset(
    _split("colour|color|consistency|size|texture|thickness")
)

_M_LIKE_LEADS = frozenset(
    _split(
        "creamy|dense|dry|firm|fluffy|glossy|gooey|light|loose|pale|runny|smooth|soft|"
        "sticky|stiff|tender|thick|thin|wet"
    )
)

_M_HYPHEN_BEFORE_MODIFIERS = frozenset(
    _split("low|no|non|reduced|zero|one|two|three|four|five|six|seven|eight|nine|ten")
)

_M_HYPHEN_BLENDS = frozenset(_split("garlic-herb|lemon-herb|lemon-pepper"))

_M_RACK_CUTS = frozenset(_split("beef|goat|lamb|pork|rib|veal|venison"))

_M_NOTE_WORDS = frozenset(
    _split(
        "beaten|boiled|chilled|chopped|cold|cooked|crushed|cubed|diced|dried|finely|"
        "fresh|frozen|grated|ground|halved|hot|large|lightly|medium|melted|minced|"
        "peeled|raw|ripe|roughly|shredded|sliced|small|softened|thinly|toasted|warm|"
        "whisked"
    )
)

_M_MEASURE_WORDS = frozenset(
    _split(
        "bag|bar|block|bottle|box|bunch|bundle|can|carton|clove|cube|cup|dash|drop|"
        "fillet|g|gallon|gram|handful|head|inch|jar|kg|kilogram|l|lb|liter|litre|ml|"
        "ounce|oz|packet|piece|pinch|pint|pound|quart|rib|slice|sprig|stalk|stick|strip|"
        "tbsp|teaspoon|tablespoon|tin|tsp|wedge"
    )
)

_M_BUNDLED_MENTION_WORDS = tuple(
    _split(
        "egg|egg white|egg yolk|milk|buttermilk|coconut milk|evaporated milk|"
        "condensed milk|almond milk|oat milk|soy milk|rice milk|cashew milk|butter|"
        "almond butter|cashew butter|ghee|cream|cashew cream|coconut cream|"
        "cream of tartar|heavy cream|whipping cream|sour cream|cream cheese|yogurt|"
        "cheese|cheddar|mozzarella|parmesan|feta|ricotta|goat cheese|gruyere|halloumi|"
        "mascarpone|flour|all-purpose flour|bread flour|cornstarch|cornmeal|breadcrumb|"
        "panko|oat|rolled oat|rice|white rice|brown rice|basmati rice|jasmine rice|"
        "rice noodle|egg noodle|noodle|ramen|pasta|spaghetti|penne|macaroni|"
        "lasagna sheet|couscous|quinoa|bulgur|tortilla|pita|bread|bun|baguette|chicken|"
        "chicken breast|chicken thigh|chicken wing|turkey|beef|ground beef|steak|pork|"
        "ground pork|bacon|sausage|ham|lamb|salmon|tuna|cod|shrimp|tofu|tempeh|onion|"
        "red onion|scallion|shallot|leek|garlic|ginger|carrot|celery|potato|"
        "sweet potato|tomato|cherry tomato|cucumber|zucchini|eggplant|bell pepper|"
        "red pepper|green pepper|jalapeno|chili|chili flake|mushroom|broccoli|"
        "chinese broccoli|cauliflower|cabbage|spinach|kale|lettuce|arugula|bok choy|"
        "asparagus|green bean|pea|corn|avocado|pumpkin|squash|beetroot|radish|"
        "bean sprout|lemon|lime|orange|apple|banana|strawberry|blueberry|raspberry|"
        "mango|pineapple|coconut|raisin|lemon juice|lime juice|orange juice|lemon zest|"
        "lime zest|cilantro|parsley|basil|thai basil|mint|dill|chive|rosemary|thyme|"
        "sage|oregano|bay leaf|bay leaves|lemongrass|curry leaf|curry leaves|salt|"
        "sea salt|kosher salt|pepper|black pepper|white pepper|paprika|smoked paprika|"
        "cumin|turmeric|cinnamon|nutmeg|cardamom|chili powder|cayenne|garlic powder|"
        "onion powder|curry powder|garam masala|coriander seed|vanilla|vanilla extract|"
        "sesame seed|mustard|mustard seed|msg|oil|olive oil|vegetable oil|canola oil|"
        "sesame oil|coconut oil|sunflower oil|vinegar|rice vinegar|white vinegar|"
        "apple cider vinegar|balsamic vinegar|soy sauce|dark soy sauce|light soy sauce|"
        "fish sauce|oyster sauce|hoisin sauce|worcestershire sauce|hot sauce|sriracha|"
        "tomato sauce|tomato paste|ketchup|mayonnaise|gochujang|miso|tahini|"
        "peanut butter|honey|maple syrup|molasses|sugar|brown sugar|powdered sugar|"
        "baking powder|baking soda|yeast|chocolate|chocolate chip|cocoa|cocoa powder|"
        "peanut|almond|walnut|cashew|pecan|pine nut|chickpea|lentil|black bean|"
        "kidney bean|broth|chicken broth|beef broth|vegetable broth|wine|white wine|"
        "red wine|beer|sake|mirin|coffee"
    )
)

_M_OWN_FOODS = tuple(
    _split(
        "peanut butter|coconut milk|evaporated milk|condensed milk|almond milk|oat milk|"
        "soy milk|rice milk|cashew milk|almond butter|cashew butter|cashew cream|"
        "coconut cream|cream of tartar|cream cheese|sour cream|sweet potato|bell pepper|"
        "red pepper|green pepper|sesame oil|coconut oil"
    )
)

_M_NOT_FOOD_WORDS = tuple(
    _split(
        "bake|barbecue|batter|blanch|blend|boil|bowl|braise|broil|brown|cake|chop|coat|"
        "cook|crumble|cube|date|dice|dough|dressing|drizzle|filling|fold|fry|garnish|"
        "grate|grill|grind|herb|knead|marinade|marinate|mash|melt|mince|mix|mixture|pan|"
        "paste|pie|poach|pot|press|reduce|rest|roast|sauce|saute|sear|season|seasoning|"
        "serve|shred|simmer|skillet|slice|soak|spice|steam|stew|stir|stuff|thicken|"
        "toast|topping|toss|whip|whisk|wok"
    )
)

_M_PART_WORDS = tuple(_split("juice|peel|rind|white|yolk|zest"))

_M_SYNONYMS = (
    _split("scallion|green onion|spring onion"),
    _split("parmesan|parmigiano-reggiano"),
    _split("cilantro|coriander"),
    _split("coriander seed|ground coriander|coriander powder"),
    _split("breadcrumb|bread crumb"),
    _split("yogurt|yoghurt"),
    _split("chili flake|red pepper flake|chilli flake"),
    _split("cornstarch|corn starch"),
    _split("zucchini|courgette"),
    _split("eggplant|aubergine"),
    _split("shrimp|prawn"),
    _split("chili|chilli"),
    _split("broth|stock"),
)

_M_KINDS = {
    "beef": _split("steak|sirloin|ribeye|brisket|chuck|short rib"),
    "bread": _split("baguette|ciabatta|sourdough|brioche|focaccia|pita"),
    "cheese": _split(
        "cheddar|mozzarella|parmesan|parmigiano|pecorino|feta|ricotta|gruyere|halloumi|mascarpone|provolone|gouda|brie|swiss|cotija|paneer|monterey jack"
    ),
    "breadcrumb": _split("panko"),
    "broth": _split("bouillon"),
    "chicken": _split("thigh|breast|drumstick|wing|cutlet"),
    "hot sauce": _split("sriracha"),
    "lettuce": _split("romaine|iceberg|little gem"),
    "mushroom": _split("shiitake|portobello|cremini|enoki"),
    "noodle": _split("udon|soba|ramen|somen|vermicelli|lo mein|chow mein|glass noodle"),
    "oil": _split("ghee"),
    "onion": _split("scallion"),
    "pasta": _split(
        "spaghetti|penne|macaroni|linguine|fettuccine|tagliatelle|fusilli|rigatoni|farfalle|lasagna|orzo|ziti|rotini|angel hair"
    ),
    "pepper": _split(
        "jalapeno|bell pepper|chili|serrano|habanero|poblano|cayenne|peppercorn|black peppercorn"
    ),
    "rice": _split("basmati|jasmine|arborio|sushi rice|risotto"),
    "sausage": _split("chorizo|bratwurst"),
}


@dataclass(frozen=True, slots=True)
class MentionWarning:
    food: str
    key: str
    food_id: str | None
    excerpt: str
    step_index: int
    start: int
    end: int
    excerpt_start: int
    excerpt_end: int
    amount: float | None
    note: str | None
    message: str


@dataclass(frozen=True, slots=True)
class MentionIngredient:
    name: str
    food_name: str | None = None
    food_id: str | None = None
    generic_food_id: str | None = None
    generic_food_name: str | None = None


_EXCERPT_MAX = 160
_NUMBER_WORDS: dict[str, float] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "half": 0.5,
}
_UNICODE_FRACTIONS: dict[str, float] = {
    "¼": 0.25,
    "½": 0.5,
    "¾": 0.75,
    "⅓": 1 / 3,
    "⅔": 2 / 3,
}


def _u16(text: str) -> int:
    """JS ``length`` of ``text``: astral characters count twice."""
    return len(text) + sum(1 for c in text if ord(c) > 0xFFFF)


def _mention_fold(text: str) -> str:
    """``fold``: lower-case, accents off, one character for one (JS length)."""
    out: list[str] = []
    for c in unicodedata.normalize("NFC", text):
        folded = "".join(
            ch
            for ch in unicodedata.normalize("NFD", c)
            if not unicodedata.category(ch).startswith("M")
        ).lower()
        out.append(folded if _u16(folded) == _u16(c) else c)
    return "".join(out)


@dataclass(frozen=True, slots=True)
class _Token:
    text: str
    start: int
    end: int
    break_before: bool
    hyphen_before: bool


_BREAK_CHARS = frozenset(",.;:!?()")
_DIGITS = frozenset("0123456789")


def _is_letter(c: str) -> bool:
    return unicodedata.category(c).startswith("L")


def _tokenize(folded: str) -> list[_Token]:
    """``tokenize``: ``\\p{L}+|\\d+(?:[./]\\d+)?|[¼½¾⅓⅔]``; a break stops phrases."""
    tokens: list[_Token] = []
    previous_end = 0
    i = 0
    n = len(folded)
    while i < n:
        c = folded[i]
        if _is_letter(c):
            j = i + 1
            while j < n and _is_letter(folded[j]):
                j += 1
        elif c in _DIGITS:
            j = i + 1
            while j < n and folded[j] in _DIGITS:
                j += 1
            if j + 1 < n and folded[j] in "./" and folded[j + 1] in _DIGITS:
                j += 2
                while j < n and folded[j] in _DIGITS:
                    j += 1
        elif c in _UNICODE_FRACTIONS:
            j = i + 1
        else:
            i += 1
            continue
        gap = folded[previous_end:i]
        tokens.append(
            _Token(
                text=folded[i:j],
                start=i,
                end=j,
                break_before=not tokens or any(ch in _BREAK_CHARS for ch in gap),
                hyphen_before=gap in ("-", "\u2010"),
            )
        )
        previous_end = j
        i = j
    return tokens


def _plain_words(name: str) -> list[str]:
    key = foods.plural_free_food_key(_mention_fold(name))
    return key.split(" ") if key else []


@dataclass(frozen=True, slots=True)
class _Alias:
    source: tuple[str, ...]
    to: str


def _build_aliases() -> dict[str, list[_Alias]]:
    found: list[_Alias] = []
    for key, *others in _M_SYNONYMS:
        key_words = _plain_words(key)
        to = " ".join(key_words)
        if len(key_words) > 1:
            found.append(_Alias(tuple(key_words), to))
        for other in others:
            found.append(_Alias(tuple(_plain_words(other)), to))
    found.sort(key=lambda a: -len(a.source))
    by_first: dict[str, list[_Alias]] = {}
    for alias in found:
        by_first.setdefault(alias.source[0], []).append(alias)
    return by_first


_ALIASES = _build_aliases()


@dataclass(frozen=True, slots=True)
class _Unit:
    word: str
    first: int
    last: int


def _collapse(words: Sequence[str], joinable: Callable[[int], bool]) -> list[_Unit]:
    units: list[_Unit] = []
    i = 0
    while i < len(words):
        alias = next(
            (
                a
                for a in _ALIASES.get(words[i], ())
                if all(
                    i + k < len(words)
                    and words[i + k] == w
                    and (k == 0 or joinable(i + k))
                    for k, w in enumerate(a.source)
                )
            ),
            None,
        )
        length = len(alias.source) if alias else 1
        units.append(_Unit(alias.to if alias else words[i], i, i + length - 1))
        i += length
    return units


def _match_words(name: str) -> list[str]:
    return [u.word for u in _collapse(_plain_words(name), lambda _i: True)]


def _id_of(name: str) -> str:
    return " ".join(_match_words(name))


def _stems(words: Iterable[str]) -> frozenset[str]:
    return frozenset(_id_of(w) for w in words)


_NOT_FOOD_STEMS = _stems(_M_NOT_FOOD_WORDS)
_VERB_LIKE_STEMS = _stems(_M_VERB_LIKE_FOODS)
_OWN_FOOD_IDS = _stems(_M_OWN_FOODS)
_MEASURE_STEMS = _stems(_M_MEASURE_WORDS)
_PART_STEMS = _stems(_M_PART_WORDS)
_KINDS_BY_HEAD = {
    _id_of(head): [_match_words(k) for k in kinds] for head, kinds in _M_KINDS.items()
}
_FRACTION_RE = re.compile(r"[0-9]+/[0-9]+\Z")
_DECIMAL_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?\Z")


def _number_of(token: str) -> float | None:
    if token in _NUMBER_WORDS:
        return _NUMBER_WORDS[token]
    if token in _UNICODE_FRACTIONS:
        return _UNICODE_FRACTIONS[token]
    if _FRACTION_RE.match(token):
        a, b = (float(p) for p in token.split("/"))
        return a / b if b else None
    if _DECIMAL_RE.match(token):
        return float(token)
    return None


@dataclass(slots=True)
class _Entry:
    words: list[str]
    id: str
    canonical: str
    catalog_only: bool
    food_id: str | None = None


@dataclass(slots=True)
class _Vocabulary:
    by_id: dict[str, _Entry]
    by_first_word: dict[str, list[_Entry]]


def _build_vocabulary(catalog: Sequence[tuple[str, str | None]]) -> _Vocabulary:
    by_id: dict[str, _Entry] = {}
    for word in _M_BUNDLED_MENTION_WORDS:
        words = _match_words(word)
        if not words:
            continue
        key = " ".join(words)
        by_id[key] = _Entry(
            words, key, foods.loose_food_key(_mention_fold(word)), catalog_only=False
        )
    for name, food_id in catalog:
        words = _match_words(name)
        if not words:
            continue
        key = " ".join(words)
        bundled = by_id.get(key)
        by_id[key] = _Entry(
            words,
            key,
            bundled.canonical if bundled else foods.loose_food_key(_mention_fold(name)),
            catalog_only=bundled is None,
            food_id=food_id,
        )
    by_first: dict[str, list[_Entry]] = {}
    for entry in by_id.values():
        by_first.setdefault(entry.words[0], []).append(entry)
    for entries in by_first.values():
        entries.sort(key=lambda e: -len(e.words))
    return _Vocabulary(by_id, by_first)


def _bundled_canonical() -> dict[str, str]:
    out: dict[str, str] = {}
    for word in _M_BUNDLED_MENTION_WORDS:
        key = _id_of(word)
        if key:
            out[key] = foods.loose_food_key(_mention_fold(word))
    return out


_BUNDLED_CANONICAL = _bundled_canonical()


def mention_key(text: str) -> str:
    """``mentionKey``: the key a warning for ``text`` carries, whatever its spelling."""
    return _BUNDLED_CANONICAL.get(_id_of(text)) or foods.loose_food_key(
        _mention_fold(text)
    )


def _is_never_flagged(entry: _Entry) -> bool:
    if any(w in _M_NEVER_FLAGGED for w in entry.words):
        return True
    return len(entry.words) == 1 and entry.id in _NOT_FOOD_STEMS


@dataclass(slots=True)
class _Pantry:
    food_ids: set[str]
    names: list[str]


def _build_pantry(ingredients: Sequence[MentionIngredient]) -> _Pantry:
    food_ids: set[str] = set()
    names: list[str] = []
    for ingredient in ingredients:
        if ingredient.food_id is not None:
            food_ids.add(ingredient.food_id)
        if ingredient.generic_food_id is not None:
            food_ids.add(ingredient.generic_food_id)
        for name in (
            ingredient.name,
            ingredient.food_name,
            ingredient.generic_food_name,
        ):
            if not name:
                continue
            names.append(f" {' '.join(_match_words(name))} ")
    return _Pantry(food_ids, names)


def _lists_run(pantry: _Pantry, words: Sequence[str]) -> bool:
    needle = f" {' '.join(words)} "
    return any(needle in name for name in pantry.names)


def _is_covered(pantry: _Pantry, vocabulary: _Vocabulary, entry: _Entry) -> bool:
    if entry.food_id is not None and entry.food_id in pantry.food_ids:
        return True
    if _lists_run(pantry, entry.words):
        return True
    for kind in _KINDS_BY_HEAD.get(entry.id, ()):
        if _lists_run(pantry, kind):
            return True
    if len(entry.words) > 1 and entry.words[-1] in _PART_STEMS:
        head = entry.words[:-1]
        whole = vocabulary.by_id.get(" ".join(head))
        if (
            _is_covered(pantry, vocabulary, whole)
            if whole
            else _lists_run(pantry, head)
        ):
            return True
    if entry.id in _OWN_FOOD_IDS:
        return False
    for start in range(1, len(entry.words)):
        tail = vocabulary.by_id.get(" ".join(entry.words[start:]))
        if tail and _is_covered(pantry, vocabulary, tail):
            return True
    return False


_SENTENCE_END = re.compile(rf"[.!?;]+(?={JS_WS}|\Z)")


def _sentence_at(step: str, index: int) -> tuple[str, int]:
    start = 0
    for m in _SENTENCE_END.finditer(step):
        end = m.end()
        if index < end:
            return step[start:end], start
        start = end
    return step[start:], start


def _js_trim_start(text: str) -> str:
    trimmed = js_trim(text)
    if not trimmed:
        return ""
    return text[text.index(trimmed) :]


def _to_units(text: str) -> str:
    """``text`` with each astral character split into its two UTF-16 surrogates, so
    indices, lengths and slices count UTF-16 code units, as JS strings do."""
    return "".join(
        char
        if ord(char) <= 0xFFFF
        else chr(0xD800 + ((ord(char) - 0x10000) >> 10))
        + chr(0xDC00 + ((ord(char) - 0x10000) & 0x3FF))
        for char in text
    )


def _from_units(units: str) -> str:
    """Back from ``_to_units``: surrogate pairs join; a lone half stays, as in JS."""
    return units.encode("utf-16-le", "surrogatepass").decode(
        "utf-16-le", "surrogatepass"
    )


def _clip_excerpt(sentence: str, mention_at: int) -> tuple[str, int]:
    """``clipExcerpt``: the sentence clipped around the mention. TS measures the
    window in UTF-16 code units, so the clip runs on those; the offsets in and out
    are code points, as the caller's are."""
    text, at = _clip_excerpt_units(
        _to_units(sentence), len(_to_units(sentence[:mention_at]))
    )
    return _from_units(text), len(_from_units(text[:at]))


def _clip_excerpt_units(sentence: str, mention_at: int) -> tuple[str, int]:
    lead = len(sentence) - len(_js_trim_start(sentence))
    text = js_trim(sentence)
    pos = max(0, mention_at - lead)
    if len(text) <= _EXCERPT_MAX:
        return text, pos
    start = max(0, pos - _EXCERPT_MAX // 2)
    to0 = min(len(text), start + _EXCERPT_MAX)
    start = max(0, to0 - _EXCERPT_MAX)
    to = to0
    if start > 0:
        space = text.find(" ", start)
        if space != -1 and space < pos:
            start = space + 1
    if to < len(text):
        space = text.rfind(" ", 0, to + 1)
        if space > pos:
            to = space
    ellipsis = "…" if start > 0 else ""
    tail = "…" if to < len(text) else ""
    return f"{ellipsis}{text[start:to]}{tail}", len(ellipsis) + pos - start


def _is_fraction(token: str) -> bool:
    return token in _UNICODE_FRACTIONS or bool(_FRACTION_RE.match(token))


_RATIO_RE = re.compile(r"([0-9]+)/([0-9]+)\Z")
_PERCENT_AFTER = re.compile(rf"{JS_WS}*(?:%|percent\b|per{JS_WS}?cent\b)", re.ASCII)
_RANGE_GAP = re.compile(f"{JS_WS}*[-\u2013]{JS_WS}*\\Z")


def _is_ratio(token: str) -> bool:
    m = _RATIO_RE.match(token)
    if not m:
        return False
    top, bottom = float(m[1]), float(m[2])
    return not (0 < top < bottom and bottom <= 16)


def _amount_ending_at(tokens: Sequence[_Token], folded: str, i: int) -> float | None:
    token = tokens[i]
    value = _number_of(token.text)
    if value is None:
        return None
    if _is_ratio(token.text):
        return None
    if _PERCENT_AFTER.match(folded[token.end :]):
        return None
    before = tokens[i - 1] if i >= 1 else None
    if before and not token.break_before:
        before_value = _number_of(before.text)
        gap = folded[before.end : token.start]
        if (
            before_value is not None
            and re.fullmatch(r"[0-9]+", before.text)
            and _is_fraction(token.text)
            and value < 1
            and js_trim(gap) == ""
        ):
            return before_value + value
        if before_value is not None and _RANGE_GAP.match(gap):
            return before_value
        low = tokens[i - 2] if i >= 2 else None
        if low and before.text in ("to", "or") and not before.break_before:
            low_value = _number_of(low.text)
            if low_value is not None:
                return low_value
    return value


def _amount_and_note(
    tokens: Sequence[_Token], folded: str, first_token: int, after_token: int
) -> tuple[float | None, str | None]:
    def leads_in(i: int) -> bool:
        return not tokens[i + 1].break_before

    i = first_token - 1
    note_words: list[str] = []
    while (
        i >= 0
        and leads_in(i)
        and len(note_words) < 3
        and tokens[i].text in _M_NOTE_WORDS
    ):
        note_words.insert(0, tokens[i].text)
        i -= 1
    after = tokens[after_token] if after_token < len(tokens) else None
    measured = (
        after is not None
        and not after.break_before
        and (next(iter(_plain_words(after.text)), None) or after.text)
        in _M_MEASURE_WORDS
    )
    amount = (
        _amount_ending_at(tokens, folded, i)
        if not measured and i >= 0 and leads_in(i)
        else None
    )
    return (
        amount if amount is not None and amount > 0 else None,
        " ".join(note_words) if note_words else None,
    )


def _is_not_used_as_food(
    entry: _Entry,
    units: Sequence[_Unit],
    tokens: Sequence[_Token],
    at: int,
    food_tokens: set[int],
) -> bool:
    unit = units[at]

    def raw_of(u: _Unit) -> str:
        return tokens[u.first].text

    prev = units[at - 1] if at > 0 and not tokens[unit.first].break_before else None
    next_at = at + len(entry.words)
    next_unit = units[next_at] if next_at < len(units) else None
    nxt = next_unit if next_unit and not tokens[next_unit.first].break_before else None
    if prev and prev.word in _M_NEVER_FLAGGED:
        return True
    if entry.id == "sake":
        return (
            prev is not None
            and raw_of(prev) == "the"
            and nxt is not None
            and raw_of(nxt) == "of"
        )
    if len(entry.words) != 1:
        return False
    if (
        entry.id in _MEASURE_STEMS
        and nxt
        and (raw_of(nxt) == "of" or nxt.first in food_tokens)
    ):
        return True
    if (entry.id in _VERB_LIKE_STEMS or entry.catalog_only) and nxt:
        if raw_of(nxt) in _M_OBJECT_OPENERS:
            return True
        starts_clause = at == 0 or tokens[unit.first].break_before
        if starts_clause and raw_of(nxt) not in ("and", "or"):
            return True
    if entry.id == "orange" and tokens[unit.first].text != "oranges":
        return not (
            prev
            and (
                raw_of(prev) in _M_ORANGE_LEADS
                or _number_of(tokens[prev.last].text) is not None
            )
        )
    return False


def _has_timing_after(tokens: Sequence[_Token], last: int) -> bool:
    for i in range(last + 1, len(tokens)):
        if tokens[i].break_before:
            return False
        if tokens[i].text in _M_TIMING_WORDS:
            return True
        for phrase in _M_TIMING_PHRASES:
            if all(
                i + k < len(tokens)
                and tokens[i + k].text == word
                and (k == 0 or not tokens[i + k].break_before)
                for k, word in enumerate(phrase)
            ):
                return True
    return False


def _starts_new_action(
    tokens: Sequence[_Token], food_tokens: set[int], lo: int, hi: int
) -> bool:
    for t in range(lo + 1, hi):
        text = tokens[t].text
        if text == "then":
            return True
        nxt = tokens[t + 1] if t + 1 < len(tokens) else None
        if text != "and" or not nxt:
            continue
        lists = (
            (t + 1) in food_tokens
            or nxt.text in _M_CUE_FILLERS
            or nxt.text in _M_NOTE_WORDS
            or _number_of(nxt.text) is not None
        )
        if not lists:
            return True
    return False


def _is_yardstick(tokens: Sequence[_Token], food_tokens: set[int], first: int) -> bool:
    j = first - 1
    while (
        j >= 0 and not tokens[j + 1].break_before and tokens[j].text in _M_CUE_FILLERS
    ):
        j -= 1
    if j >= 1 and not tokens[j].break_before and tokens[j].text == "of":
        return tokens[j - 1].text in _M_COMPARISON_NOUNS
    n = 0
    while n < 3 and j >= 0:
        if tokens[j + 1].break_before or j in food_tokens:
            return False
        if tokens[j].text == "like":
            lead = tokens[j - 1] if j >= 1 else None
            return tokens[j].break_before or (
                lead is not None
                and (lead.text in _M_LIKE_LEADS or lead.text.endswith("ly"))
            )
        n += 1
        j -= 1
    return False


def _is_negation_at(tokens: Sequence[_Token], k: int, start: int) -> bool:
    if k < start:
        return False
    text = tokens[k].text
    if text in _M_NEGATIONS:
        return True
    return text == "t" and k > start and tokens[k - 1].text.endswith("n")


def _is_left_out(
    tokens: Sequence[_Token], food_tokens: set[int], start: int, first: int, last: int
) -> bool:
    j = first - 1
    while j >= start:
        text = tokens[j].text
        bridges = (
            text in _M_CUE_FILLERS
            or text in _M_NOTE_WORDS
            or j in food_tokens
            or text in ("and", "or", "nor", "either")
        )
        if not bridges:
            break
        j -= 1
    if j < start:
        return False
    text = tokens[j].text
    prev = tokens[j - 1].text if j >= 1 else None

    def has(k: int) -> bool:
        return k >= start

    if tokens[j].hyphen_before and prev == "no" and has(j - 1):
        return True
    if text in _M_LEAVE_OUT_CUES:
        return not _is_negation_at(tokens, j - 1, start)
    if text == "out" and prev == "leave" and has(j - 1):
        return not _is_negation_at(tokens, j - 2, start)
    if text == "of" and prev == "instead" and has(j - 1):
        return True
    if text == "than" and prev == "rather" and has(j - 1):
        return True
    if text == "of" and prev == "place" and j >= 2 and tokens[j - 2].text == "in":
        return has(j - 2)
    verb = j
    if text == "in" and has(j - 1) and prev in _M_INCLUSION_IN_VERBS:
        verb = j - 1
    elif text not in _M_INCLUSION_VERBS:
        return False
    k = verb - 1
    while k >= start and tokens[k].text in _M_NEGATION_ADVERBS:
        k -= 1
    if k < start:
        return False
    if _is_negation_at(tokens, k, start):
        return not _has_timing_after(tokens, last)
    return tokens[k].text in _M_LEAVE_OUT_CUES and not _is_negation_at(
        tokens, k - 1, start
    )


def _is_not_asked(
    entry: _Entry,
    units: Sequence[_Unit],
    tokens: Sequence[_Token],
    at: int,
    food_tokens: set[int],
) -> bool:
    first = units[at].first
    last = units[at + len(entry.words) - 1].last
    after = tokens[last + 1] if last + 1 < len(tokens) else None
    before = tokens[first - 1] if first >= 1 else None
    if (
        tokens[first].hyphen_before
        and before
        and (
            before.text in _M_HYPHEN_BEFORE_MODIFIERS
            or f"{before.text}-{tokens[first].text}" in _M_HYPHEN_BLENDS
        )
    ):
        return True
    if (
        after
        and after.hyphen_before
        and (
            after.text in _M_HYPHEN_AFTER_MODIFIERS
            or f"{tokens[last].text}-{after.text}" in _M_HYPHEN_BLENDS
        )
    ):
        return True
    if after and not after.break_before:
        nxt = next(iter(_plain_words(after.text)), None) or after.text
        gear = after.text in _M_EQUIPMENT_WORDS or nxt in _M_EQUIPMENT_WORDS
        cut = nxt == "rack" and any(w in _M_RACK_CUTS for w in entry.words)
        if gear and not cut:
            return True
        if after.text in _M_SIZE_WORDS:
            return True
        after2 = tokens[last + 2] if last + 2 < len(tokens) else None
        if after.text == "instead" and (after2 is None or after2.text != "of"):
            return True
    start = first
    while start > 0 and not tokens[start].break_before:
        start -= 1
    if _is_left_out(tokens, food_tokens, start, first, last):
        return True
    if _is_yardstick(tokens, food_tokens, first):
        return True
    for i in range(start, len(tokens)):
        if i > start and tokens[i].break_before:
            break
        if tokens[i].text not in _M_SUBSTITUTION_WORDS:
            continue
        swapped = (
            not _starts_new_action(tokens, food_tokens, i, first)
            if i < first
            else not _starts_new_action(tokens, food_tokens, last, i)
        )
        if swapped:
            return True
    return False


def find_missing_mentions(
    instructions: str | None,
    ingredients: Sequence[MentionIngredient],
    vocabulary: Sequence[tuple[str, str | None]],
    dismissed: Sequence[str] = (),
) -> list[MentionWarning]:
    """``findMissingMentions``: the foods the steps name that no ingredient covers."""
    vocab = _build_vocabulary(vocabulary)
    pantry = _build_pantry(ingredients)
    dismissed_ids = {_id_of(d) for d in dismissed}
    seen: set[str] = set()
    warnings: list[MentionWarning] = []
    for step_index, raw in enumerate(recipe_steps(instructions)):
        step = unicodedata.normalize("NFC", raw)
        folded = _mention_fold(step)
        tokens = _tokenize(folded)
        units = _collapse(
            [next(iter(_plain_words(t.text)), None) or t.text for t in tokens],
            lambda i, tokens=tokens: not tokens[i].break_before,
        )

        def match_at(
            start: int, units: list[_Unit] = units, tokens: list[_Token] = tokens
        ) -> _Entry | None:
            for c in vocab.by_first_word.get(units[start].word, ()):
                if all(
                    start + k < len(units)
                    and units[start + k].word == w
                    and (k == 0 or not tokens[units[start + k].first].break_before)
                    for k, w in enumerate(c.words)
                ):
                    return c
            return None

        food_tokens: set[int] = set()
        a = 0
        while a < len(units):
            found = match_at(a)
            if not found:
                a += 1
                continue
            for u in range(a, a + len(found.words)):
                food_tokens.update(range(units[u].first, units[u].last + 1))
            a += len(found.words)
        at = 0
        while at < len(units):
            entry = match_at(at)
            if not entry:
                at += 1
                continue
            here = at
            at += len(entry.words)
            if (
                entry.id in seen
                or _is_never_flagged(entry)
                or entry.id in dismissed_ids
                or _is_not_used_as_food(entry, units, tokens, here, food_tokens)
                or _is_not_asked(entry, units, tokens, here, food_tokens)
                or _is_covered(pantry, vocab, entry)
            ):
                continue
            seen.add(entry.id)
            first = units[here].first
            last = units[here + len(entry.words) - 1].last
            mention_at = tokens[first].start
            mention_end = tokens[last].end
            sentence, sentence_start = _sentence_at(step, mention_at)
            amount, note = _amount_and_note(tokens, folded, first, last + 1)
            excerpt, excerpt_at = _clip_excerpt(sentence, mention_at - sentence_start)
            start16 = _u16(step[:mention_at])
            span16 = _u16(step[mention_at:mention_end])
            at16 = _u16(excerpt[:excerpt_at])
            warnings.append(
                MentionWarning(
                    food=entry.canonical,
                    key=entry.canonical,
                    food_id=entry.food_id,
                    excerpt=excerpt,
                    step_index=step_index,
                    start=start16,
                    end=start16 + span16,
                    excerpt_start=at16,
                    excerpt_end=at16 + span16,
                    amount=amount,
                    note=note,
                    message=(
                        f"The steps mention {entry.canonical}, which isn't an ingredient."
                    ),
                )
            )
    return warnings


async def _mention_vocabulary(
    store: FoodsStore, household_id: str
) -> list[tuple[str, str | None]]:
    """``mentionVocabulary``: the household's live plain foods and their aliases."""
    all_foods = await foods.list_foods(store, household_id)
    aliases = await store.list_all_aliases(household_id)
    out: list[tuple[str, str | None]] = []
    for food in all_foods:
        if food.kind != "food" or food.archived_at or food.generic_food_id:
            continue
        out.append((food.name, food.id))
        out.extend((alias, food.id) for alias in aliases.get(food.id, ()))
    return out


async def recipe_mention_warnings(
    db: Db,
    household_id: str,
    recipe: Recipe,
    ingredients: Sequence[Ingredient],
    import_row: RecipeImport | None,
) -> list[MentionWarning]:
    """``recipeMentionWarnings``: only a recipe with an import row gets any."""
    if not import_row:
        return []

    async def body(store: FoodsStore) -> list[MentionWarning]:
        linked = await foods.foods_by_ids(
            store, household_id, [i.food_id for i in ingredients if i.food_id]
        )
        plain_ids = list(
            dict.fromkeys(
                f.generic_food_id
                for f in linked.values()
                if f.generic_food_id and f.generic_food_id not in linked
            )
        )
        plain = await foods.foods_by_ids(store, household_id, plain_ids)
        lines: list[MentionIngredient] = []
        for i in ingredients:
            food = linked.get(i.food_id) if i.food_id else None
            generic = (
                linked.get(food.generic_food_id) or plain.get(food.generic_food_id)
                if food and food.generic_food_id
                else None
            )
            lines.append(
                MentionIngredient(
                    name=i.display_name,
                    food_name=food.name if food else None,
                    food_id=i.food_id,
                    generic_food_id=food.generic_food_id if food else None,
                    generic_food_name=generic.name if generic else None,
                )
            )
        return find_missing_mentions(
            recipe.instructions,
            lines,
            await _mention_vocabulary(store, household_id),
            import_row.dismissed_mentions,
        )

    return await with_foods(db, body)


_DISMISSAL_KEY_MAX = 120


async def dismiss_recipe_mention(
    db: Db, household_id: str, recipe_id: str, key: str, *, stored: bool = False
) -> None:
    """``dismissRecipeMention``: stop warning about one food, in any spelling."""
    normalized = key if stored else mention_key(js_trim(key))[:_DISMISSAL_KEY_MAX]
    if not normalized:
        raise RecipeInputError("Choose a food to dismiss.")
    await db.add_dismissed_mention(household_id, recipe_id, normalized)


# ======== reading a recipe (``get_recipe``)


def draft_wire(
    verification: str | None, problems: Sequence[object], expires_at: str | None
) -> dict[str, Any]:
    """``draftWire``: whether it is a draft and whether Save would pass."""
    draft = verification == "unverified"
    return {
        "draft": draft,
        "ready_to_save": draft and not problems,
        "draft_expires_at": expires_at if draft else None,
    }


def problems_wire(
    problems: Iterable[Problem], *, with_reason: bool = False
) -> list[dict[str, Any]]:
    """The problems as the tools answer them. ``with_reason`` (REST only) adds each
    problem's ``reason`` and, for a line not found, what it was read as; a tool's
    answer never carries either, its message says it."""
    return [
        {
            "code": p.code,
            "message": p.message,
            "ingredient_id": p.ingredient_id,
            "line": p.line,
            **({"reason": p.reason, **line_read_wire(p.read)} if with_reason else {}),
        }
        for p in problems
    ]


def problem_ingredient_tags(problems: Iterable[Problem]) -> str:
    """One ``[ingredient_id: …]`` tag per distinct ingredient a problem names."""
    ids = dict.fromkeys(p.ingredient_id for p in problems if p.ingredient_id)
    return "".join(id_tag(i, "ingredient_id") for i in ids)


def import_wire(row: RecipeImport | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "source_kind": row.source_kind,
        "source_url": row.source_url,
        "source_text": row.source_text,
        "source_text_origin": row.source_text_origin,
        "transcript": row.transcript,
        "credit": row.credit,
        "unresolved_lines": list(row.unresolved_lines),
        "imported_at": row.imported_at,
    }


def mention_warnings_wire(warnings: Iterable[MentionWarning]) -> list[dict[str, Any]]:
    return js_json(
        [
            {
                "food": w.food,
                "key": w.key,
                "food_id": w.food_id,
                "excerpt": w.excerpt,
                "amount": w.amount,
                "note": w.note,
                "message": w.message,
            }
            for w in warnings
        ]
    )


def mention_warnings_text(warnings: Sequence[MentionWarning]) -> str:
    if not warnings:
        return ""
    lines = "\n".join(
        f'- {w.message} ("{w.excerpt}")'
        f"{id_tag(w.food_id, 'food_id') if w.food_id else ''}"
        for w in warnings
    )
    return (
        "\nThe steps mention foods that are not ingredients. This never blocks "
        "anything: ask the user whether to add each one, and call "
        f"add_recipe_ingredient only if they say yes.\n{lines}"
    )


def cook_preview_text(cook: Mapping[str, Any] | None) -> str:
    if not cook or not cook["lines"]:
        return ""
    lines = "\n".join(
        f"- {ln['display_name']} {js(ln['before'])} → {js(ln['after'])} {ln['unit']}"
        f"{id_tag(ln['from_item_id'])}"
        for ln in cook["lines"]
    )
    return f"\nCooking one portion takes from the fridge:\n{lines}"


async def mention_warnings_for(
    db: Db,
    household_id: str,
    recipe: Recipe,
    ingredients: Sequence[Ingredient],
    import_row: RecipeImport | None,
) -> list[MentionWarning]:
    """``mentionWarningsFor``: advice beside a result, so a failed lookup is logged
    and never the call's error."""
    try:
        return await recipe_mention_warnings(
            db, household_id, recipe, ingredients, import_row
        )
    except Exception as err:
        logging.getLogger(__name__).error(
            "[recipes] mention warnings for %s failed: %s", recipe.id, err
        )
        return []


async def mention_warnings_by_id(
    db: Db, household_id: str, recipe_id: str | None
) -> list[MentionWarning]:
    """``mentionWarningsFor`` with nothing loaded: it reads the recipe itself."""
    if not recipe_id:
        return []
    try:
        import_row = await db.get_import(household_id, recipe_id)
        if not import_row:
            return []
        recipe = await db.get_recipe(household_id, recipe_id)
        if not recipe:
            return []
        ingredients = await db.list_ingredients(household_id, recipe_id)
        return await recipe_mention_warnings(
            db, household_id, recipe, ingredients, import_row
        )
    except Exception as err:
        logging.getLogger(__name__).error(
            "[recipes] mention warnings for %s failed: %s", recipe_id, err
        )
        return []


async def recipe_allergen_notices_for_view(
    db: Db,
    household_id: str,
    recipe_id: str,
    ingredients: Sequence[Ingredient],
    catalog: Mapping[str, EffectiveFood],
    viewing_member_id: str,
) -> list[Notice]:
    """``recipeAllergenNoticesForView``: the viewing member's allergens only; a fully
    catalogued recipe is matched by its foods' allergen codes, else by name."""
    async with db.tx() as tx:
        members = await kitchen.allergen_members(tx, household_id)
    person = next((m for m in members if m.user_id == viewing_member_id), None)
    all_catalogued = all(r.food_id and r.food_id in catalog for r in ingredients)
    match = kitchen.match_allergens(
        " ".join(r.display_name for r in ingredients),
        [person] if person else [],
        [a for eff in catalog.values() for a in eff.food.allergens]
        if all_catalogued
        else None,
    )
    if match is None or match == "unknown":
        return []
    hit, labels = match
    return [
        Notice(
            code="recipe.allergen",
            subject_kind="recipe",
            subject_id=recipe_id,
            params={"allergens": labels},
            related=tuple(
                kitchen.Related("member", m.user_id or m.display_name, m.display_name)
                for m in hit
            ),
        )
    ]


def guess_meal_type(tz: str) -> str:
    """``guessMealType``: breakfast before 11, lunch before 15, snack before 17."""
    hour = int(profile.format_local_date_time(clock.now(), tz)[11:13])
    if hour < 11:
        return "breakfast"
    if hour < 15:
        return "lunch"
    if hour < 17:
        return "snack"
    return "dinner"


async def draft_text(actor: Actor, wire: Mapping[str, Any], household_id: str) -> str:
    """``draftText``: what a draft needs before it can be saved."""
    if not wire["draft"]:
        return ""
    expires = ""
    if wire["draft_expires_at"]:
        config = await household.config_wire(actor, household_id)
        day = profile.date_in_tz(
            cast(int, parse_ms(wire["draft_expires_at"])),
            str(config["effective_timezone"]),
        )
        expires = f" It is deleted on {day} unless it is saved."
    if wire["ready_to_save"]:
        return (
            f"\nDraft: it passes the check and is ready to save.{expires} Ask the "
            "person whether to save it; call save_recipe only when they say so."
        )
    return (
        "\nDraft: fix what is listed first, then ask the person whether to save it; "
        f"call save_recipe only when they say so.{expires}"
    )


def macros_wire(macros: Mapping[str, Any]) -> dict[str, Any]:
    return js_json(
        {
            key: macros[key]
            for key in (
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "incomplete",
            )
        }
    )


async def recipe_cook_preview(
    db: Db, household_id: str, recipe_id: str, member_id: str
) -> CookPreview | None:
    """``recipeCookPreview``: one serving of the member's version, or ``None`` when
    the recipe cannot be cooked (reading never depends on cooking)."""
    try:
        return await preview_cook_recipe(
            db, household_id, recipe_id, 1, [MemberPortion(member_id, 1)]
        )
    except Exception as err:
        if is_cook_preview_unavailable(err):
            return None
        raise


def ingredient_lines_text(rows: Sequence[Mapping[str, Any]]) -> str:
    """``ingredientLinesForRecipeText``."""
    out: list[str] = []
    for r in rows:
        kind = "override_id" if r.get("change") == "add" else "ingredient_id"
        product = r["product"]
        ids = (
            f"{id_tag(r['id'], kind)}"
            f"{id_tag(r['food_id'], 'food_id') if r['food_id'] else ''}"
            f"{f' → {product["name"]}{id_tag(product["food_id"], "food_id")}' if product else ''}"
        )
        if r["person_amount"] is None or not r["unit"]:
            note = js_trim(r["note"]) if r["note"] else ""
            out.append(f"{r['display_name']} {note or 'to taste'}{ids}")
            continue
        note = f" ({r['note']})" if r["note"] else ""
        out.append(
            f"{r['display_name']} {js(r['person_amount'])} {r['unit']}{note}{ids}"
        )
    return "\n".join(out)


def import_text(payload: Mapping[str, Any]) -> str:
    """``getRecipeImportText``."""
    parts = [f"\nVerification: {payload['verification']}"]
    if payload["problems"]:
        parts.append(
            "Problems:\n" + "\n".join(f"- {p['message']}" for p in payload["problems"])
        )
    row = payload["import"]
    if row:
        url = f" {row['source_url']}" if row["source_url"] else ""
        credit = f" by {row['credit']}" if row["credit"] else ""
        parts.append(f"Import: {row['source_kind']}{url}{credit}")
        if row["unresolved_lines"]:
            parts.append(
                "Unresolved lines:\n"
                + "\n".join(f"- {line}" for line in row["unresolved_lines"])
            )
        if row["source_text"]:
            parts.append(f"Source text:\n{row['source_text']}")
        if row["transcript"]:
            parts.append(f"Transcript:\n{row['transcript']}")
    return "\n".join(parts)


async def get_recipe_read(
    actor: Actor, household_id: str, recipe_id: str, member_id: str
) -> tuple[str, dict[str, Any]]:
    """The whole ``get_recipe`` read: its text and its payload."""
    db = Db(actor)
    view = await get_recipe_view(db, household_id, recipe_id, member_id)
    lines = view.ingredients

    async def load(store: FoodsStore) -> dict[str, EffectiveFood]:
        return await foods.effective_foods_by_ids(
            store, household_id, [r.food_id for r in lines]
        )

    catalog = await with_foods(db, load)
    gap_notices = recipe_notices(recipe_id, lines, catalog)
    allergen = await recipe_allergen_notices_for_view(
        db, household_id, recipe_id, lines, catalog, member_id
    )
    notices = [notice_to_wire(n) for n in sort_notices([*allergen, *gap_notices])]
    recipe = view.recipe
    macros = macros_wire(macros_for_person(lines, recipe.yield_portions, 1, catalog))
    import_row = await db.get_import(household_id, recipe_id)
    base = await db.list_ingredients(household_id, recipe_id) if view.variant else lines
    problems = await problems_to_show(db, household_id, recipe, base, import_row)
    warnings = await mention_warnings_for(db, household_id, recipe, base, import_row)
    reasons = list(dict.fromkeys(notice_sentence(n) for n in gap_notices))
    reason_tail = f" ({'; '.join(reasons)})" if reasons else ""
    if macros["incomplete"] and macros["calories"] is None:
        per = "macros incomplete"
    else:
        kcal = "—" if macros["calories"] is None else js(macros["calories"])
        per = f"{kcal} kcal{', incomplete' if macros['incomplete'] else ''}"
    text = (
        f"{recipe.name} yield {js(recipe.yield_portions)}, portion "
        f"{js(view.portion_count)}{id_tag(recipe.id)}\nPer portion: {per}{reason_tail}"
    )
    if view.variant:
        count = view.variant.override_count
        removed = (
            "; it leaves out "
            + ", ".join(
                f"{r.display_name}{id_tag(r.id, 'ingredient_id')}"
                for r in view.variant.removed
            )
            if view.variant.removed
            else ""
        )
        text += (
            f"\nThis is that member's own version of the recipe ({count} "
            f"change{'' if count == 1 else 's'} from the base){removed}."
        )
    blocks = [
        f"Allergen: {notice_sentence(n)}" for n in allergen if n.severity == "block"
    ]
    if blocks:
        text += "\n" + "\n".join(blocks)
    steps = recipe_steps(recipe.instructions)
    cook = await recipe_cook_preview(db, household_id, recipe_id, member_id)
    cook_wire = cook_preview_wire(cook) if cook else None
    shortfalls: list[dict[str, Any]] = cook_wire["shortfalls"] if cook_wire else []
    short_food_ids = {r["food_id"] for r in shortfalls if r["food_id"]}
    short_unlinked = {r["display_name"] for r in shortfalls if not r["food_id"]}
    tz = profile.timezone_of(await profile.get_profile(actor, member_id))
    tz = tz if tz and profile.validate_tz(tz) else "UTC"
    draft = draft_wire(recipe.verification, problems, recipe.draft_expires_at)
    payload: dict[str, Any] = {
        **recipe_fields(recipe),
        "suggested_meal_type": guess_meal_type(tz),
        "verification": recipe.verification,
        **draft,
        "problems": problems_wire(problems),
        "import": import_wire(import_row),
        "mention_warnings": mention_warnings_wire(warnings),
        "steps": steps,
        "portion_count": view.portion_count,
        "variant": {
            "override_count": view.variant.override_count,
            "removed": [
                {"id": r.id, "display_name": r.display_name}
                for r in view.variant.removed
            ],
        }
        if view.variant
        else None,
        "macros_per_portion": macros,
        "notices": notices,
        "cook_preview": cook_wire,
        "ingredients": [
            {
                "id": vl.line.id,
                "display_name": vl.line.display_name,
                "amount": vl.line.quantity.amount if vl.line.quantity else None,
                "unit": vl.line.quantity.unit if vl.line.quantity else None,
                "note": vl.line.note,
                "food_id": vl.line.food_id,
                "per_portion_amount": vl.per_portion_amount,
                "person_amount": vl.person_amount,
                "change": vl.change,
                "product": {
                    "food_id": eff.product.id,
                    "name": eff.product.name,
                }
                if (eff := catalog.get(vl.line.food_id or "")) and eff.product
                else None,
                "missing": vl.line.food_id in short_food_ids
                if vl.line.food_id
                else vl.line.display_name in short_unlinked,
            }
            for vl in view.lines
        ],
    }
    payload = js_json(payload)
    text += "\n" + ingredient_lines_text(payload["ingredients"])
    if steps:
        text += "\nMethod:\n" + "\n".join(f"{i + 1}. {s}" for i, s in enumerate(steps))
    text += import_text(payload)
    text += await draft_text(actor, draft, household_id)
    text += cook_preview_text(cook_wire)
    text += mention_warnings_text(warnings)
    return text, payload


# ======== the seams other domains call through


def _recipe_caffeine(
    ingredients: Sequence[Ingredient],
    yield_portions: float,
    portions: float,
    catalog: Mapping[str, EffectiveFood],
) -> float | None:
    """``recipeCaffeine``: caffeine is not one of the macros, so it is summed here."""
    total: float | None = None
    for ingredient in ingredients:
        eff = catalog.get(ingredient.food_id) if ingredient.food_id else None
        if eff is None or eff.food.caffeine_mg is None or ingredient.quantity is None:
            continue
        eaten = ingredient.quantity.amount * (portions / yield_portions)
        scale = nutrition_scale_amount(
            eaten, ingredient.quantity.unit, food_factors(eff.food)
        )
        if scale is None:
            continue
        scaled = round_amount(eff.food.caffeine_mg * (scale / 100))
        total = round_amount((total or 0) + scaled)
    return total


async def recipe_portion_source(
    tx: Tx, household_id: str, recipe_id: str, portions: float, for_user_id: str | None
) -> nutrition.RecipeMealSource | None:
    """What ``portions`` of a recipe come to for the person whose meal it is (their
    version, else the base): ``resolveAndBuildMeal``'s recipe half."""
    db = Db(None, tx)
    # FOR SHARE first: a recipe edit and this snapshot run one after the other,
    # so the meal this snapshot feeds is in the edit's re-snapshot.
    await repo.share_recipe(tx, household_id, recipe_id)
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None:
        return None
    if is_draft(recipe):
        raise nutrition.MealItemsError(RECIPE_DRAFT_REFUSAL)
    base = await db.list_ingredients(household_id, recipe_id)
    ingredients = base
    if for_user_id:
        overrides = await db.list_overrides(household_id, recipe_id)
        version = variant_for(recipe_id, base, overrides, for_user_id)
        ingredients = [vl.line for vl in version.lines]
    catalog = await foods.effective_foods_by_ids(
        FoodsStore(tx), household_id, [i.food_id for i in ingredients]
    )
    macros = macros_for_person(ingredients, recipe.yield_portions, portions, catalog)
    nutrients = {k: macros[k] for k in MACRO_NUTRIENTS}
    nutrients["caffeine_mg"] = _recipe_caffeine(
        ingredients, recipe.yield_portions, portions, catalog
    )
    return nutrition.RecipeMealSource(
        recipe.id, recipe.name, nutrients, bool(macros["incomplete"])
    )


async def recipe_check_state(
    tx: Tx, household_id: str, recipe_id: str
) -> guard_mod.RecipeState | None:
    """``recipeState`` for the undo: the recipe now, with its check problems."""
    db = Db(None, tx)
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None:
        return None
    ingredients = await db.list_ingredients(household_id, recipe_id)
    import_row = await db.get_import(household_id, recipe_id)
    return guard_mod.RecipeState(
        recipe.name,
        recipe.verification,
        tuple(
            guard_mod.RecipeProblem(
                p.code, p.ingredient_id, cast(Any, p.line), p.message
            )
            for p in verify_recipe(recipe, ingredients, import_row)
        ),
    )


def install_seams() -> None:
    """Hand the recipe pieces other domains call to them (TS imports them)."""
    nutrition.install_recipe_portion(recipe_portion_source)
    guard_mod.install_recipe_check(recipe_check_state)
    kitchen.install_use_soon(use_soon_for_kitchen)
    recipe_follow.register(resnapshot_for_foods)
    recipe_follow.register_recipes(resnapshot_after_write)
    recipe_follow.register_items(nutrition.resnapshot_food_items_after_write)


# ======== what the fridge covers (``domain/linking.ts``) and the recipe list


@dataclass(frozen=True, slots=True)
class Cover:
    """``AlreadyHaveTag``: ``full``, or ``partial`` with what is had and still needed."""

    cover: Literal["full", "partial"]
    unit: str | None = None
    have: float | None = None
    need: float | None = None


def _same_family(a: str | None, b: str | None, catalog: Catalog) -> bool:
    if not a or not b:
        return False
    return family_id_of(a, catalog) == family_id_of(b, catalog)


def already_have_tag(
    quantity: Quantity | None,
    food_id: str | None,
    stock: Sequence[kitchen.Item],
    catalog: Mapping[str, EffectiveFood],
) -> Cover | None:
    """``alreadyHaveTag``: does the fridge hold this need, through the food family?"""
    matches = [row for row in stock if _same_family(food_id, row.food_id, catalog)]
    if not matches:
        return None
    if quantity is None:
        return Cover("full") if any(row.amount > 0 for row in matches) else None
    need_food = catalog.get(food_id) if food_id else None
    have = 0.0
    converted = 0
    for row in matches:
        got = kitchen.amount_in_unit(
            row.amount,
            row.unit,
            quantity.unit,
            catalog.get(row.food_id) if row.food_id else None,
            need_food,
        )
        if got is None:
            continue
        have += got
        converted += 1
    if converted == 0:
        return None
    have = round_amount(have)
    wanted = round_amount(quantity.amount)
    if have >= wanted:
        return Cover("full")
    if have <= 0:
        return None
    return Cover("partial", quantity.unit, have, round_amount(wanted - have))


def recipe_can_make_now(
    recipe: Recipe,
    ingredients: Sequence[Ingredient],
    stock: Sequence[kitchen.Item],
    catalog: Mapping[str, EffectiveFood],
) -> bool:
    if is_draft(recipe) or not ingredients:
        return False
    return all(
        (tag := already_have_tag(i.quantity, i.food_id, stock, catalog)) is not None
        and tag.cover == "full"
        for i in ingredients
    )


def recipe_total_minutes(recipe: Recipe) -> float | None:
    if recipe.prep_minutes is None or recipe.cook_minutes is None:
        return None
    return recipe.prep_minutes + recipe.cook_minutes


def recipe_high_protein(macros: Mapping[str, Any]) -> bool:
    """Per-portion protein is at least 25% of kcal."""
    calories, protein = macros.get("calories"), macros.get("protein_g")
    if calories is None or protein is None or calories <= 0:
        return False
    return (protein * 4) / calories >= 0.25


def recipe_missing_count(
    ingredients: Sequence[Ingredient],
    stock: Sequence[kitchen.Item],
    catalog: Mapping[str, EffectiveFood],
) -> int:
    missing = 0
    for i in ingredients:
        tag = already_have_tag(i.quantity, i.food_id, stock, catalog)
        if tag is None or tag.cover != "full":
            missing += 1
    return missing


@dataclass(frozen=True, slots=True)
class FilterFlags:
    cookable: bool
    high_protein: bool
    quick: bool
    missing_count: int
    has_ingredients: bool


def recipe_filter_flags(
    recipe: Recipe,
    ingredients: Sequence[Ingredient],
    macros: Mapping[str, Any],
    stock: Sequence[kitchen.Item],
    catalog: Mapping[str, EffectiveFood],
) -> FilterFlags:
    total = recipe_total_minutes(recipe)
    has = bool(ingredients)
    return FilterFlags(
        cookable=recipe_can_make_now(recipe, ingredients, stock, catalog)
        if has
        else False,
        high_protein=recipe_high_protein(macros),
        quick=total is not None and total <= 30,
        missing_count=recipe_missing_count(ingredients, stock, catalog),
        has_ingredients=has,
    )


RECIPE_FILTER_IDS = ("cookable", "protein", "quick", "favourites")


def _passes(
    filter_id: str, recipe_id: str, flags: Mapping[str, FilterFlags], favs: set[str]
) -> bool:
    f = flags.get(recipe_id)
    if filter_id == "cookable":
        return f is not None and f.cookable
    if filter_id == "protein":
        return f is not None and f.high_protein
    if filter_id == "quick":
        return f is not None and f.quick
    return recipe_id in favs


def apply_filters[T: Recipe](
    recipes: Sequence[T],
    ids: Sequence[str],
    flags: Mapping[str, FilterFlags],
    favourites: set[str],
) -> list[T]:
    """``applyFilters``: every filter in ``ids`` must hold; unknown ids are ignored."""
    active = [f for f in RECIPE_FILTER_IDS if f in ids]
    return [
        r for r in recipes if all(_passes(f, r.id, flags, favourites) for f in active)
    ]


def parse_filter_param(param: str | None) -> list[str]:
    """``parseFilterParam``: known ids only, in the order given, each once."""
    ids: list[str] = []
    for part in (param or "").split(","):
        found = js_trim(part)
        if found in RECIPE_FILTER_IDS and found not in ids:
            ids.append(found)
    return ids


def matches_recipe_query(recipe: Recipe, query: str) -> bool:
    needle = js_trim(query).lower()
    return needle == "" or needle in recipe.name.lower()


def recipe_dislike_note(
    names: Sequence[str], dislikes: Sequence[str], person: str
) -> str | None:
    hits = [d for d in dislikes if any(d.lower() in n.lower() for n in names)]
    if not hits:
        return None
    return f"{person} dislikes {', '.join(hits)}."


@dataclass(frozen=True, slots=True)
class SafeFor:
    allergens: Sequence[tuple[str, str | None]]  # (code, other label)
    dislikes: Sequence[str]


def recipe_is_safe_for(
    ingredients: Sequence[Ingredient],
    catalog: Mapping[str, EffectiveFood],
    person: SafeFor,
) -> bool:
    if recipe_dislike_note(
        [i.display_name for i in ingredients], person.dislikes, "member"
    ):
        return False
    for ingredient in ingredients:
        eff = catalog.get(ingredient.food_id) if ingredient.food_id else None
        codes = [js_trim(c).lower() for c in (eff.food.allergens if eff else [])]
        for allergen, other_label in person.allergens:
            if allergen == "other":
                label = js_trim(other_label).lower() if other_label else ""
                if "other" in codes or (
                    label and label in ingredient.display_name.lower()
                ):
                    return False
                continue
            if allergen in codes:
                return False
    return True


@dataclass(frozen=True, slots=True)
class RecipeListFilter:
    tag: str | None = None
    can_make_now: bool = False
    safe_for: SafeFor | None = None
    verification: str | None = None
    filters: Sequence[str] = ()
    query: str | None = None
    favourite_ids: frozenset[str] = frozenset()


def recipe_matches_filter(
    recipe: Recipe,
    ingredients: Sequence[Ingredient],
    catalog: Mapping[str, EffectiveFood],
    stock: Sequence[kitchen.Item],
    f: RecipeListFilter,
) -> bool:
    if f.tag:
        tag = js_trim(f.tag).lower()
        if tag and tag not in recipe.tags:
            return False
    if f.verification and recipe.verification != f.verification:
        return False
    if f.can_make_now and not recipe_can_make_now(recipe, ingredients, stock, catalog):
        return False
    return not (f.safe_for and not recipe_is_safe_for(ingredients, catalog, f.safe_for))


async def list_recipes_filtered(
    db: Db,
    household_id: str,
    catalog: Mapping[str, EffectiveFood],
    stock: Sequence[kitchen.Item],
    f: RecipeListFilter,
) -> list[Recipe]:
    """``listRecipesFiltered``: drafts are their own listing; every other filter
    only sees saved recipes."""
    recipes = await db.list_recipes(
        household_id, "unverified" if f.verification == "unverified" else "verified"
    )
    matched: list[Recipe] = []
    flags: dict[str, FilterFlags] = {}
    for recipe in recipes:
        ingredients = await db.list_ingredients(household_id, recipe.id)
        if not matches_recipe_query(recipe, f.query or "") or not recipe_matches_filter(
            recipe, ingredients, catalog, stock, f
        ):
            continue
        matched.append(recipe)
        if not f.filters:
            continue
        flags[recipe.id] = recipe_filter_flags(
            recipe,
            ingredients,
            macros_for_person(ingredients, recipe.yield_portions, 1, catalog),
            stock,
            catalog,
        )
    return apply_filters(matched, f.filters, flags, set(f.favourite_ids))


async def safe_for_member(db: Db, household_id: str, member_id: str) -> SafeFor:
    async with db.tx() as tx:
        allergens = await rules_repo.list_allergens(tx, household_id, member_id)
        dislikes = await rules_repo.list_dislikes(tx, household_id, member_id)
    return SafeFor(
        [
            (
                str(r["allergen"]),
                str(r["other_label"]) if r.get("other_label") is not None else None,
            )
            for r in allergens
        ],
        [str(r["display_name"]) for r in dislikes],
    )


async def list_recipes_read(
    actor: Actor,
    household_id: str,
    f: RecipeListFilter | None,
) -> tuple[str, dict[str, Any]]:
    """``list_recipes``: every saved recipe, or the filtered list; its text and
    payload."""
    db = Db(actor)
    if f is None:
        recipes = await db.list_recipes(household_id)
    else:
        async with db.tx() as tx:
            stock = await kitchen.list_items(tx, household_id)
            store = FoodsStore(tx)
            every = await foods.list_foods(store, household_id)
            catalog = await foods.effective_foods_by_ids(
                store, household_id, [food.id for food in every]
            )
        recipes = await list_recipes_filtered(db, household_id, catalog, stock, f)
    rows = [recipe_fields(r) for r in recipes]
    tz: str | None = None
    if any(r["draft_expires_at"] for r in rows):
        config = await household.config_wire(actor, household_id)
        tz = str(config["effective_timezone"])
    lines: list[str] = []
    for r in rows:
        draft = ""
        if r["verification"] == "unverified":
            when = (
                f", deleted {profile.date_in_tz(cast(int, parse_ms(r['draft_expires_at'])), tz)} "
                "unless saved"
                if r["draft_expires_at"] and tz
                else ""
            )
            draft = f" (draft{when})"
        lines.append(
            f"{r['name']} yield {js(r['yield_portions'])}{draft}{id_tag(r['id'])}"
        )
    return ("\n".join(lines) if lines else "No recipes."), {"recipes": rows}


# ======== import from text, verify, save


def ingredient_gap_kinds(
    ingredient: Ingredient, entry: EffectiveFood | Food | None
) -> list[str]:
    """``ingredientGaps``: the kinds of fix an imported line needs."""
    kinds = {
        "no_food": "nutrition",
        "no_nutrition": "nutrition",
        "partial_nutrition": "nutrition",
        "missing_grams_per_each": "grams_per_each",
        "missing_grams_per_ml": "grams_per_ml",
        "no_amount": "amount",
    }
    missing: list[str] = []
    for g in ingredient_gaps(ingredient, entry):
        kind = kinds.get(g.reason)
        if kind and kind not in missing:
            missing.append(kind)
    return missing


@dataclass(frozen=True, slots=True)
class ImportLine:
    name: str
    amount: float | None = None
    unit: str | None = None
    note: str | None = None
    food_id: str | None = None
    barcode: str | None = None
    new_food: bool | None = None


def _by_name(line: ImportLine) -> bool:
    """Whether a line names no food of its own (no ``food_id``, no barcode): the match
    by its name decides it."""
    return not line.food_id and not line.barcode


def _one_line(text: str | None) -> str:
    """Every run of white space (a line break included) one space, the ends trimmed:
    a form sends a line break as CRLF, so a line that held one could not be matched
    to the text it was shown by."""
    text = text or ""
    text = JS_SPACE_RUN.sub(" ", text)
    text = js_trim(text)
    return text


def import_line_read(line: ImportLine) -> LineRead:
    """What an agent's line says, as the words it is shown by are made of."""
    return LineRead(
        name=_one_line(line.name),
        amount=None if line.amount is None else float(line.amount),
        unit=_one_line(line.unit) or None,
        note=_one_line(line.note) or None,
    )


def import_line_text(line: ImportLine) -> str:
    """An agent's line as the one text a person reads it by ("2 each Avocado, ripe"):
    the form the lines a page could not read have, which settling a line
    (``resolve_unresolved_lines``) and the recipe's page show as they are. It is one
    line of single spaces, and never longer than ``verify_recipe`` takes a line in
    ``resolved_lines``: the end is cut (the amount and unit stay) and what the cut
    leaves is trimmed."""
    read = import_line_read(line)
    parts = [
        *([] if read.amount is None else [js(read.amount)]),
        *([] if read.unit is None else [read.unit]),
        read.name,
    ]
    text = " ".join(parts)
    if read.note:
        text = f"{text}, {read.note}"
    return cut_to_a_line_the_check_takes(text)


def cut_to_a_line_the_check_takes(text: str) -> str:
    """A line an import keeps unresolved, never longer than ``verify_recipe`` takes a
    line in ``resolved_lines`` (``RESOLVED_LINE_MAX``): the end is cut and what the cut
    leaves is trimmed. The one cut, for the line of an agent and the line of a page or
    a caption, read or not, alike. A line that is cut is told apart from the others by
    what comes before the cut, so cut after the lines are put in the order they were
    given (``in_given_order``)."""
    return js_trim_end(text[:RESOLVED_LINE_MAX])


@dataclass(frozen=True, slots=True)
class TextImport:
    recipe: Recipe
    ingredients: list[Ingredient]
    gaps: dict[str, list[str]]
    verification: Verification
    problems: list[Problem]


_LINE_BREAK = re.compile(r"\r?\n")


async def import_recipe_from_text(
    actor: Actor,
    *,
    household_id: str,
    creator_id: str,
    text: str,
    instructions: str | None = None,
    instructions_given: bool = False,
    source_url: str | None = None,
    name: str | None = None,
    yield_portions: float | None = None,
    lines: Sequence[ImportLine] = (),
    tags: Sequence[str] | None = None,
    notes: str | None = None,
    prep_minutes: float | None = None,
    cook_minutes: float | None = None,
    on_similar: str = "create",
) -> TextImport:
    """``importRecipeFromText``: a draft from fields the agent read off the text.
    Similar foods are asked about once, before anything is written; the rest runs
    in one transaction."""
    raw = parse_optional_text(text, "Recipe text", 20_000)
    if not raw:
        raise RecipeInputError("Enter recipe text.")
    extracted = js_trim(name) if name else ""
    from_text = next((t for t in (js_trim(x) for x in _LINE_BREAK.split(raw)) if t), "")
    title = extracted or from_text
    if not title:
        raise RecipeInputError("Enter a recipe name.")
    validated: list[tuple[Quantity | None, str | None]] = []
    for line in lines:
        if not js_trim(line.name or ""):
            raise RecipeInputError("Each ingredient needs a name.")
        quantity = (
            None
            if line.amount is None
            else Quantity(parse_amount(line.amount), parse_unit(line.unit))
        )
        validated.append(
            (quantity, parse_optional_text(line.note, "Ingredient note", 500))
        )
    if on_similar == "ask":
        names = [
            js_trim(line.name)
            for line in lines
            if not js_trim(line.food_id or "")
            and not js_trim(line.barcode or "")
            and line.new_food is not True
            and js_trim(line.name)
        ]
        if names:
            async with run(actor) as tx:
                entries = await foods.similar_foods_for_names(
                    FoodsStore(tx), household_id, "food", names
                )
            if entries:
                raise foods.SimilarFoodsError(entries)
    hits: dict[str, Mapping[str, Any]] = {}
    for line in lines:
        if not line.barcode:
            continue
        normalized = food_source.normalize_barcode(line.barcode)
        if normalized and normalized not in hits:
            try:
                hit = await food_source.lookup_barcode(normalized)
            except food_source.OffLookupError as err:
                raise RecipeInputError(str(err)) from err
            if hit is None:
                raise RecipeInputError("Unknown barcode.")
            hits[normalized] = hit
    filled: list[str] = []
    # Read once, before the transaction, so the import's second look at its lines
    # (``hold_resolved_foods``) cannot answer otherwise than the first.
    strict = await foods.strict_macros_on(household_id)
    async with run(actor) as tx:
        db = Db(actor, tx)
        store = FoodsStore(tx)
        made = foods.ImportMade()

        async def resolve_lines() -> list[
            tuple[int, Food | None, Quantity | None, str | None]
        ]:
            named = [
                None if _by_name(line) else await resolve_named_line(line)
                for line in lines
            ]
            wanted = [index for index, line in enumerate(lines) if _by_name(line)]
            try:
                by_name = await foods.resolve_import_foods(
                    store,
                    household_id,
                    [
                        foods.ImportWant(
                            lines[index].name,
                            strict and validated[index][0] is not None,
                        )
                        for index in wanted
                    ],
                    made,
                    strict=strict,
                )
            except foods.FoodsInputError as err:
                raise _wrap_foods(err) from err
            found = dict(zip(wanted, by_name, strict=True))
            out: list[tuple[int, Food | None, Quantity | None, str | None]] = []
            for index, line in enumerate(lines):
                quantity, note = validated[index]
                food = found[index] if index in found else named[index]
                stored = (
                    None
                    if quantity is None or food is None
                    else Quantity(
                        quantity.amount, stored_food_unit(line.unit, food.default_unit)
                    )
                )
                out.append((index, food, stored, note))
            return out

        async def resolve_named_line(line: ImportLine) -> Food:
            try:
                if line.food_id:
                    food = await foods.find_food_by_id(
                        store, household_id, line.food_id
                    )
                    if food.kind != "food":
                        raise RecipeInputError("That catalog item is a supply.")
                    return food
                normalized = food_source.normalize_barcode(line.barcode or "")
                if not normalized:
                    raise RecipeInputError("Enter a valid barcode.")
                hit = hits.get(normalized)
                if not hit:
                    raise RecipeInputError("Unknown barcode.")
                food, _created = await foods.find_or_create_food_by_barcode_from_hit(
                    store, household_id, normalized, hit, filled=filled
                )
                return food
            except foods.FoodsInputError as err:
                raise _wrap_foods(err) from err

        await hold_import_names(
            tx,
            household_id,
            (line.name for line in lines if _by_name(line)),
        )
        resolved = await hold_resolved_foods(
            tx,
            household_id,
            resolve_lines,
            lambda got: (f.id for _, f, _, _ in got if f is not None),
        )
        # With ``strict-macros`` on, a measured line no food stands on is not added: it
        # waits in the draft as the words it came in, for a person or an agent to settle.
        not_placed = [lines[index] for index, food, _, _ in resolved if food is None]
        unresolved = tuple(import_line_text(line) for line in not_placed)
        placed = [
            (food, quantity, note)
            for _, food, quantity, note in resolved
            if food is not None
        ]
        body = (
            parse_optional_text(instructions, "Instructions", 20_000)
            if instructions_given
            else None
        )
        recipe = await create_recipe(
            db,
            household_id=household_id,
            creator_id=creator_id,
            name=title,
            yield_portions=1 if yield_portions is None else yield_portions,
            instructions=body,
            source_url=source_url,
            tags=tags,
            notes=notes,
            prep_minutes=prep_minutes,
            cook_minutes=cook_minutes,
            verification="unverified",
            draft_expires_at=draft_expiry_from(clock.now_ms()),
        )
        await db.upsert_import(
            RecipeImport(
                recipe_id=recipe.id,
                household_id=household_id,
                source_kind="text",
                source_url=parse_source_url(source_url),
                source_text=raw,
                source_text_origin="pasted",
                transcript=None,
                credit=None,
                unresolved_lines=unresolved,
                problems=tuple(
                    not_found_problem(text, import_line_read(line))
                    for text, line in zip(unresolved, not_placed, strict=True)
                ),
                dismissed_mentions=(),
                imported_at=now_iso(),
            )
        )
        imported: list[Ingredient] = []
        # Numbered with no gap, so a waiting line that is settled later comes last.
        for position, (food, quantity, note) in enumerate(placed):
            imported.append(
                await db.insert_ingredient(
                    Ingredient(
                        id=new_id(),
                        household_id=household_id,
                        recipe_id=recipe.id,
                        display_name=food.name,
                        quantity=quantity,
                        food_id=food.id,
                        sort_order=position,
                        note=note,
                    )
                )
            )
        catalog = await foods.effective_foods_by_ids(
            store, household_id, [i.food_id for i in imported]
        )
        gaps = {
            i.id: ingredient_gap_kinds(i, catalog.get(i.food_id) if i.food_id else None)
            for i in imported
        }
        problems, verification = await recheck_recipe(db, household_id, recipe.id)
        saved = await db.get_recipe(household_id, recipe.id) or recipe
    # What Open Food Facts filled (the numbers of a food the household already had)
    # moves the other recipes' meals, and the plain food it is filed under.
    await recipe_follow.after_food_write(actor, household_id, filled)
    return TextImport(saved, imported, gaps, verification, problems)


# ======== the grocery list (``addRecipeToGrocery``)


@dataclass(frozen=True, slots=True)
class RemainderLine:
    """``RecipeGroceryRemainderLine``."""

    display_name: str
    need: Quantity | None
    remainder: Quantity | None
    skipped: bool
    unmeasured: bool
    tag: Cover | None
    food_id: str | None


def recipe_to_grocery_remainder(
    needs: Sequence[NeedLine],
    yield_portions: float,
    total_portions: float,
    stock: Sequence[kitchen.Item],
    catalog: Mapping[str, EffectiveFood],
) -> list[RemainderLine]:
    """``recipeToGroceryRemainder``: each need netted against the fridge."""
    scale = total_portions / yield_portions
    out: list[RemainderLine] = []
    for ing in needs:
        if ing.quantity is None:
            tag = already_have_tag(None, ing.food_id, stock, catalog)
            out.append(
                RemainderLine(
                    ing.display_name,
                    None,
                    None,
                    tag is not None and tag.cover == "full",
                    True,
                    tag,
                    ing.food_id,
                )
            )
            continue
        need = Quantity(round_amount(ing.quantity.amount * scale), ing.quantity.unit)
        tag = already_have_tag(need, ing.food_id, stock, catalog)
        if need.amount <= 0 or (tag is not None and tag.cover == "full"):
            out.append(
                RemainderLine(
                    ing.display_name, need, None, True, False, tag, ing.food_id
                )
            )
        elif tag is not None and tag.cover == "partial":
            out.append(
                RemainderLine(
                    ing.display_name,
                    need,
                    # A partial cover always says what is still needed.
                    Quantity(cast(float, tag.need), cast(str, tag.unit)),
                    False,
                    False,
                    tag,
                    ing.food_id,
                )
            )
        else:
            out.append(
                RemainderLine(
                    ing.display_name, need, need, False, False, None, ing.food_id
                )
            )
    return out


@dataclass(frozen=True, slots=True)
class GroceryAdd:
    added: list[kitchen.Line]
    skipped: list[RemainderLine]
    plan: list[RemainderLine]
    total_portions: float


async def add_recipe_to_grocery(
    actor: Actor,
    *,
    household_id: str,
    recipe_id: str,
    store_id: str,
    portion_counts: Sequence[float],
    total_portions: float | None,
    members: Sequence[MemberPortion],
    stock: Sequence[kitchen.Item],
    catalog: Mapping[str, EffectiveFood],
    source: kitchen.Source = "recipe",
) -> GroceryAdd:
    """``addRecipeToGrocery``: the recipe's remainder after the fridge, each line in
    its own write (as TS's store calls are), placed where the household keeps it."""
    total = resolve_total_portions(js_sum(portion_counts), total_portions)
    db = Db(actor)
    async with db.tx() as tx:
        stores = await kitchen.list_stores(tx, household_id)
    if not any(st.id == store_id for st in stores):
        raise RecipeInputError("Unknown store.")
    recipe = await require_recipe(db, household_id, recipe_id)
    await assert_recipe_verified(db, household_id, recipe_id)
    ingredients = await db.list_ingredients(household_id, recipe_id)
    if not ingredients:
        raise RecipeInputError("Add an ingredient first.")
    overrides = await db.list_overrides(household_id, recipe.id) if members else []
    plan = recipe_to_grocery_remainder(
        recipe_needs(
            ingredients=ingredients,
            yield_portions=recipe.yield_portions,
            overrides=overrides,
            members=members,
            total_portions=total,
            recipe_id=recipe.id,
            catalog=catalog,
        ),
        total,
        total,
        stock,
        catalog,
    )
    async with db.tx() as tx:
        other_section_id = await kitchen.resolve_section_id(tx, store_id)
        every_section = await kitchen.all_sections(tx, stores)
        existing = await kitchen.list_lines(tx, household_id)
        listed = await foods.list_foods(FoodsStore(tx), household_id)
    store_sections = [sec for sec in every_section if sec.store_id == store_id]
    family_by_id = {f.id: foods.family_of(f) for f in listed}

    def family_key(food_id: str) -> str:
        return family_by_id.get(food_id, food_id)

    def list_has_family(food_id: str | None) -> bool:
        if not food_id:
            return False
        family = family_key(food_id)
        return any(r.food_id and family_key(r.food_id) == family for r in existing)

    def ingredient_for(line: RemainderLine) -> Ingredient | None:
        fam = family_id_of(line.food_id, catalog) if line.food_id else None
        return next(
            (
                r
                for r in ingredients
                if (fam and r.food_id and family_id_of(r.food_id, catalog) == fam)
                or r.display_name == line.display_name
            ),
            None,
        )

    async def hold_line_food(tx: Tx, food_id: str) -> str:
        """The food a line is filed under, held (key share) and read again. A live
        one is used. An archived one (deleted from Saved, or merged away while
        this ran) is looked up through the recipe lines and version rows that
        named it, read again with their foods held: a merge repointed them to its
        kept food, which the line follows; a Saved delete left them on it, and
        the line is filed under it as before. Only a food that is gone is
        "Unknown food."."""
        sources = (
            [r.id for r in ingredients if r.food_id == food_id],
            [o.id for o in overrides if o.food_id == food_id],
        )
        live: dict[str, bool] = {}

        async def plan() -> frozenset[str]:
            named = await repo.foods_of_recipe_rows(tx, household_id, *sources)
            return frozenset({food_id, *named})

        async def lock(ids: frozenset[str]) -> None:
            live.clear()
            live.update(await kitchen.lock_food_refs_of(tx, household_id, sorted(ids)))

        await lock_until_stable(tx, plan, lock, widen_set)
        if live.get(food_id):
            return food_id
        named = await repo.foods_of_recipe_rows(tx, household_id, *sources)
        if food_id in named and food_id in live:
            return food_id
        moved = sorted(
            (f for f in named if f != food_id and f in live),
            key=lambda f: not live[f],
        )
        if moved:
            return moved[0]
        if food_id in live:
            return food_id
        raise RecipeInputError("Unknown food.")

    async def insert(
        kind: str,
        food_id: str | None,
        line: RemainderLine,
        q: Quantity,
        note: str | None,
    ) -> kitchen.Line:
        section = kitchen.suggest_section(
            sections=store_sections,
            all_sections=every_section,
            lines=existing,
            kind=cast(Any, kind),
            food_id=food_id,
            display_name=line.display_name,
            family_by_id=family_by_id,
        )
        section_id = section.id if section else other_section_id
        async with db.tx() as tx:
            # The lock order: the food (key share, step 0), then the store and the
            # section the line is filed into (key share, step 2), each read again
            # once held, so nothing the insert's foreign keys name is gone by then.
            filed = await hold_line_food(tx, food_id) if food_id else None
            if not await kitchen.hold_store(tx, household_id, store_id):
                raise RecipeInputError("Unknown store.")
            if not await kitchen.hold_section(tx, household_id, section_id):
                raise RecipeInputError("Unknown section.")
            return await kitchen.insert_line(
                tx,
                kitchen.Line(
                    id=new_id(),
                    household_id=household_id,
                    store_id=store_id,
                    section_id=section_id,
                    kind=cast(Any, kind),
                    display_name=line.display_name,
                    amount=q.amount,
                    unit=q.unit,
                    food_id=filed,
                    checked=False,
                    source=source,
                    source_fridge_item_id=None,
                    note=note,
                ),
            )

    added: list[kitchen.Line] = []
    skipped: list[RemainderLine] = []
    for line in plan:
        if line.unmeasured:
            if line.skipped or list_has_family(line.food_id):
                skipped.append(line)
                continue
            ingredient = ingredient_for(line)
            kind = ingredient.kind if ingredient else "food"
            food_id = line.food_id or (ingredient.food_id if ingredient else None)
            if not food_id:
                skipped.append(line)
                continue
            eff = catalog.get(food_id)
            unit = placeholder_amount_unit(eff.food.default_unit if eff else "")
            inserted = await insert(kind, food_id, line, Quantity(1, unit), "to taste")
            existing.append(inserted)
            added.append(inserted)
            continue
        if line.skipped or line.remainder is None:
            skipped.append(line)
            continue
        ingredient = ingredient_for(line)
        kind = ingredient.kind if ingredient else "food"
        food_id = line.food_id or (ingredient.food_id if ingredient else None)
        added.append(await insert(kind, food_id, line, line.remainder, None))
    return GroceryAdd(added, skipped, plan, total)


# ======== what the recipe meals are missing (``upcoming_recipe_needs``)

# ``copy/toasts.ts``: the note on a list line whose stock could not be counted.
UNKNOWN_STOCK_NOTE = "Check what you have"
# Days from today the recipe meals are looked at for what they are missing.
MISSING_NOTICE_DAYS = 3
# The span the add-missing tool reads when it is given no ``to``.
MISSING_DEFAULT_DAYS = 7
_EPOCH_ORDINAL = datetime(1970, 1, 1).toordinal()


def _day_number(day: str) -> int:
    """Whole days since 1970-01-01: calendar math, no zone, no DST."""
    return datetime.fromisoformat(day[:10]).toordinal() - _EPOCH_ORDINAL


def _date_of(day: int) -> str | None:
    """The ``YYYY-MM-DD`` of a day number; None past the calendar's last day."""
    try:
        return datetime.fromordinal(day + _EPOCH_ORDINAL).date().isoformat()
    except ValueError, OverflowError:
        return None


def shift_day(day: str, days: int) -> str:
    """``day`` moved by ``days`` calendar days."""
    moved = _date_of(_day_number(day) + days)
    if moved is None:
        raise ApiError(Code.invalid_input, "A day must be like 2026-11-12.")
    return moved


def week_start(day: str) -> str:
    """The Monday of the ISO week a day falls in."""
    n = _day_number(day)
    sunday_first = (n + 4) % 7  # 0 = Sunday, like ``Date#getUTCDay``
    return cast(str, _date_of(n - (sunday_first + 6) % 7))


@dataclass(frozen=True, slots=True)
class MealNeed:
    meal_id: str
    recipe_id: str
    recipe_name: str
    date: str
    slot: str
    servings: float
    need: Quantity | None
    # The meal owner's own today, when read from the meals: how far away the meal is
    # is counted from it, not from the household's today.
    owner_today: str | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class MissingLine:
    food_id: str | None
    display_name: str
    need: Quantity | None
    have: Quantity | None
    missing: Quantity | None
    unknown: bool
    unmeasured: bool
    needed_by: list[MealNeed]


def own_weights_of(listed: Sequence[Food]) -> dict[str, EffectiveFood]:
    """Each listed row read by its own weights, as the grocery add and the cook always
    read them: an ordinary food keeps its own weight whatever its usual product weighs.
    ``quick_logged`` on what comes back is the mark only while the food's own numbers
    are in use (``foods.numbers_are_per_serving``), which a row alone does not say:
    under a usual product with numbers the food converts as any food does. Only a
    marked food is resolved, and nothing is read from the database."""
    resolved = foods.effective_foods_from_listed(listed)
    return {
        f.id: EffectiveFood(
            replace(f, quick_logged=resolved[f.id].food.quick_logged)
            if f.quick_logged
            else f,
            None,
        )
        for f in listed
    }


def _plain_factors(entry: EffectiveFood | None) -> Factors | None:
    """What an effective food converts with. Its own row's mark would say nothing about
    a usual product's numbers, so a row goes through ``own_weights_of`` first."""
    if entry is None:
        return None
    food = entry.food
    return Factors(
        food.grams_per_each, food.grams_per_ml, per_serving=food.quick_logged
    )


def _amount_between(
    amount: float, unit: str, to: str, row: Factors | None, need: Factors | None
) -> float | None:
    """``amountInUnit``: within a dimension, else through grams with the row's
    factors first; a missing factor is None."""
    if unit == to:
        return amount
    if is_quantity_unit(unit) and is_quantity_unit(to):
        try:
            return convert_quantity(amount, unit, to)
        except ValueError:
            pass
    return shared_amount(amount, unit, to, row, need)


def _amount_in(
    amount: float, unit: str, to: str, holder: Factors | None, wanter: Factors | None
) -> float | None:
    """``amountIn`` of ``plan-week.ts``: either side may know the factor."""
    return _amount_between(amount, unit, to, holder, shared_factors(holder, wanter))


def _unit_kind(unit: str) -> str:
    return dimension_of(unit) if is_quantity_unit(unit) else f"unit:{unit}"


_KIND_RANK = {"mass": 0, "volume": 1, "count": 2}


def _compare_kinds(a: str, b: str) -> int:
    return (_KIND_RANK.get(a, 3) - _KIND_RANK.get(b, 3)) or locale_compare(a, b)


@dataclass(slots=True)
class _Bucket:
    kind: str
    unit: str
    amount: float
    entries: list[tuple[MealNeed, Quantity | None]]
    # Each meal's own need, unrounded and in its own unit: what the sheet's rows add up.
    parts: list[tuple[MealNeed, float, str]] = field(default_factory=lambda: [])


@dataclass(slots=True)
class _Group:
    key: str
    food_id: str | None
    display_name: str
    food: Factors | None
    buckets: dict[str, _Bucket]
    unmeasured: list[tuple[MealNeed, Quantity | None]]


def _as_needs(entries: Sequence[tuple[MealNeed, Quantity | None]]) -> list[MealNeed]:
    return [replace(info, need=need) for info, need in entries]


def _base_buckets(group: _Group) -> list[_Bucket]:
    ordered = sorted(
        group.buckets.values(),
        key=functools.cmp_to_key(lambda a, b: _compare_kinds(a.kind, b.kind)),
    )
    bases: list[_Bucket] = []
    for bucket in ordered:
        joined = False
        for base in bases:
            amount = _amount_in(
                bucket.amount, bucket.unit, base.unit, group.food, group.food
            )
            if amount is None:
                continue
            base.amount += amount
            base.entries.extend(bucket.entries)
            base.parts.extend(bucket.parts)
            joined = True
            break
        if not joined:
            bases.append(
                _Bucket(
                    bucket.kind,
                    bucket.unit,
                    bucket.amount,
                    list(bucket.entries),
                    list(bucket.parts),
                )
            )
    return bases


@dataclass(frozen=True, slots=True)
class StockRow:
    """``LinkedNeed``: what one fridge row holds."""

    quantity: Quantity | None
    food_id: str | None


@dataclass(frozen=True, slots=True)
class NeedEntry:
    """What one logged recipe meal needs: its lines, and the factor they
    scale by (1 when the lines are already for the portions)."""

    info: MealNeed
    lines: Sequence[NeedLine]
    scale: float


def _group_needs(
    entries: Sequence[NeedEntry], catalog: Mapping[str, EffectiveFood]
) -> dict[str, _Group]:
    """The meals' lines grouped per food family, each in a bucket per kind of unit:
    what the count and the sheet's rows both read."""
    groups: dict[str, _Group] = {}
    for entry in entries:
        info, lines, scale = entry.info, entry.lines, entry.scale
        for ingredient in lines:
            key = (
                family_id_of(ingredient.food_id, catalog)
                if ingredient.food_id
                else f"name:{js_trim(ingredient.display_name).lower()}"
            )
            factors = (
                _plain_factors(catalog.get(ingredient.food_id))
                if ingredient.food_id
                else None
            )
            group = groups.get(key)
            if group is None:
                group = _Group(
                    key,
                    ingredient.food_id,
                    ingredient.display_name,
                    factors,
                    {},
                    [],
                )
                groups[key] = group
            elif factors is not None:
                group.food = Factors(
                    group.food.grams_per_each
                    if group.food and group.food.grams_per_each is not None
                    else factors.grams_per_each,
                    group.food.grams_per_ml
                    if group.food and group.food.grams_per_ml is not None
                    else factors.grams_per_ml,
                    per_serving=factors.per_serving
                    or (group.food is not None and group.food.per_serving),
                )
            q = ingredient.quantity
            if q is None:
                group.unmeasured.append((info, None))
                continue
            scaled = q.amount * scale
            entry = (info, Quantity(round_amount(scaled), q.unit))
            part = (info, scaled, q.unit)
            kind = _unit_kind(q.unit)
            bucket = group.buckets.get(kind)
            if bucket is None:
                group.buckets[kind] = _Bucket(kind, q.unit, scaled, [entry], [part])
                continue
            converted = _amount_in(scaled, q.unit, bucket.unit, None, None)
            bucket.amount += scaled if converted is None else converted
            bucket.entries.append(entry)
            bucket.parts.append(part)
    return groups


def family_weights(
    entries: Sequence[NeedEntry], catalog: Mapping[str, EffectiveFood]
) -> dict[str, Factors | None]:
    """What each food family of ``entries`` converts with: the first weight any of its
    foods gives, in the entries' order, as ``missing_from_needs`` counts."""
    return {key: group.food for key, group in _group_needs(entries, catalog).items()}


def missing_from_needs(
    entries: Sequence[NeedEntry],
    stock: Sequence[StockRow],
    catalog: Mapping[str, EffectiveFood],
) -> list[MissingLine]:
    """The shortfall of ``entries`` beyond the stock, per food family and kind of
    unit (the half of ``missingForPlan`` after each meal's lines are worked out). The
    grocery list is not counted here: ``net_of_list`` takes it off, across all of a
    family's lines at once."""
    groups = _group_needs(entries, catalog)
    out: list[MissingLine] = []
    for group in groups.values():
        held = [
            row
            for row in stock
            if group.food_id is not None
            and row.food_id is not None
            and family_id_of(row.food_id, catalog) == group.key
        ]
        bases = _base_buckets(group)
        used: set[int] = set()
        rows = [r for r in held if r.quantity is not None and r.quantity.amount > 0]
        for bucket in bases:
            need = round_amount(bucket.amount)
            if not need > 0:
                continue
            have = 0.0
            counted_rows = 0
            uncounted = 0
            for index, row in enumerate(rows):
                quantity = cast(Quantity, row.quantity)  # a bucket holds measured rows
                converted = _amount_in(
                    quantity.amount,
                    quantity.unit,
                    bucket.unit,
                    _plain_factors(catalog.get(row.food_id)) if row.food_id else None,
                    group.food,
                )
                if converted is None:
                    uncounted += 1
                    continue
                if index in used:
                    continue
                used.add(index)
                have += converted
                counted_rows += 1
            have = round_amount(have)
            short = round_amount(need - have)
            if counted_rows > 0 and short <= 0:
                continue
            unknown = uncounted > 0
            out.append(
                MissingLine(
                    group.food_id,
                    group.display_name,
                    Quantity(need, bucket.unit),
                    Quantity(have, bucket.unit) if counted_rows > 0 else None,
                    Quantity(need if unknown else short, bucket.unit),
                    unknown,
                    False,
                    _as_needs(bucket.entries),
                )
            )
        if (
            not bases
            and group.unmeasured
            and not any((r.quantity.amount if r.quantity else 0) > 0 for r in held)
        ):
            out.append(
                MissingLine(
                    group.food_id,
                    group.display_name,
                    None,
                    None,
                    None,
                    False,
                    True,
                    _as_needs(group.unmeasured),
                )
            )

    def compare(a: MissingLine, b: MissingLine) -> int:
        da = a.needed_by[0].date if a.needed_by else ""
        db_ = b.needed_by[0].date if b.needed_by else ""
        return locale_compare(da, db_) or locale_compare(a.display_name, b.display_name)

    return sorted(out, key=functools.cmp_to_key(compare))


# ---- the sheet's rows: every ingredient of what was just logged, and where it stands

type RowState = Literal["missing", "on_list", "enough", "some", "none"]


def row_amount(amount: float) -> float | None:
    """A row's amount that is not a missing one: three decimals, so a quarter teaspoon
    in a recipe for eight reads 0.031 rather than 0; None when even that is 0."""
    rounded = math_round(amount * 1000) / 1000
    return rounded if rounded > 0 else None


def row_cap(amount: float) -> float:
    """What a missing row may add at most: this recipe's need, at the count's one
    decimal or rounded up at the third, whichever is larger. ¾ cup reads 0.8 (and a
    line of that leaves nothing missing, as the count rounds), 0.04 kg reads 0.04."""
    return max(round_amount(amount), math.ceil(round(amount * 1000, 6)) / 1000)


@dataclass(frozen=True, slots=True)
class IngredientRow:
    """One ingredient of the logged meals: ``amount`` and ``unit`` are None together
    for a row with no amount; ``listed`` and ``have`` are what the grocery list and the
    kitchen hold of the food, each in its own unit."""

    food_id: str
    display_name: str
    amount: float | None
    unit: str | None
    state: RowState
    ticked: bool
    listed: tuple[Quantity, ...]
    have: tuple[Quantity, ...]


def _per_unit(quantities: Iterable[Quantity]) -> tuple[Quantity, ...]:
    totals: dict[str, float] = {}
    for q in quantities:
        totals[q.unit] = totals.get(q.unit, 0.0) + q.amount
    return tuple(
        Quantity(math_round(total * 1e9) / 1e9, unit) for unit, total in totals.items()
    )


def _held_state(
    need: float | None,
    unit: str | None,
    stock: Sequence[StockRow],
    group: _Group,
    catalog: Mapping[str, EffectiveFood],
) -> RowState:
    """``enough``, ``some`` or ``none`` for a food that is neither missing nor listed."""
    rows = [r for r in stock if r.quantity is not None and r.quantity.amount > 0]
    if not rows:
        return "none"
    if need is None or unit is None:
        return "enough"
    have = 0.0
    for row in rows:
        quantity = cast(Quantity, row.quantity)
        converted = _exact_amount(
            quantity.amount,
            quantity.unit,
            unit,
            _plain_factors(catalog.get(row.food_id)) if row.food_id else None,
            group.food,
        )
        if converted is None:
            return "some"
        have += converted
    return "enough" if have + 1e-9 >= need else "some"


def _exact_amount(
    amount: float, unit: str, to: str, holder: Factors | None, wanter: Factors | None
) -> float | None:
    """``_amount_in`` without the tenth every conversion rounds to, which a row's
    small amounts cannot take (40 g is 0.04 kg, not 0). A unit of one dimension is a
    plain ratio; across dimensions the conversion goes through grams as before, on an
    amount scaled up a million times so its tenth is a millionth of the amount."""
    if unit == to:
        return amount
    if (
        is_quantity_unit(unit)
        and is_quantity_unit(to)
        and unit != "each"
        and to != "each"
        and dimension_of(unit) == dimension_of(to)
    ):
        return amount * canonical_factor(unit) / canonical_factor(to)
    scaled = _amount_in(amount * 1_000_000, unit, to, holder, wanter)
    return None if scaled is None else scaled / 1_000_000


def _part_total(
    bucket: _Bucket, wanted: AbstractSet[str], to: str, group: _Group
) -> float:
    """What the ``wanted`` meals of a bucket need, in unit ``to``, unrounded."""
    return js_sum(
        cast(float, _exact_amount(amount, unit, to, group.food, group.food))
        for info, amount, unit in bucket.parts
        if info.meal_id in wanted
    )


def _row_of(
    group: _Group,
    amount: float | None,
    unit: str | None,
    state: RowState,
    listed: tuple[Quantity, ...],
    have: tuple[Quantity, ...],
) -> IngredientRow:
    return IngredientRow(
        cast(str, group.food_id),
        group.display_name,
        amount,
        unit,
        state,
        state == "missing",
        listed,
        have,
    )


def ingredient_rows(
    entries: Sequence[NeedEntry],
    *,
    logged: AbstractSet[str],
    counted: AbstractSet[str],
    missing: Sequence[MissingLine],
    stock: Sequence[StockRow],
    on_list: Sequence[kitchen.Line],
    catalog: Mapping[str, EffectiveFood],
    weights: Mapping[str, Factors | None],
) -> list[IngredientRow]:
    """A row for each food (and each kind of unit that will not convert) of the
    ``logged`` meals, plus any food the other meals of the recipe are ``missing``.
    ``entries`` are all of the recipe's meals on the days, a meal's ``meal_id``
    naming whether it is in ``logged`` and whether it ``counted`` (is on its owner's
    today or later and not cooked). ``missing`` is the count's own answer for the
    recipe: a row is missing when the count says so, with the count's unit and amount
    (one decimal) capped at what the counted meals need. ``on_list`` is the unchecked
    lines. A row that is not missing shows what the logged meals need. ``weights`` is
    what the count converts each family with (``family_weights``): this recipe may name
    a plain food with no density whose product another recipe names, and the count adds
    them through the product's."""
    rows: list[IngredientRow] = []
    for group in _group_needs(entries, catalog).values():
        if group.food_id is None:
            continue
        group.food = weights.get(group.key, group.food)
        held = [
            r
            for r in stock
            if r.food_id is not None and family_id_of(r.food_id, catalog) == group.key
        ]
        listed = tuple(
            Quantity(g.amount, g.unit)
            for g in on_list
            if g.food_id is not None
            and g.amount > 0
            and family_id_of(g.food_id, catalog) == group.key
        )
        have = _per_unit(
            r.quantity for r in held if r.quantity is not None and r.quantity.amount > 0
        )
        lines = [
            ln
            for ln in missing
            if ln.food_id is not None and family_id_of(ln.food_id, catalog) == group.key
        ]

        bases = _base_buckets(group)
        for bucket in bases:
            line = next(
                (
                    ln
                    for ln in lines
                    if ln.need is not None
                    and _amount_in(1, bucket.unit, ln.need.unit, group.food, group.food)
                    is not None
                ),
                None,
            )
            logged_need = _part_total(bucket, logged, bucket.unit, group)
            if line is None and not any(
                info.meal_id in logged for info, _, _ in bucket.parts
            ):
                continue
            if line is not None and line.missing is not None:
                cap = row_cap(_part_total(bucket, counted, line.missing.unit, group))
                shown = (
                    line.missing.amount
                    if not cap > 0
                    else min(line.missing.amount, cap)
                )
                rows.append(
                    _row_of(group, shown, line.missing.unit, "missing", listed, have)
                )
                continue
            amount = row_amount(logged_need)
            unit = None if amount is None else bucket.unit
            if listed:
                rows.append(_row_of(group, amount, unit, "on_list", listed, have))
            else:
                state = _held_state(logged_need, bucket.unit, held, group, catalog)
                rows.append(_row_of(group, amount, unit, state, listed, have))
        if bases or not group.unmeasured:
            continue
        shown_unmeasured = any(info.meal_id in logged for info, _ in group.unmeasured)
        absent = next((ln for ln in lines if ln.unmeasured), None)
        if not shown_unmeasured and absent is None:
            continue
        if absent is not None:
            rows.append(_row_of(group, None, None, "missing", listed, have))
        elif listed:
            rows.append(_row_of(group, None, None, "on_list", listed, have))
        else:
            state = _held_state(None, None, held, group, catalog)
            rows.append(_row_of(group, None, None, state, listed, have))
    return rows


def listed_unmeasured_is_not_missing(
    lines: Sequence[MissingLine],
    on_list: Sequence[kitchen.Line],
    catalog: Mapping[str, EffectiveFood],
) -> list[MissingLine]:
    """The count's lines without a to-taste food an unchecked grocery line of the same
    family lists. A checked-off line lists nothing here; the agent's add and the notices
    read it as listed, as they always did, from the whole needs."""
    listed = {
        family_id_of(g.food_id, catalog)
        for g in on_list
        if not g.checked and g.food_id is not None
    }
    return [
        ln
        for ln in lines
        if not (
            ln.unmeasured
            and ln.food_id is not None
            and family_id_of(ln.food_id, catalog) in listed
        )
    ]


def net_of_list(
    lines: Sequence[MissingLine],
    grocery: Sequence[kitchen.Line],
    own: Mapping[str, EffectiveFood],
) -> list[tuple[MissingLine, kitchen.Line | None]]:
    """What the open grocery lines of each food family already hold, taken off the
    missing amounts (``lines``, each food's whole needs beyond the stock): the line
    with ``missing`` the need not covered by the list, or, with the first grocery line
    that covers it, a line the list covers wholly. The one rule the missing read, the
    grocery add and the notice count the list by. A grocery line's amount is spent
    once across the family's needs, in the order given (the soonest meal first): what
    one need leaves over goes to the next, in that need's unit. A line
    that is checked, has no amount or whose unit will not convert to the need's unit
    (by each food's own weights, ``own``) takes nothing off."""
    held = [
        g for g in grocery if not g.checked and g.food_id is not None and g.amount > 0
    ]
    left = {g.id: g.amount for g in held}
    answers: list[tuple[MissingLine, kitchen.Line | None]] = []
    for line in lines:
        if line.missing is None or line.food_id is None:
            answers.append((line, None))
            continue
        unit = line.missing.unit
        family = family_id_of(line.food_id, own)
        short = line.missing.amount
        first: kitchen.Line | None = None
        for row in held:
            if not short > 0:
                break
            if left[row.id] <= 0 or family_id_of(cast(str, row.food_id), own) != family:
                continue
            converted = _amount_between(
                left[row.id],
                row.unit,
                unit,
                _plain_factors(own.get(cast(str, row.food_id))),
                _plain_factors(own.get(line.food_id)),
            )
            if converted is None or not converted > 0:
                continue
            first = first or row
            if round_amount(converted - short) <= 0:
                short = round_amount(short - converted)
                left[row.id] = 0
            else:
                left[row.id] *= 1 - short / converted
                short = 0
        if first is None:
            answers.append((line, None))
        elif not short > 0:
            answers.append((line, first))
        else:
            answers.append((replace(line, missing=Quantity(short, unit)), None))
    return answers


def unknown_missing_notice(line: MissingLine, added: Quantity | None) -> str:
    full = (
        line.missing is not None
        and added is not None
        and added.unit == line.missing.unit
        and added.amount == line.missing.amount
    )
    if added is None:
        what = "the full amount"
    elif full:
        what = f"the full {js(added.amount)} {added.unit}"
    else:
        what = f"{js(added.amount)} {added.unit} more"
    return (
        f"{line.display_name}: can't tell how much of it you already have, so {what} "
        "is on the list."
    )


@dataclass(frozen=True, slots=True)
class ListCover:
    covered: bool
    existing: kitchen.Line | None = None
    amount: float | None = None
    open: tuple[kitchen.Line, ...] = ()


def cover_on_list(
    line: MissingLine,
    food_id: str,
    lines: Sequence[kitchen.Line],
    foods_by_id: Mapping[str, EffectiveFood],
) -> ListCover:
    """``coverOnList``: whether the list already covers an unmeasured line, and the
    open lines of the food beside a measured one (its amount is net: ``net_of_list``);
    the one dedupe "add to groceries" and the missing-food notice share."""
    family = family_id_of(food_id, foods_by_id)
    same_food = [
        r
        for r in lines
        if r.food_id is not None and family_id_of(r.food_id, foods_by_id) == family
    ]
    open_lines = tuple(r for r in same_food if not r.checked)
    amount = line.missing.amount if line.missing else None
    if line.missing is None:
        if same_food:
            return ListCover(True, same_food[0])
        return ListCover(False, None, amount, open_lines)
    # ``missing`` is already net of the open lines (``net_of_list``): what they hold
    # is not taken off a second time, whatever was netted before.
    return ListCover(False, None, amount, open_lines)


def pick_missing_lines(
    lines: Sequence[MissingLine], food_ids: Sequence[str] | None
) -> list[MissingLine]:
    """``pickMissingLines``: None means every line; a list keeps only those foods."""
    if food_ids is None:
        return list(lines)
    wanted = {i.lower() for i in food_ids}
    return [
        ln for ln in lines if ln.food_id is not None and ln.food_id.lower() in wanted
    ]


@dataclass(slots=True)
class MissingAdded:
    added: list[kitchen.Line] = field(default_factory=lambda: [])
    on_list: list[tuple[MissingLine, kitchen.Line]] = field(default_factory=lambda: [])
    also_on_list: list[tuple[MissingLine, kitchen.Line, tuple[kitchen.Line, ...]]] = (
        field(default_factory=lambda: [])
    )
    unknown: list[tuple[MissingLine, str]] = field(default_factory=lambda: [])
    skipped: list[tuple[MissingLine, str]] = field(default_factory=lambda: [])


async def add_missing_to_groceries(
    actor: Actor,
    household_id: str,
    lines: Sequence[MissingLine],
    *,
    store_id: str | None = None,
) -> MissingAdded:
    """``addMissingToGroceries``: what ``lines`` (each food's whole needs beyond the
    stock, ``MissingReading.needs``) still lack once the list is counted, on the list
    with source ``plan``, never doubling what the list holds, under the household's
    ``plan-missing`` lock."""
    async with run(actor) as tx:
        await advisory_xact_lock(tx, repo.plan_lock_key("plan-missing", household_id))
        stores = await kitchen.list_stores(tx, household_id)
        if not stores:
            raise kitchen.KitchenInputError("Add a store first.")
        listed = await foods.list_foods(FoodsStore(tx), household_id)
        foods_by_id = own_weights_of(listed)
        before = await kitchen.list_lines(tx, household_id)
        result = MissingAdded()
        # The list as it is now, under the lock, taken off what each line needs: a
        # line added, raised, checked or deleted since the read counts as it stands.
        netted = net_of_list(lines, before, foods_by_id)
        for given, (line, covering) in zip(lines, netted, strict=True):
            if not line.food_id:
                result.skipped.append((line, "no food"))
                continue
            if covering is not None:
                result.on_list.append((given, covering))
                continue
            cover = cover_on_list(line, line.food_id, before, foods_by_id)
            if cover.covered:
                result.on_list.append((line, cast(kitchen.Line, cover.existing)))
                continue
            try:
                added = await kitchen.add_line(
                    actor,
                    household_id,
                    kind="food",
                    store_id=store_id,
                    food_id=line.food_id,
                    amount=cover.amount,
                    unit=line.missing.unit if line.missing else None,
                    source="plan",
                )
                inserted = added.line
                if line.unmeasured or (line.unknown and inserted.note is None):
                    noted = await kitchen.update_line(
                        tx,
                        replace(
                            inserted,
                            note="to taste" if line.unmeasured else UNKNOWN_STOCK_NOTE,
                        ),
                    )
                    if noted is not None:
                        inserted = noted
                result.added.append(inserted)
                if cover.open:
                    result.also_on_list.append((line, inserted, cover.open))
                if line.unknown:
                    result.unknown.append(
                        (
                            line,
                            unknown_missing_notice(
                                line, Quantity(inserted.amount, inserted.unit)
                            ),
                        )
                    )
            except kitchen.KitchenInputError as err:
                result.skipped.append((line, err.detail or str(err)))
        # A food that got a line now is not also "already on the list" for the
        # other unit its meals need.
        got = {line.food_id for line in result.added}
        result.on_list = [(m, row) for m, row in result.on_list if m.food_id not in got]
        return result


def _plan_when(planned_on: str, days_left: float) -> str:
    """``restockWhen``."""
    if days_left < 0:
        return "expired"
    if days_left == 0:
        return "today"
    if days_left == 1:
        return "tomorrow"
    return kitchen.weekday_long(planned_on)


def plan_missing_sentence(n: Notice) -> str:
    p = n.params
    name = _js_string(p.get("name"))
    amount = p["amounts"] if isinstance(p.get("amounts"), str) else None
    count = float(p.get("recipeCount") or 1)
    recipe = (
        f"{_js_string(p.get('recipeName'))} and {js(count - 1)} more"
        if count > 1
        else _js_string(p.get("recipeName"))
    )
    when = _plan_when(_js_string(p.get("plannedOn")), float(p.get("daysLeft") or 0))
    if p.get("unknown") == "yes":
        needed = f", {amount} needed for" if amount is not None else ", needed for"
        return f"{name}: can't tell how much you have{needed} {recipe}, {when}"
    return f"{name}{f', {amount},' if amount is not None else ''} missing for {recipe}, {when}"


def plan_missing_digest(n: Notice) -> dict[str, Any]:
    p = n.params
    days_left = float(p.get("daysLeft") or 0)
    recipe = _js_string(p.get("recipeName"))
    count = float(p.get("recipeCount") or 1)
    more = f" +{js(count - 1)}" if count > 1 else ""
    return {
        "title": _js_string(p.get("name")),
        "detail": f"{_plan_when(_js_string(p.get('plannedOn')), days_left)} · "
        f"{recipe.lower()}{more}",
        "detail_tone": "warn" if days_left <= 1 else None,
        "group_key": "recipe_gaps",
        "group_label": "Missing for planned meals",
        "dot_tone": "warn",
    }


def plan_missing_wire(n: Notice, digest: Mapping[str, Any]) -> dict[str, Any]:
    scope = n.params.get("dismissScope")
    return {
        "code": n.code,
        "severity": n.severity,
        "subject": {"kind": n.subject_kind, "id": n.subject_id, "recipe_id": None},
        "related": [{"kind": r.kind, "id": r.id, "name": r.name} for r in n.related],
        "message": plan_missing_sentence(n),
        "action": {"label": "Add"},
        "title": digest["title"],
        "detail": digest["detail"],
        "group_key": digest["group_key"],
        "group_label": digest["group_label"],
        "dot_tone": digest["dot_tone"],
        "detail_tone": digest["detail_tone"],
        "can_dismiss": True,
        "dismiss_label": "Dismiss",
        "dismiss": {
            "code": n.code,
            "subject_kind": n.subject_kind,
            "subject_id": n.subject_id,
            "related_id": scope if isinstance(scope, str) and scope != "" else None,
        },
    }


def _dismissal_key_string(n: Notice) -> str:
    scope = n.params.get("dismissScope")
    return key_string(
        DismissalKey(
            n.code,
            n.subject_kind,
            n.subject_id,
            scope if isinstance(scope, str) else "",
        )
    )


# ---- the missing-ingredient notice (``planMissingNotices``, ``copy/notices.ts``)


def _days_left(need: MealNeed, today: str) -> int:
    """How many days away a meal is, from its owner's own today (the household's
    ``today`` when the meal was not read with one); a day gone reads as today."""
    return max(0, kitchen.days_until_expiry(need.owner_today or today, need.date))


def plan_missing_notices(
    *,
    missing: Sequence[MissingLine],
    lines: Sequence[kitchen.Line],
    foods_by_id: Mapping[str, EffectiveFood],
    today: str,
) -> list[Notice]:
    """One notice per food the next days' recipe meals need that is neither held nor
    on the list. A dismissal is held for the week (``week:<Monday of today>``), so it
    outlives the meal behind it."""
    by_food: dict[str, tuple[list[MissingLine], list[Quantity], list[bool]]] = {}
    for line, covering in net_of_list(missing, lines, foods_by_id):
        if not line.food_id or covering is not None:
            continue
        cover = cover_on_list(line, line.food_id, lines, foods_by_id)
        if cover.covered or not line.needed_by:
            continue
        entry = by_food.setdefault(line.food_id, ([], [], [False]))
        entry[0].append(line)
        entry[2][0] = entry[2][0] or line.unknown
        if line.missing is not None and cover.amount is not None:
            entry[1].append(Quantity(cover.amount, line.missing.unit))
    out: list[Notice] = []
    for food_id, (food_lines, parts, unknown) in by_food.items():
        needs = [n for ln in food_lines for n in ln.needed_by]
        # The soonest meal, counted from its owner's own today: a member ahead of
        # the household's zone has a meal tonight that is the household's tomorrow,
        # a member behind it one on their own today that is the household's
        # yesterday. Both read as today, and the earlier day wins a tie.
        first = min(needs, key=lambda n: (_days_left(n, today), n.date))
        related: list[kitchen.Related] = []
        seen: set[str] = set()
        for need in needs:
            if need.recipe_id in seen:
                continue
            seen.add(need.recipe_id)
            related.append(kitchen.Related("recipe", need.recipe_id, need.recipe_name))
        params: dict[str, Any] = {
            "name": food_lines[0].display_name,
            "foodId": food_id,
            "unknown": "yes" if unknown[0] else "no",
            "recipeName": first.recipe_name,
            "recipeCount": len(related),
            "plannedOn": first.date,
            "daysLeft": _days_left(first, today),
            "dismissScope": f"week:{week_start(today)}",
        }
        if parts:
            params["amounts"] = " + ".join(f"{js(p.amount)} {p.unit}" for p in parts)
        out.append(
            Notice(
                code="plan.missing_ingredient",
                subject_kind="food",
                subject_id=food_id,
                params=params,
                related=tuple(related),
            )
        )
    return out


async def open_plan_notices(
    actor: Actor,
    household_id: str,
    today: str,
    zone: str,
    *,
    include_dismissed: bool = False,
) -> list[Notice]:
    """The missing-ingredient half of ``noticesFor`` (``actionable``): what the recipe
    meals of the next ``MISSING_NOTICE_DAYS`` days still need (each member's days
    from their own today; ``today`` and ``zone`` are the household's), as the
    notices the household has not dismissed, or every one with
    ``include_dismissed`` (``dismissNotice`` looks a mark up that way)."""
    db = Db(actor)
    async with db.tx() as tx:
        dismissed = dismissed_key_set(
            await list_for_household_once(actor, tx, household_id)
        )
        listed = await foods.list_foods(FoodsStore(tx), household_id)
        lines = await kitchen.list_lines_once(actor, tx, household_id)
    missing = await missing_needs(actor, household_id, today, zone)
    found = plan_missing_notices(
        missing=missing,
        lines=lines,
        foods_by_id=own_weights_of(listed),
        today=today,
    )
    return sort_notices(
        n
        for n in found
        if include_dismissed or _dismissal_key_string(n) not in dismissed
    )


async def missing_needs(
    actor: Actor, household_id: str, today: str, zone: str
) -> list[MissingLine]:
    """The whole needs (``MissingReading.needs``) of the recipe meals of the next
    ``MISSING_NOTICE_DAYS`` days, each member's days from their own today."""
    return (
        await missing_reading(
            actor,
            household_id,
            today,
            shift_day(today, MISSING_NOTICE_DAYS - 1),
            household_days(zone),
        )
    ).needs


async def plan_missing_lines_of_food(
    actor: Actor, household_id: str, today: str, zone: str, food_id: str
) -> list[MissingLine]:
    """The notice's one-tap action (``notice-actions.ts`` ``addPlanMissing``): what
    the recipe meals of the next ``MISSING_NOTICE_DAYS`` days are missing of this one
    food, worked out from the meals as they are now (one line per kind of unit),
    over the same days as ``open_plan_notices``. The lines are the food's whole needs:
    ``add_missing_to_groceries`` takes the list off them."""
    missing = await missing_needs(actor, household_id, today, zone)
    return [line for line in missing if line.food_id == food_id]


def missing_wire(line: MissingLine) -> dict[str, Any]:
    return {
        "food_id": line.food_id,
        "display_name": line.display_name,
        "amount": line.missing.amount if line.missing else None,
        "unit": line.missing.unit if line.missing else None,
        "unknown": line.unknown,
        "unmeasured": line.unmeasured,
        "needed_by": [
            {
                "meal_id": n.meal_id,
                "recipe_id": n.recipe_id,
                "recipe_name": n.recipe_name,
                "date": n.date,
                "slot": n.slot,
            }
            for n in line.needed_by
        ],
    }


def _structure_added(
    result: MissingAdded, structured: dict[str, list[dict[str, Any]]]
) -> None:
    """What an add-to-groceries answered, as its structured lines."""
    for line in result.added:
        structured["added"].append(
            {
                "line_id": line.id,
                "food_id": line.food_id,
                "display_name": line.display_name,
                "amount": line.amount,
                "unit": line.unit,
                "store_id": line.store_id,
                "note": line.note,
            }
        )
    for missing_line, existing in result.on_list:
        structured["on_list"].append(
            {
                "food_id": missing_line.food_id,
                "display_name": missing_line.display_name,
                "existing_line_id": existing.id,
            }
        )
    for missing_line, notice in result.unknown:
        structured["unknown"].append(
            {
                "food_id": missing_line.food_id,
                "display_name": missing_line.display_name,
                "notice": notice,
            }
        )
    for missing_line, reason in result.skipped:
        structured["skipped"].append(
            {
                "food_id": missing_line.food_id,
                "display_name": missing_line.display_name,
                "reason": reason,
            }
        )


def _check_day(name: str, text: str) -> str:
    """A ``from`` or ``to`` day: ``YYYY-MM-DD`` and a real calendar day."""
    value = js_trim(text)
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        parsed = None
    if _LOG_DAY.fullmatch(value) is None or parsed is None:
        raise ApiError(Code.invalid_input, f"{name} must be a date (YYYY-MM-DD).")
    return value


async def missing_window(
    actor: Actor, household_id: str, start: str | None, end: str | None
) -> tuple[str, str]:
    """The days the add-missing tool reads: ``start`` (the household's today when
    omitted) to ``end`` (``MISSING_DEFAULT_DAYS`` days from ``start`` when omitted),
    checked like every missing range."""
    first = (
        await kitchen.household_today(actor, household_id)
        if start is None
        else _check_day("from", start)
    )
    last = (
        shift_day(first, MISSING_DEFAULT_DAYS - 1)
        if end is None
        else _check_day("to", end)
    )
    return check_missing_range(first, last)


async def add_missing_read(
    actor: Actor,
    household_id: str,
    start: str | None,
    end: str | None,
    food_ids: Sequence[str] | None,
    preview: bool,
) -> tuple[str, dict[str, Any]]:
    """``add_missing_to_groceries``: what the recipe meals from ``start`` to ``end``
    still need beyond the kitchen, listed (``preview``) or put on the grocery list
    (source ``plan``, never doubling the list). ``food_ids`` keeps only those
    missing foods. A preview also carries the household's open missing-food marks
    (``notices``), each with the ``dismiss`` fields ``dismiss_notice`` takes."""
    first, last = await missing_window(actor, household_id, start, end)
    zone = await kitchen.household_timezone(actor, household_id)
    # With no ``from`` the window opens on the household's today, so each member's
    # days begin on their own (as the notice reads them); a ``from`` is literal.
    reading = await missing_reading(
        actor,
        household_id,
        first,
        last,
        household_days(zone) if start is None else None,
    )
    # An add works from the whole needs, so a food the list already holds is answered
    # as on the list; a preview lists only what is still missing.
    pool = reading.lines if preview else reading.needs
    chosen = pick_missing_lines(pool, food_ids)
    span = first if first == last else f"{first} to {last}"
    marks: list[dict[str, Any]] = []
    if preview:
        open_marks = await open_plan_notices(
            actor, household_id, profile.today_in_tz(zone), zone
        )
        marks = [notice_to_wire(n) for n in open_marks]
    structured: dict[str, Any] = {
        "from": first,
        "to": last,
        "preview": preview,
        "missing": [
            missing_wire(m) for m in pick_missing_lines(reading.lines, food_ids)
        ],
        "added": [],
        "on_list": [],
        "unknown": [],
        "skipped": [],
        "notices": marks,
    }

    def food_tag(row: Mapping[str, Any]) -> str:
        return id_tag(row["food_id"], "food_id") if row["food_id"] else ""

    if not chosen:
        if reading.reason == "past":
            text = (
                f"Nothing is missing for the recipe meals on {span}. {PAST_DAYS_NOTE}"
            )
        elif not pool:
            text = f"Nothing is missing for the recipe meals on {span}."
        elif food_ids is not None and len(food_ids) == 0:
            text = "No foods were chosen, so nothing was added."
        else:
            text = "None of those foods is missing for the recipe meals, so nothing was added."
        return text, structured
    if preview:

        def missing_text(m: Mapping[str, Any]) -> str:
            amount = (
                js_trim_end(f" {js(m['amount'])} {m['unit'] or ''}")
                if m["amount"] is not None
                else ""
            )
            return (
                f"- {m['display_name']}{amount}"
                f"{' (stock could not be counted)' if m['unknown'] else ''}"
                f"{food_tag(m)}"
            )

        text = f"Missing for the recipe meals on {span}:\n" + "\n".join(
            missing_text(m) for m in structured["missing"]
        )
        return text, structured
    try:
        result = await add_missing_to_groceries(actor, household_id, chosen)
    except kitchen.KitchenInputError as err:
        raise ApiError(Code.invalid_input, err.detail or str(err)) from err
    _structure_added(result, structured)
    added = structured["added"]
    listed = ", ".join(
        f"{a['display_name']}{id_tag(a['line_id'])}{food_tag(a)}"
        f"{id_tag(a['store_id'], 'store_id') if a['store_id'] else ''}"
        for a in added
    )
    parts = [f"Added {len(added)} to the grocery list{f': {listed}' if added else ''}."]
    if structured["on_list"]:
        parts.append(
            "Already on the list: "
            + ", ".join(
                f"{a['display_name']}{id_tag(a['existing_line_id'])}{food_tag(a)}"
                for a in structured["on_list"]
            )
            + "."
        )
    if structured["unknown"]:
        parts.append(
            "Check what you have: "
            + ", ".join(
                f"{a['display_name']}{food_tag(a)}" for a in structured["unknown"]
            )
            + "."
        )
    if structured["skipped"]:
        parts.append(
            "Skipped: "
            + ", ".join(
                f"{a['display_name']} ({a['reason']}){food_tag(a)}"
                for a in structured["skipped"]
            )
            + "."
        )
    return "\n".join(parts), structured


# ======== share links (``domain/sharing.ts``, ``sharing-document.ts``,
# ``sharing-source.ts``, ``sharing-import.ts``, ``sharing-import`` live side)

SHARE_KINDS = ("recipe", "grocery_list")
MIN_SHARE_EXPIRY_DAYS = 1
MAX_SHARE_EXPIRY_DAYS = 365
_DAY_MS = 24 * 60 * 60 * 1000
_SHARE_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}\Z")
SHARE_KIND_LABEL = {"recipe": "recipe", "grocery_list": "grocery list"}


class ShareLinkInputError(ApiError):
    def __init__(self, message: str) -> None:
        super().__init__(Code.invalid_input, message)


@dataclass(frozen=True, slots=True)
class ShareLink:
    id: str
    household_id: str
    kind: str
    target_id: str | None
    created_by: str | None
    created_at: str
    expires_at: str | None
    revoked_at: str | None


def share_link_from_row(row: Mapping[str, Any]) -> ShareLink:
    kind = str(row["kind"])
    if kind not in SHARE_KINDS:
        raise ValueError(f"Unknown share link kind: {kind}")
    return ShareLink(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        kind=kind,
        target_id=None if row["target_id"] is None else str(row["target_id"]),
        created_by=None if row["created_by"] is None else str(row["created_by"]),
        created_at=_iso_text(row["created_at"]),
        expires_at=None if row["expires_at"] is None else _iso_text(row["expires_at"]),
        revoked_at=None if row["revoked_at"] is None else _iso_text(row["revoked_at"]),
    )


def mint_share_token() -> str:
    """32 random bytes as base64url: 43 characters, shown to the member once."""
    return base64.urlsafe_b64encode(secret_bytes(32)).decode("ascii").rstrip("=")


def share_link_url(origin: str, token: str) -> str:
    return f"{origin.rstrip('/')}/s/{token}"


def hash_share_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def share_link_is_live(link: ShareLink, now_ms: float) -> bool:
    if link.revoked_at is not None:
        return False
    if link.expires_at is None:
        return True
    expires = parse_ms(link.expires_at)
    return expires is not None and expires > now_ms


def validate_expires_in_days(value: object) -> int | None:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value != math.floor(value)
        or value < MIN_SHARE_EXPIRY_DAYS
        or value > MAX_SHARE_EXPIRY_DAYS
    ):
        raise ShareLinkInputError(
            f"expires_in_days must be a whole number from {MIN_SHARE_EXPIRY_DAYS} "
            f"to {MAX_SHARE_EXPIRY_DAYS}, or left out for a link that never expires."
        )
    return int(value)


async def create_share_link(
    db: Db,
    *,
    household_id: str,
    kind: str,
    target_id: str | None,
    created_by: str | None,
    expires_in_days: object = None,
) -> tuple[ShareLink, str]:
    """``createShareLink``: validates, mints a token, stores only its hash."""
    if kind not in SHARE_KINDS:
        raise ShareLinkInputError(f"kind must be one of: {', '.join(SHARE_KINDS)}.")
    if kind == "recipe" and target_id is None:
        raise ShareLinkInputError("A recipe link needs a recipe.")
    if kind == "grocery_list" and target_id is not None:
        raise ShareLinkInputError(
            "The grocery list link shares the whole list, so it takes no target."
        )
    if kind == "recipe" and target_id is not None:
        recipe = await db.get_recipe(household_id, target_id)
        if recipe is None:
            raise ShareLinkInputError("That recipe is not in your household.")
        if recipe.verification == "unverified":
            raise ShareLinkInputError(RECIPE_DRAFT_REFUSAL)
    days = validate_expires_in_days(expires_in_days)
    token = mint_share_token()
    expires_at = None if days is None else iso_string(clock.now_ms() + days * _DAY_MS)
    async with db.tx() as tx:
        row = await repo.insert_share_link(
            tx,
            link_id=new_id(),
            household_id=household_id,
            kind=kind,
            target_id=target_id,
            token_hash=hash_share_token(token),
            created_by=created_by,
            expires_at=expires_at,
        )
    return share_link_from_row(row), token


async def list_share_links(db: Db, household_id: str) -> list[ShareLink]:
    async with db.tx() as tx:
        rows = await repo.list_share_links(tx, household_id, iso_string(clock.now_ms()))
    return [share_link_from_row(r) for r in rows]


async def revoke_share_link(
    db: Db, household_id: str, link_id: str
) -> ShareLink | None:
    async with db.tx() as tx:
        row = await repo.revoke_share_link(
            tx, household_id, link_id, iso_string(clock.now_ms())
        )
    return None if row is None else share_link_from_row(row)


async def resolve_share_token(tx: Tx, token: str, now_ms: float) -> ShareLink | None:
    """``resolveShareToken``: unknown, revoked and expired all come back None."""
    if not _SHARE_TOKEN.match(token):
        return None
    row = await repo.find_share_link_by_hash(tx, hash_share_token(token))
    if row is None:
        return None
    link = share_link_from_row(row)
    return link if share_link_is_live(link, now_ms) else None


# ---- what a visitor sees for a link (``shareView`` and ``loadShareView``)

OTHER_STORE_NAME = "Other"


def order_grocery_lines(
    stores: Sequence[kitchen.Store],
    sections: Sequence[kitchen.Section],
    lines: Sequence[kitchen.Line],
) -> list[kitchen.Line]:
    """``orderGroceryLines``: store by store, section by section within a store, a
    line keeping its place in its section; a line in a section its store no longer
    has follows that store's sections, and one whose store is gone goes last."""
    out: list[kitchen.Line] = []
    placed: set[int] = set()

    def put(index: int) -> None:
        out.append(lines[index])
        placed.add(index)

    for store in stores:
        in_store = [i for i, line in enumerate(lines) if line.store_id == store.id]
        for section in (x for x in sections if x.store_id == store.id):
            for i in in_store:
                if lines[i].section_id == section.id:
                    put(i)
        for i in in_store:
            if i not in placed:
                put(i)
    for i in range(len(lines)):
        if i not in placed:
            put(i)
    return out


def recipe_share_view(
    recipe: Recipe, ingredients: Sequence[Ingredient]
) -> dict[str, Any]:
    """``shareView("recipe", …)``: name, portions, steps, tags and the lines in
    their order; nothing about the household."""
    ordered = sorted(ingredients, key=lambda i: i.sort_order)
    return {
        "kind": "recipe",
        "recipe": {
            "name": recipe.name,
            "portions": recipe.yield_portions,
            "instructions": recipe.instructions,
            "tags": list(recipe.tags),
            "ingredients": [
                {
                    "name": i.display_name,
                    "amount": i.quantity.amount if i.quantity else None,
                    "unit": i.quantity.unit if i.quantity else None,
                    "note": i.note,
                }
                for i in ordered
            ],
        },
    }


def grocery_share_view(
    stores: Sequence[kitchen.Store], lines: Sequence[kitchen.Line]
) -> dict[str, Any]:
    """``shareView("grocery_list", …)``: stores in their order (then by name), each
    with its lines in the order given; a line whose store is gone under "Other"."""
    ordered = sorted(
        stores,
        key=functools.cmp_to_key(
            lambda a, b: (a.sort_order - b.sort_order) or locale_compare(a.name, b.name)
        ),
    )
    by_store: dict[str, list[dict[str, Any]]] = {s.id: [] for s in ordered}
    other: list[dict[str, Any]] = []
    for line in lines:
        by_store.get(line.store_id, other).append(
            {
                "name": line.display_name,
                "amount": line.amount,
                "unit": line.unit,
                "checked": line.checked,
            }
        )
    grouped = [
        {"name": s.name, "lines": by_store[s.id]} for s in ordered if by_store[s.id]
    ]
    if other:
        grouped.append({"name": OTHER_STORE_NAME, "lines": other})
    return {"kind": "grocery_list", "list": {"stores": grouped}}


async def share_links_on_for(link: ShareLink) -> bool:
    """``shareLinksEnabledFor``: whether a public link answers. ``mcp-share-links`` is
    judged for the member who made the link, in its household, with their role while
    they are still in it; a link with no creator, or one whose creator has left, is
    judged as its household (no role). A visitor is never the subject."""
    role: str | None = None
    if link.created_by is not None:
        creator = await household.member_of(
            HouseholdActor(link.household_id), link.household_id, link.created_by
        )
        role = None if creator is None else str(creator["role"])
    return await feature_flags.is_enabled("mcp-share-links", link.household_id, role)


async def load_share_view(token: str) -> dict[str, Any] | None:
    """The view a visitor gets for a live link (the ``/s/:token`` page's data), or
    None for every refusal alike: an unknown, malformed, expired or revoked token,
    ``mcp-share-links`` off for the link's household, a recipe that is gone or a
    draft. The object is read as the link's household, so row level security keeps
    a link's ``target_id`` inside it."""
    async with run(SystemActor()) as tx:
        link = await resolve_share_token(tx, token, clock.now_ms())
    if link is None:
        return None
    if not await share_links_on_for(link):
        return None
    actor = HouseholdActor(link.household_id)
    if link.kind == "recipe":
        if link.target_id is None:
            return None
        db = Db(actor)
        recipe = await db.get_recipe(link.household_id, link.target_id)
        if recipe is None or is_draft(recipe):
            return None
        ingredients = await db.list_ingredients(link.household_id, recipe.id)
        return recipe_share_view(recipe, ingredients)
    async with run(actor) as tx:
        stores = await kitchen.list_stores(tx, link.household_id)
        sections = await kitchen.all_sections(tx, stores)
        lines = await kitchen.list_lines(tx, link.household_id)
    return grocery_share_view(stores, order_grocery_lines(stores, sections, lines))


# ---- the portable recipe document (``sharing-document.ts``)

SHARE_DOCUMENT_VERSION = 1
SHARE_DOCUMENT_MAX_BYTES = 256 * 1024
_DOC_NAME = 200
_DOC_INSTRUCTIONS = 20_000
_DOC_TAGS = 20
_DOC_TAG_LENGTH = 40
_DOC_INGREDIENTS = 200
_DOC_FOOD_NAME = 100
_DOC_UNIT = 16
_DOC_QUANTITY = 10_000_000
_DOC_NUTRITION = 1_000_000
_CONTROL_CHARACTER = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_DOC_NUTRIENTS = (
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "saturated_fat_g",
    "alcohol_g",
    "caffeine_mg",
)
_DOC_FACTORS = ("grams_per_ml", "grams_per_each")
_MISSING: Any = object()


class ShareDocumentError(Exception):
    pass


class _DocIssueError(Exception):
    def __init__(self, path: Sequence[str | int], message: str) -> None:
        super().__init__(message)
        self.path = path
        self.message = message


def _zod_received(value: Any) -> str:
    if value is _MISSING:
        return "undefined"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, float) and math.isnan(value):
        return "NaN"
    if isinstance(value, float) and math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _doc_number(
    value: Any,
    path: list[str | int],
    *,
    positive: bool,
    maximum: float,
    nullable: bool,
) -> float | int | None:
    if value is None and nullable:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
    ):
        raise _DocIssueError(
            path, f"Invalid input: expected number, received {_zod_received(value)}"
        )
    if positive and not value > 0:
        raise _DocIssueError(path, "Too small: expected number to be >0")
    if not positive and value < 0:
        raise _DocIssueError(path, "Too small: expected number to be >=0")
    if value > maximum:
        raise _DocIssueError(path, f"Too big: expected number to be <={js(maximum)}")
    return value


def _doc_text(
    value: Any,
    path: list[str | int],
    *,
    minimum: int | None,
    maximum: int,
    trim: bool,
    nullable: bool = False,
) -> str | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str):
        raise _DocIssueError(
            path, f"Invalid input: expected string, received {_zod_received(value)}"
        )
    text = js_trim(value) if trim else value
    if minimum is not None and len(text) < minimum:
        raise _DocIssueError(
            path, f"Too small: expected string to have >={minimum} characters"
        )
    if len(text) > maximum:
        raise _DocIssueError(
            path, f"Too big: expected string to have <={maximum} characters"
        )
    if _CONTROL_CHARACTER.search(text):
        raise _DocIssueError(path, "must not contain control characters")
    return text


def _doc_object(value: Any, path: list[str | int]) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise _DocIssueError(
            path, f"Invalid input: expected object, received {_zod_received(value)}"
        )
    return cast("Mapping[str, Any]", value)


def _doc_array(value: Any, path: list[str | int]) -> list[Any]:
    if not isinstance(value, list):
        raise _DocIssueError(
            path, f"Invalid input: expected array, received {_zod_received(value)}"
        )
    return cast("list[Any]", value)


# What a food block may say beside its numbers: that they were not the sender's own
# typed ones (``own_numbers: false``) and that its numbers are one quick log's
# (``quick_logged: true``). Both optional; an older Foodable ignores them.
_DOC_FOOD_FLAGS = ("own_numbers", "quick_logged")


def _doc_food(value: Any, path: list[str | int]) -> dict[str, Any]:
    raw = _doc_object(value, path)
    out: dict[str, Any] = {}
    for key in _DOC_NUTRIENTS:
        out[key] = _doc_number(
            raw.get(key, _MISSING),
            [*path, key],
            positive=False,
            maximum=_DOC_NUTRITION,
            nullable=True,
        )
    for key in _DOC_FACTORS:
        out[key] = _doc_number(
            raw.get(key, _MISSING),
            [*path, key],
            positive=True,
            maximum=_DOC_NUTRITION,
            nullable=True,
        )
    if "nutrition_basis" in raw:
        basis = raw["nutrition_basis"]
        if not isinstance(basis, str) or basis not in ("100g", "100ml"):
            raise _DocIssueError(
                [*path, "nutrition_basis"],
                'Invalid option: expected one of "100g"|"100ml"',
            )
        out["nutrition_basis"] = basis
    for key in _DOC_FOOD_FLAGS:
        if key in raw:
            flag = raw[key]
            if not isinstance(flag, bool):
                raise _DocIssueError(
                    [*path, key],
                    f"Invalid input: expected boolean, received {_zod_received(flag)}",
                )
            out[key] = flag
    return out


def _doc_ingredient(value: Any, path: list[str | int]) -> dict[str, Any]:
    raw = _doc_object(value, path)
    name = _doc_text(
        raw.get("food_name", _MISSING),
        [*path, "food_name"],
        minimum=1,
        maximum=_DOC_FOOD_NAME,
        trim=True,
    )
    amount = _doc_number(
        raw.get("amount", _MISSING),
        [*path, "amount"],
        positive=True,
        maximum=_DOC_QUANTITY,
        nullable=True,
    )
    unit = _doc_text(
        raw.get("unit", _MISSING),
        [*path, "unit"],
        minimum=1,
        maximum=_DOC_UNIT,
        trim=True,
        nullable=True,
    )
    food = _doc_food(raw.get("food", _MISSING), [*path, "food"])
    if amount is not None and unit is None:
        raise _DocIssueError([*path, "unit"], "unit is required when amount is given")
    if unit is not None and amount is None:
        raise _DocIssueError([*path, "amount"], "amount is required when unit is given")
    return {"food_name": name, "amount": amount, "unit": unit, "food": food}


def _doc_schema(value: Mapping[str, Any]) -> dict[str, Any]:
    if value.get("version", _MISSING) != SHARE_DOCUMENT_VERSION or isinstance(
        value.get("version"), bool
    ):
        raise _DocIssueError(
            ["version"], f"Invalid input: expected {SHARE_DOCUMENT_VERSION}"
        )
    name = _doc_text(
        value.get("name", _MISSING), ["name"], minimum=1, maximum=_DOC_NAME, trim=True
    )
    portions = _doc_number(
        value.get("portions", _MISSING),
        ["portions"],
        positive=True,
        maximum=_DOC_QUANTITY,
        nullable=False,
    )
    instructions = _doc_text(
        value.get("instructions", _MISSING),
        ["instructions"],
        minimum=None,
        maximum=_DOC_INSTRUCTIONS,
        trim=False,
        nullable=True,
    )
    raw_tags = _doc_array(value.get("tags", _MISSING), ["tags"])
    tags = [
        _doc_text(t, ["tags", i], minimum=1, maximum=_DOC_TAG_LENGTH, trim=False)
        for i, t in enumerate(raw_tags)
    ]
    if len(raw_tags) > _DOC_TAGS:
        raise _DocIssueError(
            ["tags"], f"Too big: expected array to have <={_DOC_TAGS} items"
        )
    raw_ingredients = _doc_array(value.get("ingredients", _MISSING), ["ingredients"])
    ingredients = [
        _doc_ingredient(item, ["ingredients", i])
        for i, item in enumerate(raw_ingredients)
    ]
    if len(raw_ingredients) > _DOC_INGREDIENTS:
        raise _DocIssueError(
            ["ingredients"],
            f"Too big: expected array to have <={_DOC_INGREDIENTS} items",
        )
    return {
        "version": SHARE_DOCUMENT_VERSION,
        "name": name,
        "portions": portions,
        "instructions": instructions,
        "tags": tags,
        "ingredients": ingredients,
    }


def validate_share_document(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ShareDocumentError("The shared recipe is not a JSON object.")
    doc = cast("Mapping[str, Any]", value)
    version = doc.get("version", _MISSING)
    if version is _MISSING:
        raise ShareDocumentError(
            "The shared recipe has no version; this deploy reads version "
            f"{SHARE_DOCUMENT_VERSION}."
        )
    if isinstance(version, bool) or version != SHARE_DOCUMENT_VERSION:
        raise ShareDocumentError(
            f"The shared recipe is version {json_stringify(version)}; this deploy reads "
            f"version {SHARE_DOCUMENT_VERSION}."
        )
    try:
        return _doc_schema(doc)
    except _DocIssueError as issue:
        where = ".".join(str(p) for p in issue.path)
        described = f"{where}: {issue.message}" if where else issue.message
        raise ShareDocumentError(
            f"The shared recipe is not valid. {described}"
        ) from None


def _no_constants(name: str) -> Any:
    raise ValueError(name)


def js_json_parse(text: str) -> Any:
    """``JSON.parse``: no ``NaN``/``Infinity`` literals, which Python's json takes."""
    return json.loads(text, parse_constant=_no_constants)


def parse_share_document(text: str) -> dict[str, Any]:
    if len(text.encode("utf-8", "surrogatepass")) > SHARE_DOCUMENT_MAX_BYTES:
        raise ShareDocumentError(
            "The shared recipe is too large (the limit is "
            f"{SHARE_DOCUMENT_MAX_BYTES // 1024} KB)."
        )
    try:
        value = js_json_parse(text)
    except ValueError:
        raise ShareDocumentError("The shared recipe is not valid JSON.") from None
    return validate_share_document(value)


_NO_FOOD: dict[str, Any] = {key: None for key in (*_DOC_NUTRIENTS, *_DOC_FACTORS)}
_CONTROL_CHARACTERS = re.compile(_CONTROL_CHARACTER.pattern)


def _plain(value: str) -> str:
    """Recipe text without the stray control characters pasted text carries (the
    parser refuses them); tab, newline and carriage return stay."""
    return _CONTROL_CHARACTERS.sub("", value)


def _food_block(food: Food, effective: EffectiveFood | None = None) -> dict[str, Any]:
    """Field by field, so a new food column never reaches a document by accident;
    ``nutrition_basis`` only for a per-100 ml food. A food is written as
    ``effective_food`` reads it (``effective``): the numbers and basis it really has,
    from its usual product, its own typed numbers or a fallback, and the conversion
    factors in its order, so a shared recipe and the sender's own totals agree.
    ``own_numbers: false`` says the receiver must not take the numbers for typed ones:
    a usual product or a fallback supplied them, or they are Open Food Facts' own on
    the row itself. Numbers typed on a food or a product (one to four macros) are
    shared as typed, with no key, and a food with no numbers says nothing.
    ``quick_logged: true`` keeps a quick log's mark, only where the numbers are the
    food's own (a usual product or a fallback supplying them are not a quick log's
    one serving). Its ``grams_per_each`` is a weight somebody typed: the receiver's food
    reads it only once its mark is gone. Without ``effective`` the food's own row is
    written, with neither ``own_numbers`` nor anything about where it came from."""
    nums = effective.food if effective is not None else food
    block: dict[str, Any] = {
        "calories": nums.calories,
        "protein_g": nums.protein_g,
        "carbs_g": nums.carbs_g,
        "fat_g": nums.fat_g,
        "fiber_g": nums.fiber_g,
        "sugar_g": nums.sugar_g,
        "saturated_fat_g": nums.saturated_fat_g,
        "alcohol_g": nums.alcohol_g,
        "caffeine_mg": nums.caffeine_mg,
        "grams_per_ml": nums.grams_per_ml,
        "grams_per_each": nums.grams_per_each,
    }
    if nums.nutrition_basis == "100ml":
        block["nutrition_basis"] = "100ml"
    borrowed = effective is not None and (
        effective.source in ("usual", "fallback")
        or nums.nutrition_source == "openfoodfacts"
    )
    if borrowed and foods.has_any_nutrient(nums):
        block["own_numbers"] = False
    its_own = effective is None or effective.source in ("own", "custom")
    if food.quick_logged and its_own:
        block["quick_logged"] = True
    return block


def _js_stringify(value: Any) -> str:
    """``JSON.stringify`` of document data, numbers spelled as JS spells them (the
    byte cap counts that text)."""
    if isinstance(value, dict):
        items = cast("dict[str, Any]", value).items()
        return (
            "{"
            + ",".join(f"{json_stringify(k)}:{_js_stringify(v)}" for k, v in items)
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(_js_stringify(v) for v in cast("list[Any]", value)) + "]"
    if isinstance(value, int | float) and not isinstance(value, bool):
        return number_to_string(float(value))
    return json_stringify(value)


def recipe_share_document(
    recipe: Recipe,
    ingredients: Sequence[Ingredient],
    foods_by_id: Mapping[str, Food],
    *,
    effective: Mapping[str, EffectiveFood] | None = None,
    max_bytes: int = SHARE_DOCUMENT_MAX_BYTES,
) -> dict[str, Any] | None:
    """``recipeShareDocument``: the portable document for a recipe, or None when it
    is outside the document's bounds or would serialise past ``max_bytes``. A known
    food is shared under its own name with the nutrition ``effective`` says it reads
    (its usual product's, the numbers typed on it, its stored fallback's or Open Food
    Facts'), with ``_food_block``'s marks for numbers that were not its own typed
    ones and for a quick log; without ``effective`` its own row's. An ingredient with
    no food, or one ``foods_by_id`` lacks, is shared under its own name with none."""
    lines: list[dict[str, Any]] = []
    for ingredient in sorted(ingredients, key=lambda i: i.sort_order):
        food = (
            None if ingredient.food_id is None else foods_by_id.get(ingredient.food_id)
        )
        quantity = ingredient.quantity
        lines.append(
            {
                "food_name": js_trim(
                    _plain(food.name if food else ingredient.display_name)
                ),
                "amount": None if quantity is None else quantity.amount,
                "unit": None if quantity is None else _plain(quantity.unit),
                "food": _food_block(
                    food, None if effective is None else effective.get(food.id)
                )
                if food
                else dict(_NO_FOOD),
            }
        )
    candidate = {
        "version": SHARE_DOCUMENT_VERSION,
        "name": js_trim(_plain(recipe.name)),
        "portions": recipe.yield_portions,
        "instructions": None
        if recipe.instructions is None
        else _plain(recipe.instructions),
        "tags": [tag for tag in map(_plain, recipe.tags) if tag != ""],
        "ingredients": lines,
    }
    try:
        document = _doc_schema(candidate)
    except _DocIssueError:
        return None
    size = len(_js_stringify(document).encode("utf-8", "surrogatepass"))
    return None if size > max_bytes else document


async def load_share_document(token: str) -> dict[str, Any] | None:
    """The portable recipe document a live recipe link serves (``/s/:token.json``),
    or None for every refusal alike: what ``load_share_view`` refuses, a grocery-list
    link, and a recipe outside the document's bounds. The recipe, its ingredients
    and their foods are read as the link's household."""
    async with run(SystemActor()) as tx:
        link = await resolve_share_token(tx, token, clock.now_ms())
    if link is None or link.kind != "recipe" or link.target_id is None:
        return None
    if not await share_links_on_for(link):
        return None
    actor = HouseholdActor(link.household_id)
    db = Db(actor)
    recipe = await db.get_recipe(link.household_id, link.target_id)
    if recipe is None or is_draft(recipe):
        return None
    ingredients = await db.list_ingredients(link.household_id, recipe.id)
    ids = [i.food_id for i in ingredients if i.food_id]
    found: dict[str, Food] = {}
    resolved: dict[str, EffectiveFood] = {}
    if ids:
        async with run(actor) as tx:
            store = FoodsStore(tx)
            found = await foods.foods_by_ids(store, link.household_id, ids)
            resolved = await foods.effective_foods_by_ids(store, link.household_id, ids)
    return recipe_share_document(recipe, ingredients, found, effective=resolved)


# ---- what a pasted string may be fetched from (``sharing-source.ts``)

SHARED_RECIPE_ERROR_CODES = (
    "not_share_link",
    "not_found",
    "unreachable",
    "too_large",
    "not_recipe",
    "unsupported_version",
)
_SHARE_PAGE_PATH = re.compile(r"^/s/([A-Za-z0-9_-]{43})(?:\.json)?\Z")
_SHARE_JSON_PATH = re.compile(r"^/s/[A-Za-z0-9_-]{43}\.json\Z")
_NOT_A_SHARE_LINK = (
    "That isn't a Foodable share link. Paste a link that looks like "
    "https://…/s/… or the recipe's JSON."
)
SHARE_FETCH_TIMEOUT_MS = 10_000
_LINK_PAUSED = "Reading links is paused. Paste the recipe's JSON instead of its link."


class SharedRecipeImportError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def is_shared_recipe_json_url(url: whatwg_url.Url) -> bool:
    return (
        url.scheme == "https"
        and safe_fetch.url_allowed_for_fetch(url)
        and bool(_SHARE_JSON_PATH.match(url.pathname))
    )


def looks_like_shared_recipe_link(raw: str) -> bool:
    parsed = whatwg_url.parse(js_trim(raw))
    return parsed is not None and bool(_SHARE_PAGE_PATH.match(parsed.pathname))


def parse_shared_recipe_input(raw: str) -> tuple[Literal["url", "document"], str]:
    """``parseSharedRecipeInput``: ("document", text) or ("url", the one address
    that gets fetched). Raises ``SharedRecipeImportError`` before any network."""
    text = raw.removeprefix("﻿")
    trimmed = js_trim(text)
    if trimmed == "":
        raise SharedRecipeImportError(
            "not_share_link", "Paste a share link or the recipe's JSON."
        )
    if trimmed.startswith("{"):
        return "document", raw
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", trimmed) is None:
        raise SharedRecipeImportError("not_share_link", _NOT_A_SHARE_LINK)
    scheme = trimmed.split(":", 1)[0].lower()
    parsed = whatwg_url.parse(trimmed)
    # ``new URL`` reads any scheme; an http link it cannot read is not a link.
    if scheme == "http" and parsed is None:
        raise SharedRecipeImportError("not_share_link", _NOT_A_SHARE_LINK)
    if scheme != "https":
        raise SharedRecipeImportError(
            "not_share_link", "Share links start with https://. Paste the whole link."
        )
    if parsed is None:
        raise SharedRecipeImportError("not_share_link", _NOT_A_SHARE_LINK)
    if not safe_fetch.url_allowed_for_fetch(parsed):
        raise SharedRecipeImportError(
            "not_share_link", "Foodable can't import from that address."
        )
    match = _SHARE_PAGE_PATH.match(parsed.pathname)
    if match is None:
        raise SharedRecipeImportError("not_share_link", _NOT_A_SHARE_LINK)
    port = "" if parsed.port is None else f":{parsed.port}"
    return "url", f"https://{parsed.host}{port}/s/{match.group(1)}.json"


def _share_fetch_failure(reason: str) -> SharedRecipeImportError:
    if reason in ("invalid_link", "blocked_address", "host_not_allowed"):
        return SharedRecipeImportError(
            "not_share_link",
            "That link's address isn't one Foodable will import from. Paste the "
            "share link as it was given to you.",
        )
    if reason == "too_many_redirects":
        return SharedRecipeImportError(
            "unreachable",
            "That link redirected too many times. Paste the share link as it was "
            "given to you.",
        )
    if reason == "not_found":
        return SharedRecipeImportError(
            "not_found",
            "That share link doesn't work any more. It may have been revoked or "
            "expired, or it isn't a recipe link.",
        )
    if reason == "too_large":
        return SharedRecipeImportError(
            "too_large",
            "That recipe is too large to import (the limit is "
            f"{SHARE_DOCUMENT_MAX_BYTES // 1024} KB).",
        )
    if reason == "bad_content_type":
        return SharedRecipeImportError(
            "not_recipe", "That link didn't return a recipe document."
        )
    if reason == "timeout":
        return SharedRecipeImportError(
            "unreachable",
            "The other Foodable didn't answer within "
            f"{SHARE_FETCH_TIMEOUT_MS // 1000} seconds. Try again in a moment.",
        )
    return SharedRecipeImportError(
        "unreachable",
        "Couldn't reach the other Foodable. Check the link and try again in a moment.",
    )


def _share_document_failure(
    text: str, err: ShareDocumentError
) -> SharedRecipeImportError:
    message = str(err)
    if len(text.encode("utf-8", "surrogatepass")) > SHARE_DOCUMENT_MAX_BYTES:
        return SharedRecipeImportError("too_large", message)
    try:
        value = js_json_parse(text)
    except ValueError:
        value = None
    if isinstance(value, dict):
        version = cast("Mapping[str, Any]", value).get("version", _MISSING)
        if version is not _MISSING and (
            isinstance(version, bool) or version != SHARE_DOCUMENT_VERSION
        ):
            return SharedRecipeImportError("unsupported_version", message)
    return SharedRecipeImportError(
        "not_recipe", f"That isn't a Foodable recipe. {message}"
    )


async def read_shared_recipe(
    raw: str, fetcher: safe_fetch.SafeFetcher | None
) -> dict[str, Any]:
    """``readSharedRecipe``: the validated document a paste names."""
    kind, value = parse_shared_recipe_input(raw)
    if kind == "document":
        text = value
    else:
        if fetcher is None:
            raise RuntimeError("A pasted recipe document is not fetched.")
        outcome = await fetcher.fetch_page(
            value,
            accept=["application/json"],
            check_robots=False,
            max_bytes=SHARE_DOCUMENT_MAX_BYTES,
            timeout_s=SHARE_FETCH_TIMEOUT_MS / 1000,
            redirect_allowed=is_shared_recipe_json_url,
        )
        if isinstance(outcome, safe_fetch.FetchFailed):
            raise _share_fetch_failure(outcome.reason)
        text = outcome.body
    try:
        return parse_share_document(text)
    except ShareDocumentError as err:
        raise _share_document_failure(text, err) from None


# ---- importing a shared recipe (``sharing-import.ts``)


def unique_recipe_name(name: str, existing: Sequence[str]) -> str:
    taken = {foods.normalize_food_name(n) for n in existing}
    if foods.normalize_food_name(name) not in taken:
        return name
    n = 2
    while True:
        suffix = f" ({n})"
        base = (
            js_trim_end(js_slice(name, 0, _DOC_NAME - js_length(suffix)))
            if js_length(name) + js_length(suffix) > _DOC_NAME
            else name
        )
        candidate = f"{base}{suffix}"
        if foods.normalize_food_name(candidate) not in taken:
            return candidate
        n += 1


@dataclass(frozen=True, slots=True)
class SharedImportLine:
    name: str
    food_id: str
    status: Literal["matched", "created"]


@dataclass(frozen=True, slots=True)
class SharedImportResult:
    recipe: Recipe
    ingredients: list[SharedImportLine]
    matched: int
    created: int
    renamed_from: str | None
    # What a draft still needs before it can be saved (empty for a saved recipe).
    problems: tuple[Problem, ...] = ()


def _has_shipped_nutrition(food: Mapping[str, Any]) -> bool:
    return any(food.get(key) is not None for key in _DOC_NUTRIENTS)


# A shared import's line plan (amount, unit, matched or made food) and a food it
# makes (identity key, name, nutrition).
type _SharedPlanned = tuple[float | None, str | None, tuple[str, str, str]]
type _SharedNewFood = tuple[str, str, Mapping[str, Any]]


async def _insert_import_food(
    store: FoodsStore, food: Food, pick: foods.Fallback
) -> Food:
    """A shared import's new food, made holding the product chosen for it before it
    was written. Another import of the same name waits on the name lock and matches
    it, but a one-food write by name (an ingredient add) can commit the same name in
    between: the import is then refused as a lost race ("Try again", nothing saved),
    and the retry matches that food."""
    try:
        return await foods.insert_food(store, food, pick=pick)
    except DatabaseError as err:
        if foods.is_name_taken(err):
            raise ApiError(Code.conflict, CONCURRENT_CHANGE) from err
        raise


async def _line_foods_short(
    store: FoodsStore, household_id: str, food_ids: Sequence[str]
) -> bool:
    """Whether, with ``strict-macros`` on, any of these foods (a measured line's) reads
    fewer than four macros: the same answer as the flag's write check."""
    if not food_ids or not await foods.strict_macros_on(household_id):
        return False
    named = await foods.effective_foods_by_ids(store, household_id, food_ids)
    return any(
        eff.food.kind != "supply" and foods.short_food_of(eff) is not None
        for eff in named.values()
    )


async def import_shared_document(
    tx: Tx, household_id: str, creator_id: str, doc: Mapping[str, Any]
) -> SharedImportResult:
    """``importSharedRecipe``: plan and write in the caller's transaction."""
    store = FoodsStore(tx)
    db = Db(None, tx)
    plurals = await store.plurals_same_food(household_id)

    def identity(name: str) -> str:
        key = (
            foods.plural_free_food_key(name) if plurals else foods.loose_food_key(name)
        )
        return key or foods.normalize_food_name(name)

    async def match() -> tuple[list[_SharedPlanned], list[_SharedNewFood]]:
        keys: set[str] = set()
        new_foods: list[_SharedNewFood] = []
        planned: list[_SharedPlanned] = []
        for line in doc["ingredients"]:
            found = await foods.find_manual_food(
                store, household_id, "food", line["food_name"]
            )
            if found is not None:
                planned.append(
                    (line["amount"], line["unit"], ("matched", found.id, found.name))
                )
                continue
            key = identity(line["food_name"])
            if key not in keys:
                keys.add(key)
                new_foods.append((key, line["food_name"], dict(line["food"])))
            planned.append((line["amount"], line["unit"], ("create", key, "")))
        return planned, new_foods

    await hold_import_names(
        tx, household_id, (line["food_name"] for line in doc["ingredients"])
    )
    # The matched foods held (key share) and matched again, so a merge or delete
    # of one meanwhile is waited for and the line follows it (hold_resolved_foods).
    planned, new_foods = await hold_resolved_foods(
        tx,
        household_id,
        match,
        lambda got: (ref for _, _, (kind, ref, _) in got[0] if kind == "matched"),
    )
    saved = await db.list_recipes(household_id, "verified")
    drafts = await db.list_recipes(household_id, "unverified")
    name = unique_recipe_name(doc["name"], [r.name for r in [*saved, *drafts]])
    renamed_from = None if name == doc["name"] else doc["name"]

    built: list[tuple[str, Food]] = []
    for key, food_name, n in new_foods:
        shipped = _has_shipped_nutrition(n)
        borrowed = shipped and not n.get("own_numbers", True)
        built.append(
            (
                key,
                foods.new_food(
                    household_id,
                    "food",
                    food_name,
                    calories=n["calories"],
                    protein_g=n["protein_g"],
                    carbs_g=n["carbs_g"],
                    fat_g=n["fat_g"],
                    fiber_g=n["fiber_g"],
                    sugar_g=n["sugar_g"],
                    saturated_fat_g=n["saturated_fat_g"],
                    alcohol_g=n["alcohol_g"],
                    caffeine_mg=n["caffeine_mg"],
                    # Borrowed numbers keep the basis they have (per 100 g when the
                    # document names none), so no later scan takes them for Open Food
                    # Facts' own and relabels them; typed ones keep none, as they did.
                    nutrition_basis=(
                        n.get("nutrition_basis") or ("100g" if borrowed else None)
                        if shipped
                        else None
                    ),
                    grams_per_ml=n["grams_per_ml"],
                    grams_per_each=n["grams_per_each"],
                    # Numbers the sender typed are typed here too. Numbers its food only
                    # read (a usual product, a fallback, Open Food Facts) arrive as
                    # ``openfoodfacts`` with no code of its own: never custom, so a
                    # product bought later comes before them.
                    nutrition_source=(
                        None
                        if not shipped
                        else "openfoodfacts"
                        if borrowed
                        else "manual"
                    ),
                    quick_logged=n.get("quick_logged", False),
                    created_by=creator_id,
                ),
            )
        )
    # Each new food that has no numbers of its own to keep is matched to the copy
    # before any is written, by the function a recipe import's lines are (the ones
    # with typed numbers read what was typed and always win).
    picks = await foods.pick_for_new_foods(store, household_id, [f for _, f in built])
    created: dict[str, tuple[str, str]] = {}
    for key, candidate in built:
        food = await _insert_import_food(
            store, candidate, picks.get(candidate.id, foods.Fallback())
        )
        created[key] = (food.id, food.name)

    line_food_ids: list[str] = []
    for _, _, (kind, ref, _) in planned:
        line_food_ids.append(ref if kind == "matched" else created[ref][0])
    # With ``strict-macros`` on, a measured line whose food still has no numbers
    # makes a draft (seven days, like any import) for the check to name, instead of
    # a saved recipe nobody could have checked.
    draft = await _line_foods_short(
        store,
        household_id,
        [
            food_id
            for (amount, unit, _), food_id in zip(planned, line_food_ids, strict=True)
            if amount is not None and unit is not None
        ],
    )
    recipe = await create_recipe(
        db,
        household_id=household_id,
        creator_id=creator_id,
        name=name,
        yield_portions=doc["portions"],
        instructions=doc["instructions"],
        tags=doc["tags"],
        verification="unverified" if draft else "verified",
        draft_expires_at=draft_expiry_from(clock.now_ms()) if draft else None,
    )
    lines: list[SharedImportLine] = []
    problems: list[Problem] = []
    for index, (amount, unit, target) in enumerate(planned):
        kind, ref, food_name = target
        if kind == "matched":
            food_id, display, status = ref, food_name, "matched"
        else:
            made = created.get(ref)
            if made is None:
                raise RuntimeError(f'The import plan has no food for "{ref}".')
            food_id, display = made
            status = "created"
        quantity = (
            Quantity(float(amount), unit)
            if amount is not None and unit is not None
            else None
        )
        await db.insert_ingredient(
            Ingredient(
                id=new_id(),
                household_id=household_id,
                recipe_id=recipe.id,
                display_name=display,
                quantity=quantity,
                food_id=food_id,
                sort_order=index,
                note="to taste" if quantity is None else None,
            )
        )
        lines.append(SharedImportLine(display, food_id, status))
    if draft:
        # A share carries no source of its own, so the draft has no import row:
        # what it shows is the check's answer when it is read, as for any draft.
        problems = await verify_loaded_recipe(
            db,
            household_id,
            recipe,
            await db.list_ingredients(household_id, recipe.id),
            None,
        )
    return SharedImportResult(
        recipe=recipe,
        ingredients=lines,
        matched=sum(1 for line in lines if line.status == "matched"),
        created=sum(1 for line in lines if line.status == "created"),
        renamed_from=renamed_from,
        problems=tuple(problems),
    )


async def import_shared_recipe_for_household(
    actor: Actor, household_id: str, creator_id: str, raw: str
) -> SharedImportResult:
    """``importSharedRecipeForHousehold``: the link reader kill switch, the safe
    fetcher, and one import per household at a time."""
    kind, _ = parse_shared_recipe_input(raw)
    if kind == "url" and not await feature_flags.is_enabled(
        "recipe-link-reader", household_id
    ):
        raise SharedRecipeImportError("unreachable", _LINK_PAUSED)
    fetcher = shared_recipe_fetcher() if kind == "url" else None
    doc = await read_shared_recipe(raw, fetcher)
    async with run(actor) as tx:
        await advisory_xact_lock(tx, f"shared-recipe-import:{household_id}")
        return await import_shared_document(tx, household_id, creator_id, doc)


_shared_recipe_fetcher_for_tests: safe_fetch.SafeFetcher | None = None


def set_shared_recipe_fetcher_for_tests(fetcher: safe_fetch.SafeFetcher | None) -> None:
    global _shared_recipe_fetcher_for_tests
    _shared_recipe_fetcher_for_tests = fetcher


def shared_recipe_fetcher() -> safe_fetch.SafeFetcher:
    return _shared_recipe_fetcher_for_tests or safe_fetch.shared_fetcher()


def _is_unique_violation(err: BaseException) -> bool:
    current: BaseException | None = err
    for _ in range(4):
        if current is None:
            return False
        if isinstance(current, pg_errors.UniqueViolation):
            return True
        current = current.__cause__
    return False


def shared_import_failure(err: BaseException) -> tuple[str, str] | None:
    """``sharedImportFailure``: (code, message), or None for an error that is not
    the person's to fix."""
    if isinstance(err, SharedRecipeImportError):
        return err.code, err.message
    if isinstance(err, RecipeInputError | foods.FoodsInputError):
        return "not_recipe", f"That recipe couldn't be imported. {err}"
    if _is_unique_violation(err):
        return (
            "not_recipe",
            "Your foods changed while that recipe was being imported. Try again.",
        )
    return None


# ======== which recipe uses each expiring item (``domain/suggestions.ts``)


@dataclass(frozen=True, slots=True)
class _SuggestionRow:
    recipe: Recipe
    ingredients: list[Ingredient]
    macros: dict[str, Any]


def _dated_items(expiring: Sequence[kitchen.Item]) -> list[kitchen.Item]:
    """Expiring items with a date, soonest first, ties by name then id."""

    def cmp(a: kitchen.Item, b: kitchen.Item) -> int:
        return (
            locale_compare(a.expires_on or "", b.expires_on or "")
            or locale_compare(a.display_name, b.display_name)
            or locale_compare(a.id, b.id)
        )

    return sorted((i for i in expiring if i.expires_on), key=functools.cmp_to_key(cmp))


def _used_items(
    row: _SuggestionRow, items: Sequence[kitchen.Item], catalog: Catalog
) -> list[kitchen.Item]:
    return [
        item
        for item in items
        if any(_same_family(i.food_id, item.food_id, catalog) for i in row.ingredients)
    ]


def _one_per_food(
    items: Sequence[kitchen.Item], catalog: Catalog
) -> list[kitchen.Item]:
    seen: set[str] = set()
    out: list[kitchen.Item] = []
    for item in items:
        key = (
            f"food:{family_id_of(item.food_id, catalog)}"
            if item.food_id
            else f"item:{item.id}"
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


@dataclass(frozen=True, slots=True)
class _Use:
    item: kitchen.Item
    recipes: list[_SuggestionRow]


def recipes_using_expiring(
    rows: Sequence[_SuggestionRow],
    stock: Sequence[kitchen.Item],
    expiring: Sequence[kitchen.Item],
    catalog: Mapping[str, EffectiveFood],
) -> list[_Use]:
    """``recipesUsingExpiring``: per expiring item, the cookable recipes that use it,
    complete macros first, then the most expiring foods used, then by name."""
    items = _dated_items(expiring)
    cookable: list[tuple[_SuggestionRow, set[str], int]] = []
    for row in rows:
        if not recipe_can_make_now(row.recipe, row.ingredients, stock, catalog):
            continue
        used = _used_items(row, items, catalog)
        cookable.append((row, {i.id for i in used}, len(_one_per_food(used, catalog))))

    def cmp(
        a: tuple[_SuggestionRow, set[str], int], b: tuple[_SuggestionRow, set[str], int]
    ) -> int:
        a_done, b_done = not a[0].macros["incomplete"], not b[0].macros["incomplete"]
        if a_done != b_done:
            return -1 if a_done else 1
        if a[2] != b[2]:
            return b[2] - a[2]
        return locale_compare(a[0].recipe.name, b[0].recipe.name) or locale_compare(
            a[0].recipe.id, b[0].recipe.id
        )

    return [
        _Use(
            item,
            [
                c[0]
                for c in sorted(
                    (c for c in cookable if item.id in c[1]),
                    key=functools.cmp_to_key(cmp),
                )
            ],
        )
        for item in items
    ]


async def use_soon_for_kitchen(
    actor: Actor,
    household_id: str,
    items: Sequence[kitchen.Item],
    expiring: Sequence[kitchen.Item],
) -> kitchen.UseSoon:
    """``useSoonFromPrefetch`` for ``list_expiring``: the recipe each expiring item
    could go into, and the one cookable recipe that uses two or more of them."""
    if not expiring:
        return kitchen.UseSoon({}, None)
    db = Db(actor)
    recipes = await db.list_recipes(household_id)
    all_ingredients = await db.list_household_ingredients(household_id)
    async with run(actor) as tx:
        catalog = await foods.effective_foods_by_ids(
            FoodsStore(tx), household_id, [i.food_id for i in all_ingredients]
        )
    by_recipe: dict[str, list[Ingredient]] = {}
    for ingredient in all_ingredients:
        by_recipe.setdefault(ingredient.recipe_id, []).append(ingredient)
    rows = [
        _SuggestionRow(
            recipe,
            by_recipe.get(recipe.id, []),
            macros_for_person(
                by_recipe.get(recipe.id, []), recipe.yield_portions, 1, catalog
            ),
        )
        for recipe in recipes
    ]
    uses = recipes_using_expiring(rows, items, expiring, catalog)
    counts: dict[str, int] = {}
    for use in uses:
        for row in use.recipes:
            counts[row.recipe.id] = counts.get(row.recipe.id, 0) + 1
    best: tuple[_SuggestionRow, int] | None = None
    for use in uses:
        for row in use.recipes:
            count = counts.get(row.recipe.id, 0)
            if count >= 2 and (best is None or count > best[1]):
                best = (row, count)
    recipe_for: dict[str, Any] = {
        use.item.id: (
            {"id": use.recipes[0].recipe.id, "name": use.recipes[0].recipe.name}
            if use.recipes
            else None
        )
        for use in uses
    }
    featured: dict[str, Any] | None = None
    if best is not None:
        row, count = best
        known = not row.macros["incomplete"]
        featured = {
            "id": row.recipe.id,
            "name": row.recipe.name,
            "uses": count,
            "minutes": recipe_total_minutes(row.recipe),
            "calories": row.macros["calories"] if known else None,
            "protein_g": row.macros["protein_g"] if known else None,
            "carbs_g": row.macros["carbs_g"] if known else None,
            "fat_g": row.macros["fat_g"] if known else None,
        }
    return kitchen.UseSoon(recipe_for, featured)


async def saved_ingredient_names(tx: Tx, household_id: str) -> list[str]:
    """The saved recipes' ingredient names (the recipe half of foods'
    ``householdFoodNames``), in the caller's transaction."""
    return await repo.saved_ingredient_names(tx, household_id)


# ---------------------------------------------------------------------------
# Ingredient lines and recipe text (``ingredient-lines.ts``, ``recipe-text.ts``).
#
# Each pattern is the TS one with JS's meaning spelled out: ``\s`` is JS's
# whitespace set, ``\d``, ``\w`` and ``\b`` are ASCII outside the ``u`` flag, ``$`` is
# the end of the text and ``.`` stops at a line terminator.

_WS = JS_WS_BODY
_DOT = "[^\n\r\u2028\u2029]"
_ASCII_I = re.I | re.A


@dataclass(frozen=True)
class ParsedQuantity:
    amount: float
    unit: str


@dataclass(frozen=True)
class ParsedIngredient:
    line: str
    name: str
    quantity: ParsedQuantity | None
    note: str | None
    section: str | None


def parsed_line_read(item: ParsedIngredient) -> LineRead:
    """What a page's line was read as: its name and note, and the amount and unit
    when it had them."""
    quantity = item.quantity
    return LineRead(
        name=item.name,
        amount=None if quantity is None else float(quantity.amount),
        unit=None if quantity is None else quantity.unit,
        note=item.note,
    )


@dataclass(frozen=True)
class ParsedIngredientLines:
    items: list[ParsedIngredient]
    unresolved: list[str]
    # Every line that was given, in the order it was given (a section header
    # included), so lines kept in two lists can be put back in order.
    sequence: list[str] = field(default_factory=list[str])


_COUNT_UNITS = frozenset(
    (
        "clove", "cloves", "can", "cans", "slice", "slices", "piece", "pieces",
        "bunch", "bunches", "sprig", "sprigs", "stick", "sticks", "head", "heads",
        "package", "packages", "pkg", "pkgs", "jar", "jars", "bottle", "bottles",
    )
)  # fmt: skip
_SIZE_WORDS = frozenset(("large", "medium", "small"))
_RUN_TOGETHER = re.compile(
    rf"[0-9]+(?:\.[0-9]+)?(?:[{_WS}]+[0-9]+\/[0-9]+)?(?:[{_WS}]*\/[{_WS}]*[0-9]+)?[{_WS}]*"
    r"(?:kg|kilograms?|g|grams?|mg|lb|lbs|pounds?|oz|ounces?|ml|milliliters?|l|liters?"
    rf"|litres?|cups?|tbsp|tablespoons?|tsp|teaspoons?|fl[{_WS}]*oz|fluid[{_WS}]*ounces?"
    r"|pints?|quarts?|gallons?|cloves?|cans?|slices?|pieces?|bunch(?:es)?|sprigs?"
    r"|sticks?|heads?|packages?|pkgs?|jars?|bottles?)\b",
    _ASCII_I,
)
# Size words (and their abbreviations) describe the food, not a unit.
_PARSE_OPTIONS = parse_ingredient_mod.ParseOptions(
    ignore_uoms=("small", "medium", "large", "sm", "med", "md", "lg")
)
_FOOTNOTE_ONLY = re.compile(r"^[*†]+\Z")
_TRAILING_FOOTNOTE = re.compile(rf"[{_WS}]*[*†]+\Z")
_TRAILING_COMMA = re.compile(rf",[{_WS}]*\Z")
_PARENTHETICAL = re.compile(r"\(([^()]*)\)")
# Longest phrases first, so "a pinch" wins over "pinch" (a stable sort).
_PHRASES_LONGEST_FIRST = sorted(NOT_MEASURED_PHRASES, key=lambda p: -len(p))
_PHRASE_CAPTURE = [
    re.compile(
        r"(?:^|[^a-z])(" + phrase.replace(" ", rf"[{_WS}]+") + r")(?:[^a-z]|\Z)",
        _ASCII_I,
    )
    for phrase in _PHRASES_LONGEST_FIRST
]

_MASS_UNITS = {
    "g": "g", "gram": "g", "grams": "g", "kg": "g", "kilogram": "g",
    "kilograms": "g", "mg": "g", "oz": "oz", "ounce": "oz", "ounces": "oz",
    "lb": "lb", "lbs": "lb", "pound": "lb", "pounds": "lb",
}  # fmt: skip
_VOLUME_UNITS = {
    "ml": "ml", "milliliter": "ml", "milliliters": "ml", "l": "ml", "liter": "ml",
    "liters": "ml", "litre": "ml", "litres": "ml", "fl oz": "fl oz",
    "fluid ounce": "fl oz", "fluid ounces": "fl oz", "cup": "cup", "cups": "cup",
    "tbsp": "tbsp", "tablespoon": "tbsp", "tablespoons": "tbsp", "tsp": "tsp",
    "teaspoon": "tsp", "teaspoons": "tsp",
}  # fmt: skip


def _collapse_space(text: str) -> str:
    return JS_SPACE_RUN.sub(" ", text)


def _strip_parenthetical_groups(line: str) -> str:
    s, prev = line, None
    while s != prev:
        prev = s
        s = _PARENTHETICAL.sub(" ", s)
    return js_trim(_collapse_space(s))


def _countable_name(description: str) -> bool:
    """A bare count ("3 eggs") is only an ingredient when what is left is a real
    name: it has a letter, is not just a size word, and holds no other measure."""
    rest = js_trim(
        re.sub(
            rf"^x[{_WS}]+",
            "",
            _strip_parenthetical_groups(description),
            count=1,
            flags=_ASCII_I,
        )
    )
    if not re.search("[a-z]", rest, _ASCII_I):
        return False
    if rest.lower() in _SIZE_WORDS:
        return False
    return not re.search("[0-9]", rest)


def map_unit(
    unit_id: str | None, unit_text: str | None
) -> tuple[str, str | None] | None:
    """``mapUnit``: the Foodable unit for a parsed unit, and the count word kept as
    a note ("clove"), or None when the unit is a size word or unknown."""
    key = (unit_id or unit_text or "").lower()
    text = (unit_text or unit_id or "").lower()
    if not unit_id and not unit_text:
        return ("each", None)
    if key in _SIZE_WORDS or text in _SIZE_WORDS:
        return None
    if key in _MASS_UNITS:
        return (_MASS_UNITS[key], None)
    if key in _VOLUME_UNITS:
        return (_VOLUME_UNITS[key], None)
    # Anything else the shared unit table knows (pint, quart, gallon) keeps its
    # own unit; the maps above only fold kg and l into g and ml.
    known = resolve_quantity_unit(key) or resolve_quantity_unit(text)
    if known is not None and known != "each":
        return (known, None)
    if key in _COUNT_UNITS or text in _COUNT_UNITS:
        return ("each", unit_text if unit_text is not None else unit_id)
    return None


def _scale_amount(amount: float, unit_id: str | None) -> float:
    key = (unit_id or "").lower()
    if key in (
        "kg",
        "kilogram",
        "kilograms",
        "l",
        "liter",
        "liters",
        "litre",
        "litres",
    ):
        return amount * 1000
    if key == "mg":
        return amount / 1000
    return amount


def _find_not_measured_phrase(text: str) -> str | None:
    for capture in _PHRASE_CAPTURE:
        match = capture.search(text)
        if match and match.group(1):
            return js_trim(_collapse_space(match.group(1)))
    return None


def _normalize_note(raw: str | None) -> str | None:
    if raw is None:
        return None
    note = js_trim(raw)
    if not note:
        return None
    prev = None
    while note != prev:
        prev = note
        note = js_trim(re.sub(r"^\((.*)\)\Z", r"\1", note, count=1, flags=re.S))
    note = _collapse_space(note)
    note = _TRAILING_COMMA.sub("", note, count=1)
    note = js_trim(_TRAILING_FOOTNOTE.sub("", note, count=1))
    if not note or _FOOTNOTE_ONLY.search(note):
        return None
    return note


def _split_name_and_note(description: str) -> tuple[str, str | None]:
    trimmed = _TRAILING_COMMA.sub("", js_trim(description), count=1)
    inline_notes: list[str] = []

    def keep(match: re.Match[str]) -> str:
        inner = js_trim(match.group(1))
        part = js_trim(_collapse_space(re.sub(rf"^,[{_WS}]*", "", inner, count=1)))
        if part:
            inline_notes.append(part)
        return " "

    prev = None
    while trimmed != prev:
        prev = trimmed
        trimmed = js_trim(_collapse_space(_PARENTHETICAL.sub(keep, trimmed)))

    comma = trimmed.rfind(",")
    if comma > 0:
        name = js_trim(trimmed[:comma])
        note = js_trim(trimmed[comma + 1 :])
        if name and note:
            inline_notes.insert(0, note)
        trimmed = name or trimmed

    name = js_trim(_TRAILING_FOOTNOTE.sub("", trimmed, count=1))
    return name, _normalize_note(", ".join(inline_notes) if inline_notes else None)


def _note_parts(parts: Iterable[str | None]) -> str | None:
    return ", ".join(p for p in parts if p and js_trim(p)) or None


def line_looks_run_together(line: str) -> bool:
    """Two measures on one line ("200g flour 100g sugar") cannot be told apart."""
    stripped = _strip_parenthetical_groups(line)
    return (
        len(_RUN_TOGETHER.findall(stripped)) >= 2
        or len(parse_ingredient_mod.extract_measurements(stripped)) >= 2
    )


def parse_ingredient_lines(lines: Sequence[str]) -> ParsedIngredientLines:
    """``parseIngredientLines``: each line as a name, amount, unit and note under
    its section header, or unresolved when it cannot be read with confidence."""
    items: list[ParsedIngredient] = []
    unresolved: list[str] = []
    sequence: list[str] = []
    section: str | None = None

    for raw_line in lines:
        line = js_trim(raw_line)
        if not line:
            continue
        sequence.append(raw_line)
        if line_looks_run_together(line):
            unresolved.append(raw_line)
            continue
        try:
            found = parse_ingredient_mod.parse_ingredient(line, _PARSE_OPTIONS)
        except Exception:
            unresolved.append(raw_line)
            continue
        if not found:
            unresolved.append(raw_line)
            continue
        parsed = found[0]
        if parsed.is_group_header:
            section = (
                js_trim(re.sub(rf":[{_WS}]*\Z", "", parsed.description, count=1))
                or None
            )
            continue
        if not js_trim(parsed.description):
            unresolved.append(raw_line)
            continue

        mapped = map_unit(parsed.unit_of_measure_id, parsed.unit_of_measure)
        # A measured line keeps its measure even when it also says "optional" or
        # "or to taste"; only an unmeasured line becomes "not measured".
        measured = parsed.quantity is not None and mapped is not None
        not_measured = None if measured else _find_not_measured_phrase(line)
        if not measured and (not_measured or is_not_measured_note(parsed.description)):
            phrase = not_measured or _find_not_measured_phrase(parsed.description)
            name = parsed.description
            if phrase:
                pattern = "".join(
                    rf"[{_WS}]+" if char == " " else re.escape(char) for char in phrase
                )
                name = re.sub(
                    rf"[,{_WS}]*{pattern}[.{_WS}]*", " ", name, count=1, flags=_ASCII_I
                )
                name = re.sub(
                    rf"^of[{_WS}]+", "", js_trim(name), count=1, flags=_ASCII_I
                )
                name = _TRAILING_COMMA.sub("", name, count=1)
            split_name, split_note = _split_name_and_note(name or parsed.description)
            items.append(
                ParsedIngredient(
                    line=raw_line,
                    name=split_name or parsed.description,
                    quantity=None,
                    note=_note_parts([phrase, split_note]),
                    section=section,
                )
            )
            continue

        if parsed.quantity is None:
            name, note = _split_name_and_note(parsed.description)
            items.append(ParsedIngredient(raw_line, name, None, note, section))
            continue

        if mapped is None or (
            not parsed.unit_of_measure_id
            and not parsed.unit_of_measure
            and not _countable_name(parsed.description)
        ):
            unresolved.append(raw_line)
            continue

        amount = _scale_amount(parsed.quantity, parsed.unit_of_measure_id)
        notes: list[str | None] = []
        if parsed.quantity2 is not None and parsed.unit_of_measure:
            notes.append(
                f"{number_to_string(parsed.quantity)}\u2013"
                f"{number_to_string(parsed.quantity2)} {parsed.unit_of_measure}"
            )
        name, trailing_note = _split_name_and_note(parsed.description)
        if trailing_note:
            notes.append(trailing_note)
        if mapped[1]:
            notes.append(mapped[1])
        items.append(
            ParsedIngredient(
                line=raw_line,
                name=name,
                quantity=ParsedQuantity(float(amount), mapped[0]),
                note=_note_parts(notes),
                section=section,
            )
        )

    return ParsedIngredientLines(items, unresolved, sequence)


@dataclass(frozen=True)
class ParsedRecipeText:
    name: str | None
    ingredients: list[ParsedIngredient]
    steps: list[str]
    unresolved: list[str]
    has_recipe: bool
    yield_portions: float | None
    sequence: list[str] = field(default_factory=list[str])


_PICTO = ranges_class(EXTENDED_PICTOGRAPHIC)
_EMOJI = ranges_class(EMOJI_PRESENTATION)
_LETTER_OR_NUMBER = re.compile(f"[{unicode_class('L', 'N')}]")
_HEADER_TAIL = rf"[{_WS}]*:?[{_WS}]*[{_WS}{_PICTO}{_EMOJI}️?⃣.,!?⬇️\U0001f447]*\Z"
_INGREDIENT_HEADER = re.compile(
    rf"^[{_WS}{_PICTO}{_EMOJI}]*?(?:ingredients|you(?:'|')ll need|you will need"
    rf"|what you need|shopping list){_HEADER_TAIL}",
    re.I,  # js: /u (folds U+017F to s and U+212A to k as /iu does; U+0130 and U+0131: _header_line)
)
_STEP_HEADER = re.compile(
    rf"^[{_WS}{_PICTO}️?⃣]*?(?:directions|instructions|method|steps"
    rf"|how to make(?: it)?|preparation){_HEADER_TAIL}",
    re.I,  # js: /u (folds U+017F to s and U+212A to k as /iu does; U+0130 and U+0131: _header_line)
)
_POST_STEP_HEADER = re.compile(
    rf"^[{_WS}{_PICTO}️?⃣]*?(?:notes?|tips?|storage|nutrition){_HEADER_TAIL}",
    re.I,  # js: /u (folds U+017F to s and U+212A to k as /iu does; U+0130 and U+0131: _header_line)
)
# "Note: keeps 3 days": a notes line with its text on the same line.
_INLINE_NOTE = re.compile(rf"^(?:notes?|tips?)[{_WS}]*:[{_WS}]*[^{_WS}]", _ASCII_I)
# Meta lines are matched as whole lines from their start, so an ingredient that
# merely mentions a time or a word like "ready" is never thrown away.
_YIELD_LINE_START = re.compile(r"^(?:serves|servings?|yields?|makes)\b", _ASCII_I)
_DURATION_LINE = re.compile(
    r"^(?:ready in|takes|prep(?:aration)?(?: time)?|cook(?:ing)? time|bake time"
    rf"|total(?: time)?)\b[{_WS}]*:?[{_WS}]*(?:about|around|under|just)?[{_WS}]*[0-9]",
    _ASCII_I,
)
_BOAST_LINE = re.compile(
    rf"^(?:i|i've|i have|we|we've|we have)[{_WS}]+(?:made|cooked|baked|tried|eaten)\b"
    rf"{_DOT}*\b[0-9]+[{_WS}]*(?:times|x)\b",
    _ASCII_I,
)
_YIELD_PORTIONS = re.compile(
    rf"^(?:serves|servings?|yields?|makes)[{_WS}]*:?[{_WS}]*"
    rf"(?:(?:about|around|approx(?:imately)?|roughly|up to)[{_WS}]+)?([0-9]+(?:\.[0-9]+)?)",
    _ASCII_I,
)
# "Make the sauce: 2 tbsp soy sauce": a short header and its first line.
_SAME_LINE_HEADER = re.compile(
    rf"^((?:for|make|to make)[{_WS}]+(?:the[{_WS}]+)?[^:]{{1,40}}):[{_WS}]*([^{_WS}]{_DOT}*)\Z",
    _ASCII_I,
)
_NEED_LINE = re.compile(
    r"^(?:you(?:'|\u2019)ll need|you will need|what you(?:'|\u2019)ll need|what you need)"
    rf"[{_WS}]*:?[{_WS}]+({_DOT}*[0-9]{_DOT}*)\Z",
    _ASCII_I,
)
_PICTOGRAPH = re.compile(f"[{_PICTO}{_EMOJI}]")
_BULLET_PREFIX = re.compile(
    rf"^[{_WS}{_PICTO}️?⃣]*(?:[•\-*▪️✅✔\U0001f449\U0001f538]|•)[{_WS}]*"
)
_NUMBERED_STEP = re.compile(
    rf"^[{_WS}]*(?:step[{_WS}]*)?[0-9]+[{_WS}]*[.)][{_WS}]*|^[{_WS}]*step[{_WS}]+[0-9]+[{_WS}]*:?[{_WS}]*",
    _ASCII_I,
)
_KEYCAP_STEP = re.compile(rf"^[{_WS}]*([0-9])️?⃣[{_WS}]*")
_TRAILING_TAGS = re.compile(rf"(?:[{_WS}]+(?:#\w+|@[\w.]+))+\Z", re.A)
_SUBHEADER = re.compile(
    r"^(?:for|make|to make) (?:the )?[^:]{1,40}:" rf"[{_WS}]*\Z", _ASCII_I
)
_NAME_MAX = 120


def _strip_bullet(line: str) -> str:
    s = line
    for _ in range(3):
        stripped = _BULLET_PREFIX.sub("", s, count=1)
        if stripped == s:
            break
        s = stripped
    return js_trim(s)


def _strip_trailing_tags(line: str) -> str:
    return js_trim(_TRAILING_TAGS.sub("", line))


def _clean(line: str) -> str:
    return js_trim(_strip_trailing_tags(_strip_bullet(line)))


def _split_words(text: str) -> list[str]:
    return JS_SPACE_RUN.split(text)


def _is_hashtag_mention_only(line: str) -> bool:
    trimmed = js_trim(line)
    if not trimmed:
        return True
    if all(t.startswith(("#", "@")) for t in _split_words(trimmed)):
        return True
    return not _LETTER_OR_NUMBER.search(re.sub("[#@]", "", trimmed))


# Python's Unicode re.I also matches U+0130 and U+0131 to ``i``; JS /iu
# (simple case folding) matches neither. The header patterns match a whole line
# whose only letters are the header word, so a line holding either is no header in
# TS, whatever else it holds.
_TURKISH_I = re.compile("[\u0130\u0131]")


def _header_line(pattern: re.Pattern[str], line: str) -> bool:
    trimmed = js_trim(line)
    return not _TURKISH_I.search(trimmed) and bool(pattern.search(trimmed))


def _is_ingredient_header(line: str) -> bool:
    return _header_line(_INGREDIENT_HEADER, line)


def _is_step_header(line: str) -> bool:
    return _header_line(_STEP_HEADER, line)


def _is_post_step_header(line: str) -> bool:
    return _header_line(_POST_STEP_HEADER, line)


def _yield_portions_of(line: str) -> float | None:
    match = _YIELD_PORTIONS.search(js_trim(line))
    if not match:
        return None
    n = float(match.group(1))
    return n if math.isfinite(n) and n > 0 else None


def _is_meta_line(line: str) -> bool:
    trimmed = _clean(line)
    if not trimmed:
        return False
    return bool(
        _YIELD_LINE_START.search(trimmed)
        or _DURATION_LINE.search(trimmed)
        or _BOAST_LINE.search(trimmed)
    )


def strip_step_prefix(line: str) -> str:
    keycap = _KEYCAP_STEP.search(line)
    if keycap:
        return js_trim(line[keycap.end() :])
    return js_trim(_NUMBERED_STEP.sub("", line, count=1))


def is_numbered_step_line(line: str) -> bool:
    trimmed = js_trim(line)
    if not trimmed:
        return False
    return bool(_KEYCAP_STEP.search(trimmed) or _NUMBERED_STEP.search(trimmed))


def _has_ingredient_signal(line: str) -> bool:
    if _is_meta_line(line):
        return False
    parsed = parse_ingredient_lines([line])
    if parsed.unresolved:
        return True
    return any(
        item.quantity is not None or is_not_measured_note(item.note)
        for item in parsed.items
    )


def _is_block_subheader(line: str) -> bool:
    return bool(_SUBHEADER.search(js_trim(line)))


def _is_prose_line(line: str) -> bool:
    trimmed = _clean(line)
    if not trimmed:
        return False
    if _is_meta_line(trimmed):
        return True
    if _is_ingredient_header(trimmed) or _is_step_header(trimmed):
        return False
    if is_numbered_step_line(trimmed) or _has_ingredient_signal(trimmed):
        return False
    words = _split_words(trimmed)
    if len(words) >= 8 or js_length(trimmed) >= 55:
        return True
    return bool(re.search("[.!?]", trimmed)) and len(words) >= 5


def _pick_name(candidates: Sequence[str], fallback_name: str | None) -> str | None:
    for raw in candidates:
        line = _clean(raw)
        if not line or _is_hashtag_mention_only(line):
            continue
        if _is_ingredient_header(line) or _is_step_header(line):
            continue
        if _is_meta_line(line) or is_numbered_step_line(line):
            continue
        if _has_ingredient_signal(line):
            continue
        line = _PICTOGRAPH.sub("", line)
        line = re.sub(r"#\w+", "", line, flags=re.A)
        line = re.sub(r"@\w+", "", line, flags=re.A)
        line = js_trim(line.rstrip(".,!?;:"))
        if not line or js_length(line) > _NAME_MAX:
            continue
        if _LETTER_OR_NUMBER.search(line):
            return line
    return (js_trim(fallback_name) if fallback_name else "") or None


def _longest_ingredient_run(lines: Sequence[str]) -> tuple[int, int] | None:
    best: tuple[int, int] | None = None
    run_start = -1
    for i in range(len(lines) + 1):
        line = lines[i] if i < len(lines) else ""
        trimmed = _strip_trailing_tags(_strip_bullet(line))
        # A yield, time or boast line inside a list neither counts nor breaks it.
        if i < len(lines) and _is_meta_line(trimmed):
            continue
        qualifies = (
            i < len(lines)
            and not _is_hashtag_mention_only(line)
            and not is_numbered_step_line(trimmed)
            and _has_ingredient_signal(trimmed)
        )
        if qualifies:
            if run_start < 0:
                run_start = i
        elif run_start >= 0:
            if best is None or i - run_start > best[1] - best[0]:
                best = (run_start, i)
            run_start = -1
    return best


@dataclass
class _Blocks:
    names: list[str] = field(default_factory=list[str])
    ingredients: list[str] = field(default_factory=list[str])
    steps: list[str] = field(default_factory=list[str])


def _parse_structured(lines: Sequence[str]) -> _Blocks:
    mode = "scan"
    out = _Blocks()
    for raw in lines:
        line = _clean(raw)
        if not line or _is_hashtag_mention_only(raw):
            continue
        if _is_ingredient_header(line):
            mode = "ingredients"
            continue
        if _is_step_header(line):
            mode = "steps"
            continue
        if _is_post_step_header(line) or _INLINE_NOTE.search(line):
            mode = "after_steps"
            continue
        if _is_block_subheader(line):
            mode = "ingredients"
            if not _is_meta_line(line):
                out.ingredients.append(raw)
            continue
        if mode == "after_steps":
            # Notes end at the next numbered step ("1. Mix / Tips: / 2. Bake").
            if is_numbered_step_line(line):
                mode = "steps"
                out.steps.append(strip_step_prefix(line))
            continue
        if mode == "scan":
            if _is_meta_line(line):
                continue
            if _has_ingredient_signal(line):
                mode = "ingredients"
                out.ingredients.append(raw)
            elif is_numbered_step_line(line):
                out.steps.append(strip_step_prefix(line))
            else:
                out.names.append(raw)
            continue
        if mode == "ingredients":
            # A numbered line ends the ingredient list: steps without a header.
            if is_numbered_step_line(line) and not _has_ingredient_signal(
                strip_step_prefix(line)
            ):
                mode = "steps"
                out.steps.append(strip_step_prefix(line))
                continue
            if is_numbered_step_line(line):
                out.ingredients.append(strip_step_prefix(line))
                continue
            if not _is_meta_line(line):
                out.ingredients.append(raw)
            continue
        out.steps.append(
            strip_step_prefix(line) if is_numbered_step_line(line) else line
        )
    return out


def _has_structured_headers(lines: Sequence[str]) -> bool:
    for raw in lines:
        line = _clean(raw)
        if (
            _is_ingredient_header(line)
            or _is_step_header(line)
            or _is_block_subheader(line)
        ):
            return True
    return False


def _parse_heuristic(lines: Sequence[str]) -> _Blocks:
    run = _longest_ingredient_run(lines)
    out = _Blocks()
    if run is None:
        for raw in lines:
            line = _clean(raw)
            if not line or _is_hashtag_mention_only(raw):
                continue
            if is_numbered_step_line(line):
                out.steps.append(strip_step_prefix(line))
            elif not _is_prose_line(raw):
                out.names.append(raw)
        return out
    start, end = run
    for i, raw in enumerate(lines):
        line = _clean(raw)
        if not line or _is_hashtag_mention_only(raw):
            continue
        if start <= i < end:
            if not _is_meta_line(line):
                out.ingredients.append(raw)
            continue
        if i < start:
            if not _is_prose_line(raw) and not is_numbered_step_line(line):
                out.names.append(raw)
            elif is_numbered_step_line(line):
                out.steps.append(strip_step_prefix(line))
            continue
        if is_numbered_step_line(line):
            out.steps.append(strip_step_prefix(line))
    return out


def _split_same_line_header(raw: str) -> list[str]:
    """ "Make the sauce: 2 tbsp soy sauce" is a header and its first line;
    "You'll need 2 eggs" is "Ingredients:" and "2 eggs"."""
    line = _clean(raw)
    need = _NEED_LINE.search(line)
    if need and need.group(1) and _has_ingredient_signal(need.group(1)):
        return ["Ingredients:", need.group(1)]
    header = _SAME_LINE_HEADER.search(line)
    if (
        header
        and header.group(1)
        and header.group(2)
        and _has_ingredient_signal(header.group(2))
    ):
        return [f"{header.group(1)}:", header.group(2)]
    return [raw]


def parse_recipe_text(text: str, fallback_name: str | None = None) -> ParsedRecipeText:
    """``parseRecipeText``: a pasted caption or recipe as a name, ingredient
    lines, steps and a yield, by its headers or else its longest ingredient run."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub("[​-‍﻿]", "", normalized)
    normalized = re.sub("[︀-️]", "", normalized)
    lines: list[str] = []
    for raw in normalized.split("\n"):
        if _is_hashtag_mention_only(raw):
            continue
        lines.extend(_split_same_line_header(raw))

    blocks = (
        _parse_structured(lines)
        if _has_structured_headers(lines)
        else _parse_heuristic(lines)
    )
    parsed = parse_ingredient_lines([_clean(line) for line in blocks.ingredients])
    ingredients = [
        replace(item, name=js_trim(_collapse_space(_PICTOGRAPH.sub("", item.name))))
        for item in parsed.items
    ]
    steps = [s for s in (js_trim(step) for step in blocks.steps) if s]
    yield_portions: float | None = None
    for raw in lines:
        found = _yield_portions_of(_clean(raw))
        if found is not None:
            yield_portions = found
    return ParsedRecipeText(
        name=_pick_name(blocks.names, fallback_name),
        ingredients=ingredients,
        steps=steps,
        unresolved=list(parsed.unresolved),
        has_recipe=len(ingredients) + len(parsed.unresolved) > 0,
        yield_portions=yield_portions,
        sequence=parsed.sequence,
    )


# ---------------------------------------------------------------------------
# Recipe links (``recipe-link.ts``).

RECIPE_LINK_TRACKING_PARAMS = (
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "igsh", "igshid",
    "obrf", "si", "ref", "ref_src", "ref_url", "_ga", "_gl", "is_from_webapp",
    "sender_device", "web_id", "_r", "_t", "mibextid", "rdid", "share_url",
    "feature", "pp",
)  # fmt: skip
# Sites whose terms forbid all automated access (none listed yet).
PASTE_ONLY_SITES: tuple[str, ...] = ()
_LINK_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I | re.A)
_BLOCKED_LINK_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


@dataclass(frozen=True, slots=True)
class RecipeSourceInfo:
    kind: str
    label: str
    short_link: bool
    paste_only: bool


def _is_tracking_param(name: str) -> bool:
    lower = name.lower()
    return lower.startswith("utm_") or lower in RECIPE_LINK_TRACKING_PARAMS


def _link_host_blocked(hostname: str) -> bool:
    host = hostname.lower().removesuffix(".")
    if host == "localhost":
        return True
    return any(host == s[1:] or host.endswith(s) for s in _BLOCKED_LINK_SUFFIXES)


def _dotted_ipv4(host: str) -> bool:
    parts = host.split(".")
    return len(parts) == 4 and all(
        re.fullmatch("[0-9]+", p) is not None and int(p) <= 255 for p in parts
    )


def validate_recipe_link(raw: str) -> whatwg_url.Url | None:
    """``validateRecipeLink``: the link as an https URL (``http`` is upgraded, a bare
    host gets ``https://``), or None for ``invalid_link``: another scheme,
    credentials, a port other than 443, a local name, a private address or a host
    with no dot."""
    trimmed = js_trim(raw)
    if not trimmed:
        return None
    href = trimmed if _LINK_SCHEME.search(trimmed) else f"https://{trimmed}"
    url = whatwg_url.parse(href)
    if url is None:
        return None
    if url.scheme == "http":
        url = whatwg_url.parse("https:" + url.href[len("http:") :])
        if url is None:
            return None
    if url.username or url.password or url.port is not None:
        return None
    host = url.host.lower()
    if _link_host_blocked(host):
        return None
    ip_host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if _dotted_ipv4(ip_host) or ":" in ip_host:
        if not safe_fetch.is_public_address(ip_host):
            return None
    elif "." not in host:
        return None
    return url


_FORM_SAFE = frozenset(
    b"*-._0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)


def _form_decode(text: str) -> str:
    raw = text.replace("+", " ").encode("utf-8", "surrogatepass")
    out = bytearray()
    i = 0
    while i < len(raw):
        pair = raw[i + 1 : i + 3]
        if (
            raw[i] == 0x25
            and len(pair) == 2
            and all(chr(b) in "0123456789abcdefABCDEF" for b in pair)
        ):
            out.append(int(pair, 16))
            i += 3
        else:
            out.append(raw[i])
            i += 1
    return bytes(out).decode("utf-8", "replace")


def _form_encode(text: str) -> str:
    return "".join(
        "+" if byte == 0x20 else chr(byte) if byte in _FORM_SAFE else f"%{byte:02X}"
        for byte in to_usv(text).encode("utf-8")
    )


def search_params(query: str | None) -> list[tuple[str, str]]:
    """``new URLSearchParams(query)``: the application/x-www-form-urlencoded pairs."""
    pairs: list[tuple[str, str]] = []
    for part in (query or "").split("&"):
        if not part:
            continue
        name, _, value = part.partition("=")
        pairs.append((_form_decode(name), _form_decode(value)))
    return pairs


def search_params_text(pairs: Iterable[tuple[str, str]]) -> str:
    """``URLSearchParams.toString()``."""
    return "&".join(f"{_form_encode(k)}={_form_encode(v)}" for k, v in pairs)


def clean_recipe_link(url: whatwg_url.Url) -> str:
    """``cleanRecipeLink``: no fragment, no tracking parameters, the rest sorted by
    name, and no trailing slash: the one key a link is remembered and matched by."""
    kept = [(k, v) for k, v in search_params(url.query) if not _is_tracking_param(k)]
    kept.sort(key=functools.cmp_to_key(lambda a, b: locale_compare(a[0], b[0])))
    query = search_params_text(kept) or None
    path = url.pathname
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    cleaned = replace(
        url,
        host=url.host.lower(),
        path=tuple(path[1:].split("/")),
        query=query,
        fragment=None,
    )
    return cleaned.href


def host_matches(host: str, pattern: str) -> bool:
    """The host is ``pattern`` or a subdomain of it (never a substring match)."""
    h, p = host.lower(), pattern.lower()
    return h == p or h.endswith(f".{p}")


def _is_pinterest_host(host: str) -> bool:
    h = host.lower()
    return (
        host_matches(h, "pinterest.com")
        or host_matches(h, "pin.it")
        or re.search(r"^([a-z0-9-]+\.)*pinterest\.[a-z]{2}\Z", h) is not None
        or re.search(r"^([a-z0-9-]+\.)*pinterest\.co\.[a-z]{2}\Z", h) is not None
        or re.search(r"^([a-z0-9-]+\.)*pinterest\.com\.[a-z]{2}\Z", h) is not None
    )


def _is_youtube_host(host: str) -> bool:
    h = host.lower()
    return (
        any(
            host_matches(h, p)
            for p in (
                "youtube.com",
                "youtube-nocookie.com",
                "m.youtube.com",
                "music.youtube.com",
                "youtu.be",
            )
        )
        or re.search(r"^([a-z0-9-]+\.)*youtube\.com\.[a-z]{2}\Z", h) is not None
        or re.search(r"^([a-z0-9-]+\.)*youtube\.co\.[a-z]{2}\Z", h) is not None
    )


def host_on_paste_only_list(
    hostname: str, sites: Sequence[str] = PASTE_ONLY_SITES
) -> bool:
    host = hostname.lower()
    return any(host == e.lower() or host.endswith(f".{e.lower()}") for e in sites)


def recipe_source(url: whatwg_url.Url) -> RecipeSourceInfo:
    """``recipeSource``: which platform a link is on, and its label."""
    host = url.host.lower()
    paste_only = host_on_paste_only_list(host)

    def is_(*patterns: str) -> bool:
        return any(host_matches(host, p) for p in patterns)

    if is_("ig.me"):
        return RecipeSourceInfo("instagram", "Instagram", True, paste_only)
    if is_("instagram.com", "instagr.am"):
        return RecipeSourceInfo("instagram", "Instagram", False, paste_only)
    if is_("facebook.com", "fb.com", "m.facebook.com", "fb.watch", "fb.me"):
        return RecipeSourceInfo(
            "facebook", "Facebook", is_("fb.watch", "fb.me"), paste_only
        )
    if is_("threads.net", "threads.com"):
        return RecipeSourceInfo("threads", "Threads", False, paste_only)
    if is_("tiktok.com", "vm.tiktok.com", "vt.tiktok.com"):
        return RecipeSourceInfo(
            "tiktok", "TikTok", is_("vm.tiktok.com", "vt.tiktok.com"), paste_only
        )
    if _is_pinterest_host(host):
        return RecipeSourceInfo("pinterest", "Pinterest", is_("pin.it"), paste_only)
    if _is_youtube_host(host):
        return RecipeSourceInfo("youtube", "YouTube", is_("youtu.be"), paste_only)
    label = host[4:] if host.startswith("www.") else host
    return RecipeSourceInfo("website", label, False, paste_only)


def recipe_link_key(raw: str) -> str | None:
    url = validate_recipe_link(raw)
    return None if url is None else clean_recipe_link(url)


_HAS_SCHEME_SLASHES = re.compile(r"^[a-z][a-z0-9+.-]*:\/\/", re.I | re.A)
_HAS_OTHER_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:(?![0-9])", re.I | re.A)


def safe_source_url(raw: str | None) -> whatwg_url.Url | None:
    """``safeSourceUrl``: a stored source link as an http(s) URL, or None, so a
    saved ``javascript:`` link never becomes an href; a bare host reads as https."""
    text = js_trim(raw) if raw else ""
    if not text:
        return None
    if not _HAS_SCHEME_SLASHES.search(text) and _HAS_OTHER_SCHEME.search(text):
        return None
    candidates = (
        [text] if _HAS_SCHEME_SLASHES.search(text) else [text, f"https://{text}"]
    )
    for candidate in candidates:
        url = whatwg_url.parse(candidate)
        if url is not None:
            return url if url.host else None
    return None


# ---------------------------------------------------------------------------
# A page's published recipe (``recipe-jsonld.ts``).

_NAMED_ENTITIES = {
    "amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'", "nbsp": "\u00a0",
    "frac12": "½", "deg": "°", "ndash": "\u2013", "mdash": "—", "rsquo": "'",
    "lsquo": "'", "rdquo": '"', "ldquo": '"', "hellip": "…",
}  # fmt: skip
# ``NAMED_ENTITIES[name]`` is a plain object, so ``&constructor;`` reads its
# prototype's ``constructor`` and the replacement is that function's text.
_OBJECT_CONSTRUCTOR_TEXT = "function Object() {\n    [native code]\n}"
_TAG = re.compile(r"<[^>]+>")
_DECIMAL_ENTITY = re.compile("&#([0-9]+);")
_HEX_ENTITY = re.compile("&#x([0-9a-f]+);", re.I | re.A)
_NAMED_ENTITY = re.compile("&([a-z][a-z0-9]*);", re.I | re.A)


def _code_point_char(code: int) -> str:
    if code < 0 or code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
        return ""
    return chr(code)


def _named_entity(match: re.Match[str]) -> str:
    name = match.group(1).lower()
    if name == "constructor":
        return _OBJECT_CONSTRUCTOR_TEXT
    return _NAMED_ENTITIES.get(name, match.group(0))


def _decode_once(text: str) -> str:
    out = _DECIMAL_ENTITY.sub(lambda m: _code_point_char(int(m.group(1))), text)
    out = _HEX_ENTITY.sub(lambda m: _code_point_char(int(m.group(1), 16)), out)
    return _NAMED_ENTITY.sub(_named_entity, out)


def decode_recipe_html_entities(text: str) -> str:
    """``decodeEntities``: tags become spaces, entities decode until the text stops
    changing (at most 4 passes), whitespace collapses."""
    out = _TAG.sub(" ", text)
    for _ in range(4):
        decoded = _decode_once(out)
        if decoded == out:
            break
        out = decoded
    out = _TAG.sub(" ", out)
    return js_trim(_collapse_space(out))


def _js_truthy(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, int | float):
        return value != 0 and not (isinstance(value, float) and math.isnan(value))
    if isinstance(value, str):
        return value != ""
    return True


def _is_js_object(value: Any) -> bool:
    return isinstance(value, dict | list)


def _prop(value: Any, key: str) -> Any:
    """``value[key]`` for a JSON value (only an object has own keys)."""
    return cast("dict[str, Any]", value).get(key) if isinstance(value, dict) else None


def _js_keys(obj: Mapping[str, Any]) -> list[str]:
    """``Object.keys``: array-index keys in numeric order, then the rest in order."""
    index: list[tuple[int, str]] = []
    rest: list[str] = []
    for key in obj:
        if (
            key.isascii()
            and key.isdigit()
            and str(int(key)) == key
            and int(key) < 2**32 - 1
        ):
            index.append((int(key), key))
        else:
            rest.append(key)
    return [k for _, k in sorted(index)] + rest


def _strip_type(value: str) -> str:
    value = re.sub(r"^https?:\/\/schema\.org\/", "", value, count=1, flags=re.I | re.A)
    return js_trim(re.sub("^schema:", "", value, count=1, flags=re.I | re.A))


def _types(value: Any) -> list[str]:
    if isinstance(value, str):
        return [_strip_type(value)]
    if isinstance(value, list):
        return [_strip_type(v) for v in cast("list[Any]", value) if isinstance(v, str)]
    return []


def _has_type(value: Any, name: str) -> bool:
    return any(t.lower() == name for t in _types(_prop(value, "@type")))


def _ingredient_count(node: Mapping[str, Any]) -> int:
    modern, legacy = node.get("recipeIngredient"), node.get("ingredients")
    if isinstance(modern, list):
        items = cast("list[Any]", modern)
    elif isinstance(legacy, list):
        items = cast("list[Any]", legacy)
    elif isinstance(modern, str):
        items = [modern]
    elif isinstance(legacy, str):
        items = [legacy]
    else:
        items = []
    return sum(1 for line in items if js_trim(to_js_string(line)))


def _collect_recipe_nodes(value: Any, out: list[dict[str, Any]]) -> None:
    if not _js_truthy(value):
        return
    if isinstance(value, list):
        for item in cast("list[Any]", value):
            _collect_recipe_nodes(item, out)
        return
    if not isinstance(value, dict):
        return
    obj = cast("dict[str, Any]", value)
    if _has_type(obj, "recipe"):
        out.append(obj)
    if _js_truthy(obj.get("@graph")):
        _collect_recipe_nodes(obj["@graph"], out)
    for key in _js_keys(obj):
        if key == "@graph":
            continue
        child = obj[key]
        if _js_truthy(child) and _is_js_object(child):
            _collect_recipe_nodes(child, out)


def _js_number(value: Any) -> float | None:
    """A JSON number as a double, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return to_number(value)


def _yield_portions(value: Any) -> float | None:
    """``parseYieldValue``'s portions."""
    if value is None:
        return None
    number = _js_number(value)
    if number is not None:
        return math_round(number) if math.isfinite(number) else None
    if isinstance(value, list):
        for item in cast("list[Any]", value):
            found = _yield_portions(item)
            if found is not None:
                return found
        return None
    if isinstance(value, str):
        text = decode_recipe_html_entities(value)
        found = re.search(
            rf"([0-9]+(?:\.[0-9]+)?)[{_WS}]*-[{_WS}]*([0-9]+(?:\.[0-9]+)?)", text
        ) or re.search(r"([0-9]+(?:\.[0-9]+)?)", text)
        return math_round(float(found.group(1))) if found else None
    if isinstance(value, dict):
        return _yield_portions(cast("dict[str, Any]", value).get("value"))
    return None


_ISO_DURATION = re.compile(
    r"^P(?:([0-9]+)D)?(?:T(?:([0-9]+(?:\.[0-9]+)?)H)?(?:([0-9]+(?:\.[0-9]+)?)M)?"
    r"(?:([0-9]+(?:\.[0-9]+)?)S)?)?\Z",
    re.I | re.A,
)


def _iso_minutes(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    match = _ISO_DURATION.search(value)
    if not match:
        return None
    days, hours, minutes, seconds = (float(g) if g else 0.0 for g in match.groups())
    total = days * 24 * 60 + hours * 60 + minutes + seconds / 60
    if not math.isfinite(total) or total <= 0:
        return None
    return math_round(total)


def _strip_step_numbering(line: str) -> str:
    line = re.sub(rf"^[{_WS}]*[0-9]+[.)][{_WS}]+", "", line, count=1)
    line = re.sub(
        rf"^[{_WS}]*step[{_WS}]+[0-9]+[{_WS}]*:[{_WS}]*",
        "",
        line,
        count=1,
        flags=_ASCII_I,
    )
    return js_trim(line)


def _instruction_text(value: Any) -> str | None:
    if isinstance(value, str):
        return decode_recipe_html_entities(value) or None
    if not isinstance(value, dict):
        return None
    obj = cast("dict[str, Any]", value)
    if isinstance(obj.get("text"), str):
        return decode_recipe_html_entities(obj["text"])
    if isinstance(obj.get("name"), str):
        return decode_recipe_html_entities(obj["name"])
    item = obj.get("item")
    if _js_truthy(item) and _is_js_object(item):
        return _instruction_text(item)
    return None


def _instructions(value: Any) -> list[str]:
    """``parseInstructions``' steps."""
    if value is None:
        return []
    if isinstance(value, dict) and _has_type(value, "itemlist"):
        return _instructions([value])
    if isinstance(value, str):
        lines = (
            _strip_step_numbering(decode_recipe_html_entities(x))
            for x in re.split(r"\r?\n", value)
        )
        return [line for line in lines if line]
    if not isinstance(value, list):
        single = _instruction_text(value)
        return [single] if single else []
    flat: list[str] = []
    for item in cast("list[Any]", value):
        if isinstance(item, str):
            line = _strip_step_numbering(decode_recipe_html_entities(item))
            if line:
                flat.append(line)
            continue
        if not _js_truthy(item) or not _is_js_object(item):
            continue
        if _has_type(item, "itemlist") or _has_type(item, "howtosection"):
            elements = _prop(item, "itemListElement")
            if isinstance(elements, list):
                for element in cast("list[Any]", elements):
                    text = _instruction_text(element)
                    if text:
                        flat.append(_strip_step_numbering(text))
            continue
        text = _instruction_text(item)
        if text:
            flat.append(_strip_step_numbering(text))
    return flat


def _ingredient_lines(node: Mapping[str, Any]) -> list[str]:
    raw = node.get("recipeIngredient")
    if raw is None:
        raw = node.get("ingredients")
    if raw is None:
        return []
    out: list[str] = []
    for item in cast("list[Any]", raw) if isinstance(raw, list) else [raw]:
        if isinstance(item, str):
            text = decode_recipe_html_entities(item)
        elif isinstance(_prop(item, "name"), str):
            text = decode_recipe_html_entities(item["name"])
        else:
            text = decode_recipe_html_entities(to_js_string(item))
        if text:
            out.append(text)
    return out


def _ld_block(raw: str) -> Any:
    text = js_trim(raw)
    if text.endswith(";"):
        text = js_trim(text[:-1])
    if text.startswith("<!--"):
        # HTML also ends a comment with "--!>".
        text = re.sub(rf"^<!--[{_WS}]*", "", text, count=1)
        text = re.sub(rf"[{_WS}]*--!?>\Z", "", text, count=1)
    return js_json_parse(text)


_LD_JSON_SCRIPT = re.compile(
    rf"<script[^>]*type[{_WS}]*=[{_WS}]*[\"']?[{_WS}]*application\/ld\+json"
    rf"[{_WS}]*[\"']?[^>]*>([\s\S]*?)<\/script>",
    re.I | re.A,
)


@dataclass(frozen=True, slots=True)
class JsonLdRecipe:
    name: str | None
    ingredients: list[str]
    instructions: list[str]
    yield_portions: float | None
    prep_minutes: float | None
    cook_minutes: float | None


def read_recipe_jsonld(html: str) -> JsonLdRecipe | None:
    """``readRecipeJsonLd``: the page's schema.org Recipe (the first with
    ingredients, else the first), or None."""
    nodes: list[dict[str, Any]] = []
    for match in _LD_JSON_SCRIPT.finditer(html):
        block = match.group(1)
        if not block:
            continue
        try:
            _collect_recipe_nodes(_ld_block(block), nodes)
        except ValueError, RecursionError:
            continue  # an invalid block is skipped
    if not nodes:
        return None
    node = next((n for n in nodes if _ingredient_count(n) > 0), nodes[0])
    name = node.get("name")
    return JsonLdRecipe(
        name=decode_recipe_html_entities(name) if isinstance(name, str) else None,
        ingredients=_ingredient_lines(node),
        instructions=_instructions(node.get("recipeInstructions")),
        yield_portions=_yield_portions(node.get("recipeYield")),
        prep_minutes=_iso_minutes(node.get("prepTime")),
        cook_minutes=_iso_minutes(node.get("cookTime")),
    )


# ---------------------------------------------------------------------------
# The opt-in social readers (``social-readers.ts``, ``copy/social-readers.ts``).

ReaderFailure = Literal[
    "robots_disallowed", "blocked", "timeout", "not_found", "empty",
    "format_changed", "unsupported_link", "network",
]  # fmt: skip
SOCIAL_READERS = ("tiktok", "facebook")
TIKTOK_PAGE_ALLOWED_HOSTS = ("tiktok.com",)
TIKTOK_SUBTITLE_ALLOWED_HOSTS = (
    "tiktok.com", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokv.com", "ibytedtos.com",
)  # fmt: skip
FACEBOOK_GRAPH_ALLOWED_HOSTS = ("graph.facebook.com",)
_READER_FAILURE_TEXT: dict[str, dict[str, str]] = {
    "tiktok": {
        "empty": "TikTok didn't send the caption this time.",
        "format_changed": "TikTok didn't send the caption this time.",
        "blocked": "TikTok refused the request.",
        "timeout": "TikTok took too long to respond.",
        "robots_disallowed": "TikTok's robots.txt asks apps not to read this page.",
        "not_found": "That TikTok video doesn't exist anymore.",
        "unsupported_link": "This TikTok link can't be read automatically.",
        "network": "Couldn't reach TikTok.",
    },
    "facebook": {
        "empty": "Facebook didn't include the caption this time.",
        "format_changed": "Facebook changed its embed format.",
        "blocked": "Facebook refused the request.",
        "timeout": "Facebook took too long to respond.",
        "robots_disallowed": "Facebook's robots.txt asks apps not to read this page.",
        "not_found": "That Facebook post doesn't exist anymore.",
        "unsupported_link": "This kind of Facebook link can't be read automatically.",
        "network": "Couldn't reach Facebook.",
    },
}


def reader_failure_sentence(reader: str, reason: str) -> str:
    return _READER_FAILURE_TEXT[reader][reason]


def reader_no_recipe_sentence(reader: str) -> str:
    return (
        "The TikTok caption doesn't include the recipe."
        if reader == "tiktok"
        else "The Facebook caption doesn't include the recipe."
    )


@dataclass(frozen=True, slots=True)
class ReaderRead:
    text: str
    transcript: str | None


@dataclass(frozen=True, slots=True)
class ReaderFailed:
    reason: ReaderFailure


def reader_failure_from_fetch(reason: str) -> ReaderFailure:
    if reason in ("site_refused", "host_not_allowed", "blocked_address"):
        return "blocked"
    if reason in ("timeout", "not_found", "robots_disallowed"):
        return cast("ReaderFailure", reason)
    if reason in ("too_large", "bad_content_type", "too_many_redirects"):
        return "format_changed"
    return "network"


_ENGLISH_SUBTITLE = re.compile(r"^(eng(-us)?|en)([-_]|\Z)", re.I | re.A)
_TIKTOK_DATA = re.compile(
    r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>([\s\S]*?)<\/script>',
    re.I | re.A,
)


@dataclass(frozen=True, slots=True)
class TikTokPage:
    text: str
    subtitle_url: str | None


def parse_tiktok_page(html: str) -> TikTokPage | ReaderFailed:
    """``parseTikTokPage``: the caption and the subtitle track (English first)."""
    try:
        return _parse_tiktok_page(html)
    except Exception:
        return ReaderFailed("format_changed")


def _parse_tiktok_page(html: str) -> TikTokPage | ReaderFailed:
    match = _TIKTOK_DATA.search(html)
    if not match or not match.group(1):
        return ReaderFailed("format_changed")
    try:
        data = js_json_parse(match.group(1))
    except ValueError:
        return ReaderFailed("format_changed")
    struct: Any = data
    for key in ("__DEFAULT_SCOPE__", "webapp.video-detail", "itemInfo", "itemStruct"):
        struct = _prop(struct, key)
        if not _js_truthy(struct) or not _is_js_object(struct):
            return ReaderFailed("format_changed")
    desc_raw = _prop(struct, "desc")
    desc = js_trim(desc_raw) if isinstance(desc_raw, str) else ""
    video = _prop(struct, "video")
    tracks: list[tuple[str, str]] = []
    infos = _prop(video, "subtitleInfos")
    for info in cast("list[Any]", infos) if isinstance(infos, list) else []:
        url = _prop(info, "Url")
        if isinstance(url, str) and js_trim(url):
            lang = _prop(info, "LanguageCodeName")
            tracks.append((to_js_string("" if lang is None else lang), js_trim(url)))
    captions = _prop(_prop(video, "claInfo"), "captionInfos")
    for info in cast("list[Any]", captions) if isinstance(captions, list) else []:
        url = _prop(info, "url")
        if isinstance(url, str) and js_trim(url):
            lang = _prop(info, "language")
            tracks.append((to_js_string("" if lang is None else lang), js_trim(url)))
    subtitle_url = None
    if tracks:
        english = next((t for t in tracks if _ENGLISH_SUBTITLE.search(t[0])), tracks[0])
        subtitle_url = english[1]
    if not desc and not subtitle_url:
        return ReaderFailed("empty")
    return TikTokPage(desc, subtitle_url)


_VTT_META = [
    re.compile(p, re.I | re.A)
    for p in (
        "^WEBVTT",
        "^X-TIMESTAMP-MAP=",
        rf"^REGION([{_WS}]|\Z)",
        rf"^NOTE([{_WS}]|\Z)",
        rf"^STYLE([{_WS}]|\Z)",
    )
]
_VTT_TAG = re.compile("<[^<>]*>")


def _vtt_metadata_block(block: str) -> bool:
    if "-->" in block:
        return False
    first = next((t for t in (js_trim(x) for x in block.split("\n")) if t), None)
    if not first:
        return True
    return any(p.search(first) for p in _VTT_META)


def web_vtt_to_text(vtt: str) -> str:
    """``webVttToText``: each cue's text on its own line, tags stripped, repeats
    dropped."""
    normalized = vtt.replace("\r\n", "\n").replace("\r", "\n")
    cues: list[str] = []
    for block in re.split("\n\n+", normalized):
        if not js_trim(block) or _vtt_metadata_block(block):
            continue
        lines = block.split("\n")
        i = 0
        while i < len(lines) and not js_trim(lines[i]):
            i += 1
        if i >= len(lines):
            continue
        if re.search(r"^[0-9]+\Z", js_trim(lines[i])):
            following = next((x for x in lines[i + 1 :] if js_trim(x)), None)
            if following is not None and "-->" in following:
                i += 1
        timing = next((n for n in range(i, len(lines)) if "-->" in lines[n]), -1)
        if timing == -1:
            continue
        text = " ".join(x for x in lines[timing + 1 :] if js_trim(x))
        # Strip tags until none are left, so "<<c>script>" cannot reassemble one.
        passes = 0
        while passes < 5 and _VTT_TAG.search(text):
            text = _VTT_TAG.sub("", text)
            passes += 1
        text = js_trim(decode_recipe_html_entities(text))
        if text:
            cues.append(text)
    deduped: list[str] = []
    for cue in cues:
        if not deduped or deduped[-1] != cue:
            deduped.append(cue)
    collapsed = (js_trim(_collapse_space(cue)) for cue in deduped)
    return "\n".join(cue for cue in collapsed if cue)


def facebook_oembed_endpoint(url: str) -> str | None:
    """``facebookOembedEndpoint``: ``oembed_video`` or ``oembed_post`` for a link
    Facebook's tokenless oEmbed reads, or None (``unsupported_link``)."""
    parsed = whatwg_url.parse(url)
    if parsed is None:
        return None
    host = parsed.host.lower()
    path = parsed.pathname.lower()
    if host in ("fb.watch", "fb.me") or host.endswith((".fb.watch", ".fb.me")):
        return "oembed_video"
    if not host_matches(host, "facebook.com") and not host_matches(host, "fb.com"):
        return None
    if "/groups/" in path:
        return None
    if any(
        p in path
        for p in ("/videos/", "/reel/", "/reels/", "/watch", "/share/v/", "/share/r/")
    ):
        return "oembed_video"
    if any(
        p in path
        for p in ("/posts/", "/permalink.php", "/photo", "/story.php", "/share/p/")
    ):
        return "oembed_post"
    return None


_FB_OPEN = re.compile(
    r'<blockquote[^>]*class="[^"]*\bfb-xfbml-parse-ignore\b[^"]*"[^>]*>', re.I | re.A
)


def _outer_facebook_blockquote(html: str) -> str | None:
    opened = _FB_OPEN.search(html)
    if not opened:
        return None
    start = opened.end()
    lower = html.lower()
    depth = 1
    i = start
    while i < len(html) and depth > 0:
        next_open = lower.find("<blockquote", i)
        next_close = lower.find("</blockquote>", i)
        if next_close == -1:
            return None
        if next_open != -1 and next_open < next_close:
            depth += 1
            i = next_open + 1
            continue
        depth -= 1
        if depth == 0:
            return html[start:next_close]
        i = next_close + 1
    return None


def _facebook_blockquote_text(inner: str) -> str:
    stripped = re.sub(
        rf"[{_WS}]*Posted by[{_WS}]+(?:<a\b[^>]*>[\s\S]*?<\/a>[{_WS}]*)+on[\s\S]*\Z",
        "",
        inner,
        count=1,
        flags=re.I | re.A,
    )
    stripped = js_trim(
        re.sub(
            rf"[{_WS}]*A post shared by[\s\S]*\Z",
            "",
            stripped,
            count=1,
            flags=re.I | re.A,
        )
    )
    first_p = re.search(rf"<p[{_WS}>]", stripped, re.I | re.A)
    prefix = stripped[: first_p.start() if first_p else len(stripped)]
    title_match = re.search(
        rf"^[{_WS}]*<a\b[^>]*>([\s\S]*?)<\/a>[{_WS}]*\Z", prefix, re.I | re.A
    )
    title = (
        decode_recipe_html_entities(js_trim(title_match.group(1)))
        if title_match and title_match.group(1)
        else ""
    )
    paragraphs: list[str] = []
    for p_match in re.finditer(r"<p[^>]*>([\s\S]*?)<\/p>", stripped, re.I | re.A):
        # Keep <br> line breaks: captions put one ingredient per line.
        lines = re.split(rf"<br[{_WS}]*\/?>", p_match.group(1), flags=re.I | re.A)
        text = "\n".join(js_trim(decode_recipe_html_entities(x)) for x in lines)
        text = js_trim(re.sub("\n{3,}", "\n\n", text))
        if text:
            paragraphs.append(text)
    body = js_trim("\n".join(paragraphs))
    if not body and title:
        body = title
    elif title and body and not body.startswith(title):
        body = f"{title}\n{body}"
    return js_trim(body)


def parse_facebook_oembed(json_text: str) -> ReaderRead | ReaderFailed:
    """``parseFacebookOembed``: the caption from tokenless oEmbed's fallback markup."""
    try:
        try:
            payload = js_json_parse(json_text)
        except ValueError:
            return ReaderFailed("format_changed")
        if not _js_truthy(payload) or not _is_js_object(payload):
            return ReaderFailed("format_changed")
        html = _prop(payload, "html")
        if not isinstance(html, str) or not js_trim(html):
            return ReaderFailed("format_changed")
        inner = _outer_facebook_blockquote(html)
        if not inner:
            return ReaderFailed("format_changed")
        body = _facebook_blockquote_text(inner)
        return ReaderRead(body, None) if body else ReaderFailed("empty")
    except Exception:
        return ReaderFailed("format_changed")


def facebook_graph_oembed_url(endpoint: str, link: str) -> str:
    encoded = urllib.parse.quote(link, safe="-_.!~*'()")
    return f"https://graph.facebook.com/v27.0/{endpoint}?url={encoded}"


async def _read_tiktok(
    fetcher: safe_fetch.SafeFetcher, url: str
) -> ReaderRead | ReaderFailed:
    page = await fetcher.fetch_page(
        url,
        accept=["text/html"],
        check_robots=True,
        allowed_hosts=TIKTOK_PAGE_ALLOWED_HOSTS,
    )
    if isinstance(page, safe_fetch.FetchFailed):
        return ReaderFailed(reader_failure_from_fetch(page.reason))
    parsed = parse_tiktok_page(page.body)
    if isinstance(parsed, ReaderFailed):
        return parsed
    if not parsed.subtitle_url:
        return ReaderRead(parsed.text, None)
    sub = await fetcher.fetch_page(
        parsed.subtitle_url,
        accept=["text/vtt", "text/plain", "application/octet-stream"],
        check_robots=True,
        allowed_hosts=TIKTOK_SUBTITLE_ALLOWED_HOSTS,
    )
    if isinstance(sub, safe_fetch.FetchFailed):
        return ReaderRead(parsed.text, None)
    try:
        transcript = web_vtt_to_text(sub.body)
    except Exception:
        return ReaderRead(parsed.text, None)
    return ReaderRead(parsed.text, transcript or None)


async def _read_facebook(
    fetcher: safe_fetch.SafeFetcher, url: str
) -> ReaderRead | ReaderFailed:
    endpoint = facebook_oembed_endpoint(url)
    if endpoint is None:
        return ReaderFailed("unsupported_link")
    # Tokenless Graph oEmbed is an API endpoint, not a web page: no robots.txt.
    res = await fetcher.fetch_page(
        facebook_graph_oembed_url(endpoint, url),
        accept=["application/json", "text/javascript"],
        check_robots=False,
        allowed_hosts=FACEBOOK_GRAPH_ALLOWED_HOSTS,
    )
    if isinstance(res, safe_fetch.FetchFailed):
        return ReaderFailed(reader_failure_from_fetch(res.reason))
    return parse_facebook_oembed(res.body)


async def read_social_post(
    fetcher: safe_fetch.SafeFetcher, reader: str, url: str
) -> ReaderRead | ReaderFailed:
    """``readTikTok`` / ``readFacebook``: any throw is ``format_changed``."""
    try:
        if reader == "tiktok":
            return await _read_tiktok(fetcher, url)
        return await _read_facebook(fetcher, url)
    except Exception:
        return ReaderFailed("format_changed")


# ---------------------------------------------------------------------------
# Fetch memory (``fetch-memory.ts``): a host that refused us (401, 403, 429) is
# not asked again for 7 days, a 404 link for 30, a 410 link never. Python reads
# Postgres every time: TS's per-process cache is only a speed-up, and a cache in
# either server would hide the other server's writes.

REFUSAL_DAYS = 7
DEAD_404_DAYS = 30


def normalize_memory_host(host: str) -> str:
    """``normalizeMemoryHost``: lowercase, no trailing dot, no leading ``www.``."""
    h = js_trim(host).lower().removesuffix(".")
    return h[4:] if h.startswith("www.") else h


def dead_link_hash(cleaned_url: str) -> str:
    return hashlib.sha256(to_usv(cleaned_url).encode("utf-8")).hexdigest()


def _memory_failed(label: str, err: Exception) -> None:
    logger.error("[fetch-memory] %s: %s", label, err)


# ---------------------------------------------------------------------------
# Importing a link or pasted text (``recipe-import.ts``).

RecipeImportStatus = Literal[
    "imported", "unverified_needs_review", "paste_needed", "no_recipe_in_text",
    "no_recipe_on_page", "robots_disallowed", "site_refused", "not_found",
    "timeout", "duplicate", "invalid_link",
]  # fmt: skip


@dataclass(frozen=True, slots=True)
class ImportSource:
    kind: str
    url: str | None
    label: str


@dataclass(frozen=True, slots=True)
class ImportOutcome:
    """``RecipeImportOutcome``."""

    status: RecipeImportStatus
    recipe_id: str | None = None
    recipe_name: str | None = None
    verification: Verification | None = None
    draft_expires_at: str | None = None
    problems: tuple[Problem, ...] = ()
    source: ImportSource | None = None
    unresolved_lines: tuple[str, ...] = ()
    reader_failure: str | None = None
    from_memory: bool = False
    remembered_until: str | None = None


IMPORT_MESSAGES: dict[str, tuple[str, str | None]] = {
    "imported": ("Imported {name} from {site} as a draft.", "Save it to keep it."),
    "unverified_needs_review": ("Imported as a draft: {count} need checking.", None),
    "unverified_needs_review_one": (
        "Imported as a draft: {count} needs checking.",
        None,
    ),
    "paste_needed": ("Paste the {platform} caption below.", None),
    "paste_needed_site": ("Paste the recipe from {site} below.", None),
    "paste_needed_reader": ("Paste the {platform} caption below.", "{reason}"),
    "no_recipe_in_text": (
        "This caption doesn't contain a recipe.",
        "If it's in the photos, type it in or send a screenshot to your agent.",
    ),
    "no_recipe_on_page": (
        "This page doesn't publish its recipe in a form we can read.",
        "Paste the recipe instead.",
    ),
    "robots_disallowed": (
        "This site asks apps not to read this page.",
        "Paste the recipe instead.",
    ),
    "site_refused": ("The site refused the request.", "Paste the recipe instead."),
    "site_refused_recent": (
        "This site refused Foodable recently.",
        "Paste the recipe instead.",
    ),
    "not_found": ("That page doesn't exist anymore.", None),
    "not_found_recent": ("That page doesn't exist anymore.", None),
    "timeout": ("The page took too long to respond.", None),
    "invalid_link": ("That doesn't look like a web link.", None),
    # TOASTS["recipes.import.duplicate"]: the one outcome that is also a toast.
    "duplicate": ("You already imported this.", None),
}
RECIPE_LINK_READER_PAUSED_WEB_MESSAGE = (
    "Recipe link reading is paused. Paste the recipe instead."
)
RECIPE_LINK_READER_PAUSED_AGENT_MESSAGE = (
    "Recipe link reading is paused. Ask the user to paste the recipe text and call "
    "import_recipe_from_url again with the text parameter."
)
IMPORT_LIMITS = {
    "recipe_name": 80,
    "food_name": 120,
    "note": 500,
    "instructions": 20_000,
    "source_text": 20_000,
    "credit": 120,
    "max_yield": 1000,
    "max_minutes": 10_080,
}
_SOCIAL_KINDS = frozenset(
    ("instagram", "facebook", "threads", "tiktok", "pinterest", "youtube")
)
_PASTE_STEP_STATUSES = frozenset(
    (
        "paste_needed",
        "no_recipe_in_text",
        "no_recipe_on_page",
        "robots_disallowed",
        "site_refused",
    )
)


def outcome_from_fetch_failure(reason: str) -> RecipeImportStatus:
    if reason in ("robots_disallowed", "site_refused", "not_found", "timeout"):
        return cast("RecipeImportStatus", reason)
    if reason == "network_error":
        return "timeout"
    if reason in ("invalid_link", "blocked_address", "host_not_allowed"):
        return "invalid_link"
    if reason in ("too_large", "bad_content_type"):
        return "no_recipe_on_page"
    return "site_refused"  # http_error, too_many_redirects


def import_review_count(problems: Sequence[Problem]) -> str:
    ingredient_ids: set[str] = set()
    loose = 0
    for problem in problems:
        if problem.code in (
            "ingredient_no_food",
            "ingredient_no_amount",
            "ingredient_no_macros",
        ):
            if problem.ingredient_id:
                ingredient_ids.add(problem.ingredient_id)
            else:
                loose += 1
    total = len(ingredient_ids) + loose
    if total > 0:
        return "1 ingredient" if total == 1 else f"{total} ingredients"
    lines = sum(1 for p in problems if p.code == "unresolved_lines")
    if lines > 0:
        return "1 line" if lines == 1 else f"{lines} lines"
    codes = {p.code for p in problems}
    if "no_instructions" in codes:
        return "the steps"
    if "no_name" in codes:
        return "the name"
    if "no_ingredients" in codes:
        return "the ingredients"
    return "1 problem" if len(problems) == 1 else f"{len(problems)} problems"


def import_outcome_message_key(outcome: ImportOutcome) -> str:
    if outcome.from_memory and outcome.status == "site_refused":
        return "site_refused_recent"
    if outcome.from_memory and outcome.status == "not_found":
        return "not_found_recent"
    if outcome.status == "unverified_needs_review":
        count = import_review_count(outcome.problems)
        singular = count in ("1 ingredient", "1 line", "the name", "1 problem")
        return "unverified_needs_review_one" if singular else "unverified_needs_review"
    if outcome.status == "paste_needed":
        if outcome.reader_failure:
            return "paste_needed_reader"
        if outcome.source is not None and outcome.source.kind == "website":
            return "paste_needed_site"
    return outcome.status


def import_outcome_parts(outcome: ImportOutcome) -> tuple[str, str | None]:
    """``importOutcomeParts``: the headline, and the reason or next step."""
    headline, reason = IMPORT_MESSAGES[import_outcome_message_key(outcome)]
    params: dict[str, str] = {}
    if outcome.recipe_name:
        params["name"] = outcome.recipe_name
    if outcome.source is not None and outcome.source.label:
        params["site"] = params["platform"] = outcome.source.label
    if outcome.status == "unverified_needs_review":
        params["count"] = import_review_count(outcome.problems)
    if outcome.reader_failure:
        params["reason"] = outcome.reader_failure

    def fill(template: str) -> str:
        return re.sub(
            r"\{([a-z_][a-z0-9_]*)\}",
            lambda m: params.get(m.group(1), m.group(0)),
            template,
            flags=re.I | re.A,
        )

    filled = fill(reason) if reason else ""
    return fill(headline), filled or None


def import_outcome_message(outcome: ImportOutcome) -> str:
    headline, reason = import_outcome_parts(outcome)
    return f"{headline} {reason}" if reason else headline


def import_outcome_shows_paste_step(status: str) -> bool:
    return status in _PASTE_STEP_STATUSES


def import_analytics_outcome(status: str | None) -> tuple[bool, str | None]:
    """``importRecipeFromUrlAnalyticsOutcome``."""
    ok = status in (
        "imported", "unverified_needs_review", "duplicate", "paste_needed", "no_recipe_in_text"
    )  # fmt: skip
    return (True, None) if ok else (False, "recipe_import")


def _clip(text: str, limit: int) -> str:
    """``clip``: at most ``limit`` UTF-16 units, cut with "…". A cut through an
    emoji leaves its lone first half, as JS's ``slice`` does (``core/db`` writes it
    as U+FFFD, as Bun.sql does)."""
    if js_length(text) <= limit:
        return text
    units = text.encode("utf-16-le", "surrogatepass")[: (limit - 1) * 2]
    head = units.decode("utf-16-le", "surrogatepass")
    return head.rstrip(JS_WHITESPACE) + "…"


def _has_letter_or_digit(text: str | None) -> bool:
    return bool(_LETTER_OR_NUMBER.search(text or ""))


def _bounded_minutes(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    minutes = math_round(value)
    return minutes if 0 <= minutes <= IMPORT_LIMITS["max_minutes"] else None


@dataclass(frozen=True, slots=True)
class PreparedImport:
    name: str
    yield_portions: float
    instructions: str | None
    prep_minutes: float | None
    cook_minutes: float | None
    items: list[ParsedIngredient]
    unresolved: list[str]
    # The lines as they were given, to put the unresolved ones back in order.
    sequence: tuple[str, ...] = ()


def in_given_order[T](
    items: Sequence[T], sequence: Sequence[str], line_of: Callable[[T], str]
) -> list[T]:
    """``items`` in the order ``sequence`` has their lines (the nth item whose line is
    a text takes the nth place that text has); an item whose line it does not have
    comes last, as it came."""
    places: dict[str, list[int]] = {}
    for index, given in enumerate(sequence):
        places.setdefault(given, []).append(index)
    keyed: list[tuple[int, int, T]] = []
    for n, item in enumerate(items):
        left = places.get(line_of(item))
        keyed.append((left.pop(0) if left else len(sequence), n, item))
    keyed.sort(key=lambda entry: entry[:2])
    return [item for _, _, item in keyed]


def prepare_imported_recipe(
    *,
    name: str | None,
    fallback_name: str,
    yield_portions: float | None,
    steps: Sequence[str],
    prep_minutes: float | None,
    cook_minutes: float | None,
    parsed: ParsedIngredientLines,
) -> PreparedImport:
    """``prepareImportedRecipe``: what a page or caption gave, clamped to what the
    editors and the database accept. A blank name or a non-positive amount sends
    its line to unresolved."""
    raw_name = js_trim(name) if name else ""
    title = _clip(
        raw_name if _has_letter_or_digit(raw_name) else fallback_name,
        IMPORT_LIMITS["recipe_name"],
    )
    portions = (
        math_round(yield_portions)
        if yield_portions is not None
        and math.isfinite(yield_portions)
        and 1 <= yield_portions <= IMPORT_LIMITS["max_yield"]
        else 1.0
    )
    joined = "\n".join(s for s in (js_trim(step) for step in steps) if s)
    unresolved = list(parsed.unresolved)
    items: list[ParsedIngredient] = []
    for item in parsed.items:
        item_name = js_trim(item.name)
        if not _has_letter_or_digit(item_name) or (
            item.quantity is not None and not item.quantity.amount > 0
        ):
            unresolved.append(item.line)
            continue
        items.append(
            replace(
                item,
                name=_clip(item_name, IMPORT_LIMITS["food_name"]),
                note=None
                if item.note is None
                else _clip(item.note, IMPORT_LIMITS["note"]),
            )
        )
    return PreparedImport(
        name=title,
        yield_portions=portions,
        instructions=_clip(joined, IMPORT_LIMITS["instructions"]) if joined else None,
        prep_minutes=_bounded_minutes(prep_minutes),
        cook_minutes=_bounded_minutes(cook_minutes),
        items=items,
        unresolved=unresolved,
        sequence=tuple(parsed.sequence),
    )


def _import_text(text: str | None, limit: int) -> str | None:
    trimmed = js_trim(text) if text else ""
    return _clip(trimmed, limit) if trimmed else None


@dataclass(frozen=True, slots=True)
class ImportMeta:
    source_kind: str
    source_url: str | None
    source_text: str | None
    source_text_origin: str | None
    transcript: str | None
    credit: str | None


async def _save_imported_recipe(
    actor: Actor,
    household_id: str,
    creator_id: str,
    prepared: PreparedImport,
    meta: ImportMeta,
    source: ImportSource | None,
) -> ImportOutcome:
    """``saveImportedRecipe``: the draft, its import row and its lines in one
    transaction, then the check. A rule the input breaks is ``no_recipe_on_page``
    and leaves nothing behind."""
    # Read once, before the transaction (see ``import_recipe_from_text``).
    strict = await foods.strict_macros_on(household_id)
    try:
        async with run(actor) as tx:
            db = Db(actor, tx)
            store = FoodsStore(tx)

            made = foods.ImportMade()

            async def resolve_items() -> list[tuple[Any, Food | None]]:
                found = await foods.resolve_import_foods(
                    store,
                    household_id,
                    [
                        foods.ImportWant(
                            item.name, strict and item.quantity is not None
                        )
                        for item in prepared.items
                    ],
                    made,
                    strict=strict,
                )
                return list(zip(prepared.items, found, strict=True))

            await hold_import_names(
                tx, household_id, (item.name for item in prepared.items)
            )
            resolved = await hold_resolved_foods(
                tx,
                household_id,
                resolve_items,
                lambda got: (f.id for _, f in got if f is not None),
            )
            # With ``strict-macros`` on, a measured line no food stands on stays as the
            # text it came as, with the lines the page could not read. Each line comes
            # with what it was (the line as the page gave it, and what it was read as
            # when it was read). When there is a not-found line they go in the page's
            # order, by the line as given; without one the unreadable lines stay in the
            # order they were read in. Only then is a line cut, so two lines that are
            # cut to one text are still two lines, each with its own kind and read.
            not_found = [item for item, food in resolved if food is None]
            kept: list[tuple[str, Any]] = [
                *((line, None) for line in prepared.unresolved),
                *((item.line, item) for item in not_found),
            ]
            if not_found:
                kept = in_given_order(kept, prepared.sequence, lambda entry: entry[0])
            unresolved = tuple(cut_to_a_line_the_check_takes(line) for line, _ in kept)
            resolved = [(item, food) for item, food in resolved if food is not None]
            recipe = await create_recipe(
                db,
                household_id=household_id,
                creator_id=creator_id,
                name=prepared.name,
                yield_portions=prepared.yield_portions,
                instructions=prepared.instructions,
                source_url=meta.source_url,
                prep_minutes=prepared.prep_minutes,
                cook_minutes=prepared.cook_minutes,
                verification="unverified",
                draft_expires_at=draft_expiry_from(clock.now_ms()),
            )
            await db.upsert_import(
                RecipeImport(
                    recipe_id=recipe.id,
                    household_id=household_id,
                    source_kind=meta.source_kind,
                    source_url=meta.source_url,
                    source_text=meta.source_text,
                    source_text_origin=meta.source_text_origin,
                    transcript=meta.transcript,
                    credit=meta.credit,
                    unresolved_lines=unresolved,
                    problems=tuple(
                        unreadable_problem(text)
                        if item is None
                        else not_found_problem(text, parsed_line_read(item))
                        for text, (_, item) in zip(unresolved, kept, strict=True)
                    ),
                    dismissed_mentions=(),
                    imported_at=now_iso(),
                )
            )
            for index, (item, food) in enumerate(resolved):
                await db.insert_ingredient(
                    Ingredient(
                        id=new_id(),
                        household_id=household_id,
                        recipe_id=recipe.id,
                        display_name=food.name,
                        quantity=None
                        if item.quantity is None
                        else Quantity(
                            item.quantity.amount,
                            stored_food_unit(item.quantity.unit, food.default_unit),
                        ),
                        food_id=food.id,
                        sort_order=index,
                        note=item.note,
                    )
                )
            problems, verification = await recheck_recipe(db, household_id, recipe.id)
    except RecipeInputError, foods.FoodsInputError:
        return ImportOutcome("no_recipe_on_page", source=source)
    return ImportOutcome(
        "unverified_needs_review" if problems else "imported",
        recipe_id=recipe.id,
        recipe_name=recipe.name,
        verification=verification,
        draft_expires_at=recipe.draft_expires_at,
        problems=tuple(problems),
        source=source,
        unresolved_lines=unresolved,
    )


def _parse_caption(
    source_text: str, transcript: str | None, fallback: str
) -> ParsedRecipeText:
    parsed = parse_recipe_text(source_text, fallback)
    if not parsed.has_recipe and transcript and js_trim(transcript):
        parsed = parse_recipe_text(transcript, fallback)
    return parsed


def _prepare_caption(parsed: ParsedRecipeText, fallback: str) -> PreparedImport:
    return prepare_imported_recipe(
        name=parsed.name,
        fallback_name=fallback,
        yield_portions=parsed.yield_portions,
        steps=parsed.steps,
        prep_minutes=None,
        cook_minutes=None,
        parsed=ParsedIngredientLines(
            parsed.ingredients, parsed.unresolved, parsed.sequence
        ),
    )


@dataclass(frozen=True, slots=True)
class _Link:
    """What every branch of a link import shares."""

    actor: Actor
    household_id: str
    creator_id: str
    cleaned: str
    info: RecipeSourceInfo
    credit: str | None

    @property
    def source(self) -> ImportSource:
        return ImportSource(self.info.kind, self.cleaned, self.info.label)


async def _import_caption(
    link: _Link, source_text: str, origin: str, transcript: str | None = None
) -> ImportOutcome:
    """``importFromParsedCaption``: a social post's caption (or subtitles)."""
    fallback = f"{link.info.label} recipe"
    parsed = _parse_caption(source_text, transcript, fallback)
    if not parsed.has_recipe:
        return ImportOutcome("no_recipe_in_text", source=link.source)
    return await _save_imported_recipe(
        link.actor,
        link.household_id,
        link.creator_id,
        _prepare_caption(parsed, fallback),
        ImportMeta(
            link.info.kind, link.cleaned, source_text, origin, transcript, link.credit
        ),
        link.source,
    )


async def _import_website_text(
    link: _Link, source_text: str, origin: str
) -> ImportOutcome:
    """A website's recipe as the person pasted it."""
    parsed = parse_recipe_text(source_text, link.info.label)
    if not parsed.has_recipe:
        return ImportOutcome("no_recipe_in_text", source=link.source)
    return await _save_imported_recipe(
        link.actor,
        link.household_id,
        link.creator_id,
        _prepare_caption(parsed, link.info.label),
        ImportMeta("website", link.cleaned, source_text, origin, None, link.credit),
        link.source,
    )


_READER_BY_KIND = {"tiktok": "tiktok", "facebook": "facebook"}


async def _try_social_reader(
    link: _Link, fetcher: safe_fetch.SafeFetcher, readers: Mapping[str, bool]
) -> ImportOutcome | str | None:
    """``trySocialReader``: the imported outcome, or the paste step's reason (None
    when no reader is on for this platform)."""
    reader = _READER_BY_KIND.get(link.info.kind)
    if reader is None or not readers.get(reader):
        return None
    result = await read_social_post(fetcher, reader, link.cleaned)
    at = iso_string(clock.now_ms())
    if isinstance(result, ReaderFailed):
        async with run(link.actor) as tx:
            await repo.record_reader_failure(
                tx, link.household_id, reader, at, result.reason
            )
        return reader_failure_sentence(reader, result.reason)
    caption = js_trim(result.text)
    transcript = js_trim(result.transcript) if result.transcript is not None else None
    if not caption and not transcript:
        async with run(link.actor) as tx:
            await repo.record_reader_failure(tx, link.household_id, reader, at, "empty")
        return reader_failure_sentence(reader, "empty")
    async with run(link.actor) as tx:
        await repo.record_reader_success(tx, link.household_id, reader, at)
    # The read worked; with no recipe in the caption or subtitles, offer the
    # paste step rather than an empty draft (it is usually in the photos).
    if not _parse_caption(caption, transcript, "recipe").has_recipe:
        return reader_no_recipe_sentence(reader)
    return await _import_caption(link, caption or transcript or "", "read", transcript)


async def _import_from_fetch(
    link: _Link,
    fetcher: safe_fetch.SafeFetcher,
    *,
    retry: bool,
    now_ms: float,
    memory_host: str,
) -> ImportOutcome:
    """``importWebsiteFromFetch``: fetch memory, robots.txt, the page, its JSON-LD."""
    now = iso_string(now_ms)
    url_hash = dead_link_hash(link.cleaned)
    if not retry:
        refusal: dict[str, Any] | None = None
        try:
            async with run(link.actor) as tx:
                refusal = await repo.get_refusal(
                    tx, link.household_id, memory_host, now
                )
        except Exception as err:
            _memory_failed("get refusal", err)
        if refusal:
            return ImportOutcome(
                "site_refused",
                source=link.source,
                from_memory=True,
                remembered_until=str(refusal["expires_at"]),
            )
        dead: dict[str, Any] | None = None
        try:
            async with run(link.actor) as tx:
                dead = await repo.get_dead_link(tx, link.household_id, url_hash, now)
        except Exception as err:
            _memory_failed("get dead link", err)
        if dead:
            expires = dead["expires_at"]
            return ImportOutcome(
                "not_found",
                source=link.source,
                from_memory=True,
                remembered_until=None if expires is None else str(expires),
            )

    if not await fetcher.robots_allows(link.cleaned):
        return ImportOutcome("robots_disallowed", source=link.source)
    fetched = await fetcher.fetch_page(
        link.cleaned, accept=["text/html", "application/xhtml+xml"]
    )
    if isinstance(fetched, safe_fetch.FetchFailed):
        status = fetched.status
        if fetched.reason == "site_refused" and status in (401, 403, 429):
            final_host = memory_host if fetched.host is None else fetched.host
            try:
                async with run(link.actor) as tx:
                    expires = iso_string(now_ms + REFUSAL_DAYS * _DAY_MS)
                    await repo.record_refusal(
                        tx, link.household_id, final_host, status, now, expires
                    )
                async with run(link.actor) as tx:
                    if final_host != memory_host:
                        await repo.record_refusal(
                            tx, link.household_id, memory_host, status, now, expires
                        )
            except Exception as err:
                _memory_failed("record refusal", err)
        if fetched.reason == "not_found" and status in (404, 410):
            try:
                async with run(link.actor) as tx:
                    await repo.record_dead_link(
                        tx,
                        link.household_id,
                        url_hash,
                        link.cleaned,
                        status,
                        now,
                        None
                        if status == 410
                        else iso_string(now_ms + DEAD_404_DAYS * _DAY_MS),
                    )
            except Exception as err:
                _memory_failed("record dead link", err)
        return ImportOutcome(
            outcome_from_fetch_failure(fetched.reason), source=link.source
        )

    if retry:
        # A retry that got through shows the redirect host serves us again.
        final = whatwg_url.parse(fetched.url)
        final_host = normalize_memory_host(final.host) if final else memory_host
        if final_host != memory_host:
            try:
                async with run(link.actor) as tx:
                    await repo.clear_refusal(tx, link.household_id, final_host)
            except Exception as err:
                _memory_failed("clear redirect host", err)

    jsonld = read_recipe_jsonld(fetched.body)
    if jsonld is None:
        return ImportOutcome("no_recipe_on_page", source=link.source)
    prepared = prepare_imported_recipe(
        name=jsonld.name,
        fallback_name=link.info.label,
        yield_portions=jsonld.yield_portions,
        steps=jsonld.instructions,
        prep_minutes=jsonld.prep_minutes,
        cook_minutes=jsonld.cook_minutes,
        parsed=parse_ingredient_lines(jsonld.ingredients),
    )
    return await _save_imported_recipe(
        link.actor,
        link.household_id,
        link.creator_id,
        prepared,
        ImportMeta("website", link.cleaned, None, None, None, link.credit),
        link.source,
    )


async def import_recipe_from_url(
    actor: Actor,
    *,
    household_id: str,
    creator_id: str,
    url: str,
    fetcher: safe_fetch.SafeFetcher,
    readers: Mapping[str, bool],
    text: str | None = None,
    credit: str | None = None,
    text_origin: str = "pasted",
    retry: bool = False,
) -> ImportOutcome:
    """``importRecipeFromUrl``: a draft from a link, or why not.

    A link already imported is ``duplicate``. A social post imports its pasted
    caption, or an opt-in reader's read, or asks for the caption. A website imports
    the pasted text, or else its page's JSON-LD after fetch memory and robots.txt
    (a ``retry`` forgets the memory first and falls back to the text)."""
    validated = validate_recipe_link(url)
    if validated is None:
        return ImportOutcome("invalid_link")
    cleaned = clean_recipe_link(validated)
    now_ms = clock.now_ms()
    db = Db(actor)
    duplicate = await db.find_by_source_url(household_id, [cleaned, js_trim(url)])
    if duplicate is not None:
        # A draft's readiness comes from the check, so a duplicate of one carries
        # what is left to fix (a saved recipe has nothing left).
        problems: list[Problem] = []
        if is_draft(duplicate):
            problems = await verify_loaded_recipe(
                db,
                household_id,
                duplicate,
                await db.list_ingredients(household_id, duplicate.id),
                await db.get_import(household_id, duplicate.id),
            )
        stored = safe_source_url(duplicate.source_url)
        return ImportOutcome(
            "duplicate",
            recipe_id=duplicate.id,
            recipe_name=duplicate.name,
            verification=duplicate.verification,
            draft_expires_at=duplicate.draft_expires_at
            if is_draft(duplicate)
            else None,
            problems=tuple(problems),
            source=None
            if stored is None
            else ImportSource(
                recipe_source(stored).kind, stored.href, recipe_source(stored).label
            ),
        )

    info = recipe_source(validated)
    paste_only = info.paste_only
    link = _Link(
        actor,
        household_id,
        creator_id,
        cleaned,
        info,
        _import_text(credit, IMPORT_LIMITS["credit"]),
    )
    source_text = _import_text(text, IMPORT_LIMITS["source_text"])
    social = info.kind in _SOCIAL_KINDS or paste_only
    if source_text and not (retry and not social):
        if social:
            return await _import_caption(link, source_text, text_origin)
        return await _import_website_text(link, source_text, text_origin)

    if social:
        attempt = await _try_social_reader(link, fetcher, readers)
        if isinstance(attempt, ImportOutcome):
            return attempt
        return ImportOutcome("paste_needed", source=link.source, reader_failure=attempt)

    memory_host = normalize_memory_host(validated.host)
    if retry:
        try:
            async with run(actor) as tx:
                await repo.clear_refusal(tx, household_id, memory_host)
            async with run(actor) as tx:
                await repo.clear_dead_link(tx, household_id, dead_link_hash(cleaned))
        except Exception as err:
            _memory_failed("clear on retry", err)

    fetched = await _import_from_fetch(
        link, fetcher, retry=retry, now_ms=now_ms, memory_host=memory_host
    )
    if not source_text or not retry or fetched.status in (
        "imported", "unverified_needs_review", "duplicate"
    ):  # fmt: skip
        return fetched
    return await _import_website_text(link, source_text, text_origin)


async def import_recipe_from_shared_text(
    actor: Actor,
    *,
    household_id: str,
    creator_id: str,
    text: str,
    credit: str | None = None,
    text_origin: str = "shared",
) -> ImportOutcome:
    """``importRecipeFromSharedText``: a draft from text with no link."""
    source_text = _import_text(text, IMPORT_LIMITS["source_text"])
    if not source_text:
        return ImportOutcome("no_recipe_in_text")
    parsed = parse_recipe_text(source_text, "Shared recipe")
    if not parsed.has_recipe:
        return ImportOutcome("no_recipe_in_text")
    return await _save_imported_recipe(
        actor,
        household_id,
        creator_id,
        _prepare_caption(parsed, "Shared recipe"),
        ImportMeta(
            "text",
            None,
            source_text,
            text_origin,
            None,
            _import_text(credit, IMPORT_LIMITS["credit"]),
        ),
        ImportSource("text", None, "Recipe text"),
    )


def link_import_paused(text: str | None, reader_enabled: bool) -> bool:
    """``linkImportPaused``: pasted text never reaches the network, so it still
    imports while the reader is switched off."""
    return not reader_enabled and js_trim(text or "") == ""


def paused_import_outcome(url: str) -> ImportOutcome:
    """``buildRecipeLinkReaderPausedOutcome``."""
    validated = validate_recipe_link(url)
    if validated is None:
        return ImportOutcome("paste_needed")
    info = recipe_source(validated)
    return ImportOutcome(
        "paste_needed",
        source=ImportSource(info.kind, clean_recipe_link(validated), info.label),
    )


async def recipe_link_reader_enabled(household_id: str) -> bool:
    return await feature_flags.is_enabled("recipe-link-reader", household_id)


async def recipe_import_fetcher(household_id: str) -> safe_fetch.SafeFetcher:
    """``recipeImportFetcher``: the shared fetcher, or one that reads nothing while
    the ``recipe-link-reader`` kill switch is off."""
    if not await recipe_link_reader_enabled(household_id):
        return _DISABLED_FETCHER
    return shared_recipe_fetcher()


_DISABLED_FETCHER = safe_fetch.DisabledFetcher()


def import_outcome_wire(
    outcome: ImportOutcome, *, with_reason: bool = False
) -> dict[str, Any]:
    """The outcome's fields as the tool and REST answer them (``with_reason``: see
    ``problems_wire``)."""
    return {
        "status": outcome.status,
        "recipe_id": outcome.recipe_id,
        "recipe_name": outcome.recipe_name,
        "verification": outcome.verification,
        "problems": problems_wire(outcome.problems, with_reason=with_reason),
        "source": None
        if outcome.source is None
        else {
            "kind": outcome.source.kind,
            "url": outcome.source.url,
            "label": outcome.source.label,
        },
        "unresolved_lines": list(outcome.unresolved_lines),
        "reader_failure": outcome.reader_failure,
        "message": import_outcome_message(outcome),
        "from_memory": outcome.from_memory,
        "remembered_until": outcome.remembered_until,
    }


# ======== the web's recipe pages: their rows, and the writes the web made itself


@dataclass(frozen=True, slots=True)
class RecipeRowSet:
    """``/api/v1/recipes/recipe-rows``: the recipes and their ingredients, or one
    recipe's rows with its versions, portions and import; the viewer's favourites."""

    recipes: list[Recipe]
    ingredients: list[Ingredient]
    overrides: list[Override]
    portions: list[Portion]
    imports: list[RecipeImport]
    favourite_ids: list[str]
    # The viewer's Show AI switch, read in the same transaction as the rows.
    shows_ai: bool = False


async def recipe_rows(
    db: Db,
    household_id: str,
    user_id: str,
    recipe_id: str | None,
    *,
    ingredients: bool = True,
) -> RecipeRowSet:
    """Every recipe (saved by name, then the drafts by name) and every ingredient;
    with ``recipe_id``, that recipe alone (none when it is not the household's)."""
    async with db.tx() as tx:
        favourites = await repo.list_favourites(tx, household_id, user_id)
        shows_ai = await profile.shows_ai(tx, user_id)
        if recipe_id is None:
            saved = await repo.list_recipes(tx, household_id, "verified")
            drafts = await repo.list_recipes(tx, household_id, "unverified")
            lines = (
                await repo.list_household_ingredients(tx, household_id)
                if ingredients
                else []
            )
            return RecipeRowSet(
                [recipe_from_row(r) for r in [*saved, *drafts]],
                [ingredient_from_row(r) for r in lines],
                [],
                [],
                [],
                favourites,
                shows_ai,
            )
        row = await repo.get_recipe(tx, household_id, recipe_id)
        if row is None:
            return RecipeRowSet([], [], [], [], [], favourites, shows_ai)
        recipe = recipe_from_row(row)
        lines = await repo.list_ingredients(tx, household_id, recipe.id)
        overrides = await repo.list_overrides(tx, household_id, recipe.id)
        portions = await repo.list_portions(tx, household_id, [recipe.id])
        imported = await repo.get_import(tx, household_id, recipe.id)
    base = [ingredient_from_row(r) for r in lines]
    import_row = None if imported is None else import_from_row(imported)
    if import_row is not None:
        import_row = replace(
            import_row,
            problems=tuple(
                await problems_to_show(db, household_id, recipe, base, import_row)
            ),
        )
    return RecipeRowSet(
        [recipe],
        base,
        [override_from_row(r) for r in overrides],
        [portion_from_row(r) for r in portions],
        [] if import_row is None else [import_row],
        favourites,
        shows_ai,
    )


async def delete_saved_items(
    actor: Actor,
    household_id: str,
    raw_food_ids: Sequence[str],
    raw_recipe_ids: Sequence[str],
    user_id: str,
    is_owner: bool,
    notify: Notify,
) -> tuple[Literal["applied", "already"], int, list[str]]:
    """``bulkDeleteSavedItems`` with recipes: one transaction behind the batch lock,
    the foods archived and the recipes deleted as each row's Delete does. A food
    already archived counts as done, so a repeat of a mixed selection is
    ``already``; a batch mixing work with rows that are gone is refused whole, and
    so is one naming a recipe the member may not delete (a 422 with the single
    Delete's words: the list shows it in place, as TS did). Each recipe deleted
    tells the household once the batch has committed. The third answer names the
    foods archived and the plain foods they were filed under (read before the
    archive unfiles them), for the caller to tell the recipes once it commits."""
    food_ids = foods.parse_bulk_ids(raw_food_ids) if raw_food_ids else []
    recipe_ids = foods.parse_bulk_ids(raw_recipe_ids)
    queue = NotifyQueue(notify)
    async with run(actor) as tx:
        await advisory_xact_lock(tx, foods.bulk_lock_key(household_id, "saved-delete"))
        store = FoodsStore(tx)
        # The lock order puts a recipe row before any food (a member's ingredient
        # add holds the recipe, then key-share locks the food it names), so the
        # recipes are locked first, then the foods and their links.
        await repo.lock_recipes_for_delete(tx, household_id, recipe_ids)

        async def food_locks() -> dict[str, FoodLock]:
            # The foods archived, and those the recipes' lines and versions name
            # (key share, before the deletes' cascades touch those rows).
            named = await repo.foods_named_by_recipes(tx, household_id, recipe_ids)
            archived = (
                await foods.archive_locks(store, household_id, food_ids)
                if food_ids
                else {}
            )
            if archived:
                # With the plain foods each archive refreshes the fallback of, so no
                # ``update_food`` below takes one after a product.
                archived = await foods.with_plain_foods(store, household_id, archived)
            return widen_locks(archived, dict.fromkeys(named, "key share"))

        await foods.lock_foods_until_stable(store, household_id, food_locks)
        food_rows = (
            await foods.foods_by_ids(store, household_id, food_ids) if food_ids else {}
        )
        db = Db(actor, tx)
        recipe_rows: dict[str, Recipe] = {}
        for recipe_id in recipe_ids:
            recipe = await db.get_recipe(household_id, recipe_id)
            if recipe is not None:
                recipe_rows[recipe_id] = recipe
        todo: list[tuple[Literal["food", "recipe"], str]] = []
        unknown = 0
        for food_id in food_ids:
            food = food_rows.get(food_id)
            if food is None:
                unknown += 1
            elif food.archived_at is None:
                todo.append(("food", food_id))
        for recipe_id in recipe_ids:
            if recipe_id in recipe_rows:
                todo.append(("recipe", recipe_id))
            else:
                unknown += 1
        if not todo:
            return "already", 0, []
        if unknown:
            raise foods.FoodsInputError(foods.BULK_STALE)
        touched = foods.archived_family(
            food_rows[row_id] for kind, row_id in todo if kind == "food"
        )
        for kind, row_id in todo:
            if kind == "recipe":
                try:
                    assert_can_delete(recipe_rows[row_id], user_id, is_owner)
                except RecipeForbiddenError as err:
                    raise RecipeInputError(err.detail or "") from err
        # The foods in the order a batch of foods alone archives them in.
        archived = await foods.archive_order(
            household_id, [r for kind, r in todo if kind == "food"], food_rows
        )
        for row_id in archived:
            await foods.update_food(
                store, household_id, row_id, foods.FoodPatch(archived=True)
            )
        for kind, row_id in todo:
            if kind == "recipe":
                await delete_recipe(
                    db, household_id, row_id, user_id, is_owner, queue.notify
                )
    await queue.flush()
    return "applied", len(todo), touched


async def household_timezone(actor: Actor, household_id: str) -> str:
    """The zone the household's days are counted in (``householdClock``)."""
    config = await household.config_wire(actor, household_id)
    return str(config["effective_timezone"])


async def set_recipe_favourite(
    db: Db, household_id: str, user_id: str, recipe_id: str, on: bool
) -> None:
    """The star: ``on`` says which state to move to, so a double submit cannot
    flip it back. A draft is not in the list yet (409)."""
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None:
        raise ApiError(Code.not_found)
    if is_draft(recipe):
        raise ApiError(Code.conflict, RECIPE_DRAFT_REFUSAL)
    if not await db.set_favourite(household_id, user_id, recipe_id, on):
        raise ApiError(Code.not_found)


async def _flagged_mention(
    db: Db, household_id: str, recipe_id: str, key: str
) -> MentionWarning:
    """``flaggedMention``: the warning a key names, or why there is none."""
    recipe = await db.get_recipe(household_id, recipe_id)
    if recipe is None:
        raise RecipeInputError("Unknown recipe.")
    import_row = await db.get_import(household_id, recipe_id)
    if not import_row:
        raise RecipeInputError("This recipe has no step check.")
    ingredients = await db.list_ingredients(household_id, recipe_id)
    warnings = await recipe_mention_warnings(
        db, household_id, recipe, ingredients, import_row
    )
    wanted = mention_key(js_trim(key))
    warning = next((w for w in warnings if w.key == wanted), None)
    if warning is None:
        raise RecipeInputError(
            "That food is no longer flagged: it was added or dismissed."
        )
    return warning


async def dismiss_flagged_mention(
    actor: Actor, household_id: str, recipe_id: str, key: str
) -> None:
    """``dismissFlaggedMention``: a warning that is still showing, dismissed. Under
    the recipe's lock, so a second tap reads the first one's dismissal."""
    async with run(actor) as tx:
        db = Db(actor, tx)

        async def body() -> None:
            warning = await _flagged_mention(db, household_id, recipe_id, key)
            await dismiss_recipe_mention(
                db, household_id, recipe_id, warning.key, stored=True
            )

        await with_recipe_lock(db, household_id, recipe_id, body, resnapshot=False)


def _mention_fallback(food: Food) -> Quantity:
    """What a mentioned food is added as when the steps give no amount."""
    if food.serving is not None:
        return Quantity(food.serving.amount, food.serving.unit)
    return Quantity(1, "each")


async def add_mentioned_ingredient(
    actor: Actor,
    household_id: str,
    recipe_id: str,
    key: str,
    *,
    check_numbers: bool = False,
    macros: foods.MacroFields | None = None,
) -> Ingredient:
    """``addMentionedIngredient``: the food a warning names, added with the amount and
    note its step gave. One transaction under the recipe's lock, so two taps on one
    card add it once and the second is told it is no longer flagged. With
    ``check_numbers`` (a person's tap), while ``strict-macros`` is on or when
    ``macros`` come with it, the food ends with all four macros or the add is
    refused; the recipes follow the saved numbers once it has committed."""
    numbers = (
        FoodNumbers(macros)
        if check_numbers
        and (macros is not None or await foods.strict_macros_on(household_id))
        else None
    )
    try:
        return await _add_mentioned_ingredient(
            actor, household_id, recipe_id, key, numbers
        )
    finally:
        if numbers is not None:
            await recipe_follow.after_food_write(actor, household_id, [])


async def _add_mentioned_ingredient(
    actor: Actor,
    household_id: str,
    recipe_id: str,
    key: str,
    numbers: FoodNumbers | None,
) -> Ingredient:
    async with run(actor) as tx:
        db = Db(actor, tx)

        async def body() -> Ingredient:
            warning = await _flagged_mention(db, household_id, recipe_id, key)
            store = FoodsStore(tx)
            if warning.food_id:
                try:
                    food = await foods.find_food_by_id(
                        store, household_id, warning.food_id
                    )
                except foods.FoodsInputError as err:
                    raise RecipeInputError(
                        "That food is no longer in the catalog."
                    ) from err
            else:
                try:
                    food = await foods.find_or_create_manual_food_for_recipe_import(
                        store, household_id, "food", warning.food
                    )
                except foods.FoodsInputError as err:
                    raise RecipeInputError(str(err.detail or err)) from err
            quantity = (
                Quantity(warning.amount, "each")
                if warning.amount is not None
                else _mention_fallback(food)
            )
            return await add_ingredient_by_id(
                db,
                household_id,
                recipe_id,
                food.id,
                amount=quantity.amount,
                unit=quantity.unit,
                note=warning.note,
                numbers=numbers,
            )

        async def mentioned_food() -> list[str]:
            warning = await _flagged_mention(db, household_id, recipe_id, key)
            return [warning.food_id] if warning.food_id else []

        return await with_recipe_lock(
            db,
            household_id,
            recipe_id,
            body,
            check_foods=None if numbers is None else mentioned_food,
        )


async def resolve_line_as_ingredient(
    actor: Actor,
    household_id: str,
    recipe_id: str,
    line: str,
    *,
    food_id: str | None,
    name: str | None,
    amount: float | None,
    unit: str | None,
    on_similar: OnSimilar,
    check_numbers: bool = False,
    macros: foods.MacroFields | None = None,
) -> Ingredient:
    """``resolveLineAsIngredient``: an unresolved import line, added as the food named,
    then ONE stored line cleared and the check run again; one transaction under the
    recipe's lock. With ``check_numbers`` (a person's settling), while ``strict-macros``
    is on or when ``macros`` come with it, the food ends with all four macros or
    nothing is written (no food, no line, the unresolved line stays), as an
    ingredient add does; the recipes follow the saved numbers once it has committed."""
    numbers = (
        FoodNumbers(macros)
        if check_numbers
        and (macros is not None or await foods.strict_macros_on(household_id))
        else None
    )
    try:
        return await _resolve_line_as_ingredient(
            actor,
            household_id,
            recipe_id,
            line,
            food_id=food_id,
            name=name,
            amount=amount,
            unit=unit,
            on_similar=on_similar,
            numbers=numbers,
        )
    finally:
        if numbers is not None:
            await recipe_follow.after_food_write(actor, household_id, [])


async def _resolve_line_as_ingredient(
    actor: Actor,
    household_id: str,
    recipe_id: str,
    line: str,
    *,
    food_id: str | None,
    name: str | None,
    amount: float | None,
    unit: str | None,
    on_similar: OnSimilar,
    numbers: FoodNumbers | None,
) -> Ingredient:
    wanted = js_trim(line)
    async with run(actor) as tx:
        db = Db(actor, tx)

        async def body() -> Ingredient:
            await require_recipe(db, household_id, recipe_id)
            import_row = await db.get_import(household_id, recipe_id)
            if not wanted or not (
                import_row
                and any(js_trim(x) == wanted for x in import_row.unresolved_lines)
            ):
                raise RecipeInputError("That line is already handled.")
            if food_id is not None:
                added = await add_ingredient_by_id(
                    db,
                    household_id,
                    recipe_id,
                    food_id,
                    amount=amount,
                    unit=unit,
                    numbers=numbers,
                )
            else:
                added = await add_manual_ingredient(
                    db,
                    household_id,
                    recipe_id,
                    name or "",
                    amount=amount,
                    unit=unit,
                    on_similar=on_similar,
                    numbers=numbers,
                )
            await resolve_unresolved_lines(
                db, household_id, recipe_id, [wanted], one=True
            )
            return added

        async def named_food() -> list[str]:
            if food_id is not None:
                return [food_id]
            found = await with_foods(
                db,
                lambda store: foods.find_manual_food(
                    store, household_id, "food", name or ""
                ),
            )
            return [] if found is None else [found.id]

        return await with_recipe_lock(
            db,
            household_id,
            recipe_id,
            body,
            check_foods=None if numbers is None else named_food,
        )


async def list_fetch_refusals(actor: Actor, household_id: str) -> list[str]:
    """The hosts that refused a recipe link and are still remembered."""
    async with run(actor) as tx:
        return await repo.list_live_refusal_hosts(tx, household_id, now_iso())


async def clear_fetch_refusals(
    actor: Actor, household_id: str, host: str | None
) -> int:
    """Settings > Household's blocked links: one host when given, else every one in
    force. A host that normalizes to nothing is refused."""
    async with run(actor) as tx:
        if host is None:
            return await repo.clear_live_refusals(tx, household_id, now_iso())
        normalized = normalize_memory_host(host)
        if not normalized:
            raise ApiError(Code.invalid_input, "Enter a valid host.")
        await repo.clear_refusal(tx, household_id, normalized)
        return 1


# ======== logging a recipe for people (``log_recipe_for_people``)

MAX_LOG_PORTIONS = 999
_LOG_DAY = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_LOG_SLOTS = ("breakfast", "lunch", "dinner", "snack")


@dataclass(frozen=True, slots=True)
class RecipeLogged:
    """The meals one recipe log wrote, day by day (each day's people in the order
    given); ``log_batch_id`` is None for one day. ``deduplicated`` when the submit
    key had already written them."""

    meal_ids: list[str]
    log_batch_id: str | None
    deduplicated: bool = False


class _RecipeLogRacedError(Exception):
    """A concurrent log under the same submit key won the unique index: this one
    rolls back and answers the winner's meals."""


def clean_submit_key(raw: str | None) -> str | None:
    """A form's submit key as the cook sheet reads it (letters, digits, ``_``, ``-``;
    64 at most), None when nothing is left."""
    return re.sub(r"[^A-Za-z0-9_-]", "", raw or "")[:64] or None


def check_submit_key(raw: str | None) -> str | None:
    """A caller's key for one log, as stored in each meal's idempotency key
    (``<key>:<member>:<day>``): trimmed, None when empty, at most 200 characters."""
    key = js_trim(raw or "")
    if not key:
        return None
    if len(key) > 200:
        raise ApiError(Code.invalid_input, "The key must be 200 characters or fewer.")
    return key


async def add_recipe_to_grocery_for_members(
    actor: Actor,
    *,
    household_id: str,
    recipe_id: str,
    store_id: str,
    member_ids: Sequence[str],
    total_portions: float | None,
) -> GroceryAdd:
    """``add_recipe_to_grocery``: each named member's version and portions (ids as
    stored), what the fridge holds, and the foods they name, then the remainder on
    the list."""
    db = Db(actor)
    counts = [
        (await get_recipe_view(db, household_id, recipe_id, m)).portion_count
        for m in member_ids
    ]
    async with db.tx() as tx:
        stock = await kitchen.list_items(tx, household_id)
    base = await db.list_ingredients(household_id, recipe_id)
    version_foods = (
        [
            o.food_id
            for o in await db.list_overrides_for_recipes(household_id, [recipe_id])
            if o.food_id and o.user_id in member_ids
        ]
        if member_ids
        else []
    )

    async def load(store: FoodsStore) -> dict[str, EffectiveFood]:
        return await foods.effective_foods_by_ids(
            store,
            household_id,
            [*(r.food_id for r in base), *version_foods, *(i.food_id for i in stock)],
        )

    catalog = await with_foods(db, load)
    return await add_recipe_to_grocery(
        actor,
        household_id=household_id,
        recipe_id=recipe_id,
        store_id=store_id,
        portion_counts=counts,
        total_portions=total_portions,
        members=[MemberPortion(u, c) for u, c in zip(member_ids, counts, strict=True)],
        stock=stock,
        catalog=catalog,
    )


async def _portions_of(
    db: Db, household_id: str, recipe_id: str, user_ids: Iterable[str]
) -> dict[str, float]:
    out: dict[str, float] = {}
    for user_id in user_ids:
        saved = await db.get_portion(household_id, recipe_id, user_id)
        if saved is not None:
            out[user_id] = saved.portion_count
    return out


async def saved_portions(
    actor: Actor, household_id: str, recipe_id: str, user_ids: Sequence[str]
) -> dict[str, float]:
    """Each person's saved portion of the recipe (one when they have none)."""
    saved = await _portions_of(Db(actor), household_id, recipe_id, user_ids)
    return {u: saved.get(u, 1.0) for u in user_ids}


def check_log_people(people: Sequence[MemberPortion]) -> list[MemberPortion]:
    """Who a recipe is logged for, each once, with portions above 0 and at most
    ``MAX_LOG_PORTIONS`` (the cook sheet's limit)."""
    if not people:
        raise ApiError(Code.invalid_input, "Pick at least one person to log it for.")
    seen: set[str] = set()
    out: list[MemberPortion] = []
    for person in people:
        user_id = person.user_id.lower()
        if user_id in seen:
            raise ApiError(Code.invalid_input, "List each person once.")
        seen.add(user_id)
        if not _finite(person.portions) or person.portions <= 0:
            raise ApiError(Code.invalid_input, "Enter portions greater than zero.")
        if person.portions > MAX_LOG_PORTIONS:
            raise ApiError(
                Code.invalid_input,
                f"Keep it to {MAX_LOG_PORTIONS} portions or fewer.",
            )
        out.append(MemberPortion(user_id, person.portions))
    return out


async def require_household_people(
    actor: Actor, household_id: str, people: Sequence[MemberPortion]
) -> None:
    """Only members of the household may be logged for (a recipe log is the one
    write that reaches another member's log)."""
    members = {
        str(m["user_id"]).lower()
        for m in await household.list_members(actor, household_id)
    }
    if any(p.user_id.lower() not in members for p in people):
        raise ApiError(Code.forbidden, "Pick people who are in the household.")


def check_log_slot(meal_type: str | None) -> str:
    slot = js_trim(meal_type or "").lower()
    if slot not in _LOG_SLOTS:
        raise ApiError(
            Code.invalid_input,
            "meal_type must be one of breakfast, lunch, dinner or snack.",
        )
    return slot


async def _log_days(
    actor: Actor, user_id: str, day: str, through: str | None
) -> list[profile.RangeDay]:
    """The days one person's copy of a recipe log lands on: noon of ``day`` in
    their zone, then each day through ``through`` at that clock time. Refused,
    naming ``date`` or ``through``, for a day that is not a date, more than a year
    ahead or a range over 62 days."""
    text = js_trim(day)
    if _LOG_DAY.fullmatch(text) is None:
        raise ApiError(Code.invalid_input, "date must be a date (YYYY-MM-DD).")
    tz = await nutrition.viewer_timezone(actor, user_id)
    now_ms = clock.now_ms()
    try:
        parsed = profile.resolve_write_logged_at(text, tz, now_ms, allow_future=True)
    except profile.LoggedAtError as err:
        raise ApiError(
            Code.invalid_input, str(err.detail).replace("logged_at", "date")
        ) from err
    first_ms = profile.to_ms(parsed.instant)
    if through is None:
        return [profile.RangeDay(text, profile.js_iso(first_ms))]
    return profile.range_days(first_ms, through, tz, profile.date_in_tz(now_ms, tz))


async def write_recipe_meals(
    actor: Actor,
    tx: Tx,
    household_id: str,
    recipe_id: str,
    *,
    people: Sequence[MemberPortion],
    days: Mapping[str, Sequence[profile.RangeDay]],
    meal_type: str,
    log_batch_id: str | None,
    key_prefix: str | None,
) -> list[nutrition.Inserted]:
    """The writer behind a recipe log and the cook sheet's Ate it, in the caller's
    transaction: one meal per person per day, each snapshotted once from that
    person's own version at their portions, then written day by day under an
    explicit key (so two identical logs are two meals): ``<key_prefix>:<member>:<day>``
    from a submit key, else ``batch:<batch>:<member>:<day>`` for a range, else
    ``log:<id>``. ``days`` is each person's days (their own zone)."""
    built: dict[str, nutrition.MealWrite] = {}
    for person in people:
        computed = await nutrition.meal_write_from_items(
            actor,
            household_id,
            [nutrition.MealItemSpec(recipe_id=recipe_id, portions=person.portions)],
            None,
            person.user_id,
        )
        built[person.user_id] = nutrition.MealWrite(
            description=computed.description,
            meal_type=meal_type,
            notes=None,
            idempotency_key=None,
            logged_at=None,
            **computed.totals,
            items=computed.items,
            item_digest=computed.item_digest,
        )
    written: list[nutrition.Inserted] = []
    for index in range(max(len(d) for d in days.values())):
        for person in people:
            day = days[person.user_id][index]
            if key_prefix is not None:
                key = f"{key_prefix}:{person.user_id}:{day.day}"
            elif log_batch_id is not None:
                key = f"batch:{log_batch_id}:{person.user_id}:{day.day}"
            else:
                key = f"log:{new_id()}"
            written.append(
                await nutrition.insert_keyed_in(
                    tx,
                    person.user_id,
                    replace(built[person.user_id], logged_at=day.logged_at),
                    key,
                    log_batch_id,
                )
            )
    return written


async def _stored_log(
    tx: Tx,
    key: str,
    people: Sequence[MemberPortion],
    days: Mapping[str, Sequence[profile.RangeDay]],
) -> RecipeLogged:
    """The meals a submit key already wrote, day by day."""
    found: list[tuple[str, int, dict[str, Any]]] = []
    for person in people:
        keys = [f"{key}:{person.user_id}:{d.day}" for d in days[person.user_id]]
        for meal in await nutrition.meals_with_keys(tx, person.user_id, keys):
            found.append((str(meal["logged_at"]), len(found), meal))
    found.sort(key=lambda x: (x[0], x[1]))
    batch = next(
        (m.get("log_batch_id") for _, _, m in found if m.get("log_batch_id")), None
    )
    return RecipeLogged(
        [str(m["id"]) for _, _, m in found],
        None if batch is None else str(batch),
        deduplicated=True,
    )


async def log_recipe_for_people(
    actor: Actor,
    household_id: str,
    recipe_id: str,
    people: Sequence[MemberPortion],
    *,
    day: str,
    through: str | None = None,
    meal_type: str,
    submit_key: str | None = None,
) -> RecipeLogged:
    """One meal per person per day for a saved recipe, in every person's log
    (members of the household only), each built from that person's portions
    and their version of the recipe. Two days or more share a new ``log_batch_id``.
    One transaction holding the recipe ``for share``, so a recipe edit lands wholly
    before or after it; every day or none. A submit key makes it a retry:
    when the first day's key already wrote a meal, nothing is written and the
    stored meals are answered."""
    checked = check_log_people(people)
    slot = check_log_slot(meal_type)
    key = check_submit_key(submit_key)
    await require_household_people(actor, household_id, checked)
    days = {p.user_id: await _log_days(actor, p.user_id, day, through) for p in checked}
    count = len(days[checked[0].user_id])
    batch_id = new_id() if count > 1 else None
    try:
        async with run(actor) as tx:
            db = Db(actor, tx)
            found = (
                await db.get_recipe(household_id, recipe_id)
                if repo.is_uuid(recipe_id)
                else None
            )
            if found is None:
                raise ApiError(Code.not_found, "Unknown recipe.")
            await repo.share_recipe(tx, household_id, recipe_id)
            if is_draft(found):
                raise RecipeUnverifiedError(found.name)
            if key is not None:
                for person in checked:
                    first = days[person.user_id][0].day
                    if await nutrition.keys_in_use(
                        tx, person.user_id, [f"{key}:{person.user_id}:{first}"]
                    ):
                        return await _stored_log(tx, key, checked, days)
            written = await write_recipe_meals(
                actor,
                tx,
                household_id,
                recipe_id,
                people=checked,
                days=days,
                meal_type=slot,
                log_batch_id=batch_id,
                key_prefix=key,
            )
            if any(w.deduplicated for w in written):
                raise _RecipeLogRacedError
            return RecipeLogged([str(w.meal["id"]) for w in written], batch_id)
    except _RecipeLogRacedError:
        if key is None:  # pragma: no cover - a keyless log never meets a stored one
            raise
        async with run(actor) as tx:
            return await _stored_log(tx, key, checked, days)


# ======== what the upcoming meals need (``upcoming_recipe_needs``)


@dataclass(frozen=True, slots=True)
class UpcomingRecipeMeal:
    """One recipe item of a current member's meal in a range: the recipe, the day
    and meal it is for, the portions and the version they were logged on (``base``,
    else the owner's own), and the owner's own today. Nothing else of the meal."""

    meal_id: str
    owner_id: str
    recipe_id: str
    recipe_name: str
    recipe_version: str | None
    day: str
    meal_type: str | None
    portions: float
    owner_today: str


def check_missing_range(start: str, end: str) -> tuple[str, str]:
    """A ``from``/``to`` pair of local days, ``from`` not after ``to``, within the
    62 days one log may cover."""
    first, last = js_trim(start), js_trim(end)
    spans: list[int] = []
    for name, text in (("from", first), ("to", last)):
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            parsed = None
        if _LOG_DAY.fullmatch(text) is None or parsed is None:
            raise ApiError(Code.invalid_input, f"{name} must be a date (YYYY-MM-DD).")
        spans.append(parsed.toordinal())
    if spans[1] >= datetime.max.toordinal():
        # The window reads up to the day after ``to``, which year 10000 cannot name.
        raise ApiError(Code.invalid_input, "to must be before 9999-12-31.")
    if spans[0] > spans[1]:
        raise ApiError(Code.invalid_input, "from must not be after to.")
    if spans[1] - spans[0] + 1 > profile.MEAL_RANGE_MAX_DAYS:
        raise ApiError(
            Code.invalid_input,
            f"from and to must be within {profile.MEAL_RANGE_MAX_DAYS} days.",
        )
    return first, last


def household_days(zone: str) -> nutrition.HouseholdDays:
    """The household's calendar right now, for a window that opens on its today
    (``upcoming_recipe_needs``): each member's days begin on their own today."""
    return nutrition.HouseholdDays(zone, clock.now())


async def upcoming_recipe_needs(
    tx: Tx,
    household_id: str,
    start: str,
    end: str,
    household: nutrition.HouseholdDays | None = None,
) -> list[UpcomingRecipeMeal]:
    """The recipe items of current members' meals on a local day from ``start`` to
    ``end``: one row each, the recipe's name beside it. A meal whose recipe was
    deleted or is now a draft is left out; only recipe fields are read, so
    another member's other foods never come back. With ``household``, ``start`` is
    the household's today and each member's days begin on their own today, so a
    member whose zone is behind the household's is not cut short of their evening."""
    first, last = check_missing_range(start, end)
    rows = await nutrition.recipe_meals_between(
        tx, household_id, first, last, household
    )
    db = Db(None, tx)
    names: dict[str, str] = {}
    for recipe_id in dict.fromkeys(r.recipe_id for r in rows):
        recipe = await db.get_recipe(household_id, recipe_id)
        if recipe is not None:
            names[recipe_id] = recipe.name
    return [
        UpcomingRecipeMeal(
            r.meal_id,
            r.owner_id,
            r.recipe_id,
            names[r.recipe_id],
            r.recipe_version,
            r.day,
            r.meal_type,
            r.portions,
            r.owner_today,
        )
        for r in rows
        if r.recipe_id in names
    ]


async def cooked_meal_ids(
    tx: Tx, household_id: str, meals: Sequence[UpcomingRecipeMeal]
) -> frozenset[str]:
    """The ids of the meals the household has cooked: the stock ledger holds a
    ``cook`` (Cooked it and Ate it write the same rows) that took what the meal
    needs, so the meal, which still exists, needs nothing more. Two ways a cook
    counts for a meal of its recipe.

    - The cook named a meal (only Today's Cooked it, whatever day that meal is
      on): it ticks the meals that have that meal's recipe,
      owner-local day and ``meal_type``, and nothing else, so a cook for tomorrow's
      dinner leaves today's meal and tomorrow's lunch as they were.
    - The cook named none (from Recipes, Ate it, whose meals are logged now on
      each person's own today, and rows written before cooks named a meal): it ticks the meals on the local day of its instant in their owner's
      zone, the day cut ``nutrition.recipe_meals_between`` makes, a cook earlier or
      later that day alike, and two meals of one recipe on one day both."""
    if not meals:
        return frozenset()
    zones = await nutrition.member_zones(tx, household_id)
    days = sorted(m.day for m in meals)
    cooks = await repo.cook_instants(tx, household_id, days[0], days[-1])
    owner_zones = {zones[m.owner_id] for m in meals}
    cooked = {
        (
            str(c["recipe_id"]),
            zone,
            profile.date_in_tz(cast(int, parse_ms(str(c["created_at"]))), zone),
        )
        for c in cooks
        for zone in owner_zones
    }
    ticked = {
        (
            str(c["recipe_id"]),
            profile.date_in_tz(cast(int, parse_ms(str(c["logged_at"]))), zone),
            None if c["meal_type"] is None else str(c["meal_type"]),
        )
        for c in await repo.meal_linked_cooks(tx, household_id, days[0], days[-1])
        if (zone := zones.get(str(c["owner_id"]))) is not None
    }
    return frozenset(
        m.meal_id
        for m in meals
        if (m.recipe_id, zones[m.owner_id], m.day) in cooked
        or (m.recipe_id, m.day, m.meal_type) in ticked
    )


@dataclass(frozen=True, slots=True)
class MissingReading:
    """What ``missing_reading`` answers: ``lines``, what is still missing once the
    grocery list is counted; ``needs``, every food's whole needs beyond the stock, the
    list not counted, which the add and the notice net from on the list as it is then
    (a need the list covers now may not once a line is gone); and ``reason`` ("past")
    when the range lies wholly before today, which is why there is nothing to buy."""

    lines: list[MissingLine]
    needs: list[MissingLine] = field(default_factory=lambda: [])
    reason: Literal["past"] | None = None
    # The sheet's rows, read only with ``with_rows``: every ingredient of the recipe's
    # meals on the days (``ingredient_rows``).
    rows: list[IngredientRow] = field(default_factory=lambda: [])
    # What the count converts each food family with (``family_weights``), over the
    # recipe's meals the sheet shows as well as the ones it counts.
    weights: dict[str, Factors | None] = field(default_factory=lambda: {})


PAST_DAYS_NOTE = "Past days are not counted as missing."


def _log_keys(key: str, members: Iterable[str], first: str, last: str) -> list[str]:
    """The exact idempotency keys the meals of one log carry
    (``<key>:<member>:<day>``, ``write_recipe_meals``), for each member and day."""
    days: list[str] = []
    day = first
    while day <= last:
        days.append(day)
        day = shift_day(day, 1)
    return [f"{key}:{m.lower()}:{d}" for m in members for d in days]


async def missing_reading(
    actor: Actor,
    household_id: str,
    start: str,
    end: str,
    household: nutrition.HouseholdDays | None = None,
    recipe_id: str | None = None,
    log_key: str | None = None,
    with_rows: bool = False,
) -> MissingReading:
    """What the recipe meals from ``start`` to ``end`` still need beyond the fridge
    and what the grocery list already holds: the missing-ingredient math the week
    plan used, over the meals, their portions summed per recipe, day and version
    (``base``, or each owner's own). Only a meal on its owner's own today or later
    counts, and a meal already cooked that day (``cooked_meal_ids``) needs nothing;
    the household's unchecked grocery lines of a food family are taken off its
    need as the stock is. ``household`` is as in ``upcoming_recipe_needs``.
    ``recipe_id`` keeps the foods a meal of that recipe needs. They are kept once
    everything is counted, so what the range's other meals need of the same food
    still counts: two recipes that share the last eggs both lack them.

    A range that is before today for every member with a meal in it (the
    household's today when it holds none) answers no lines with ``reason`` "past".

    ``with_rows`` (with a ``recipe_id``) also answers ``rows``: every ingredient of the
    recipe's meals on the days, counted or not, and where each stands. ``log_key``
    names the log just made: the rows of its meals, plus any food the recipe's other
    meals on those days are missing; no key, or one that matches no meal, reads all of
    the recipe's meals."""
    key = check_submit_key(log_key) if with_rows else None
    wanted = recipe_id.lower() if recipe_id is not None else None
    async with run(actor) as tx:
        found = await upcoming_recipe_needs(tx, household_id, start, end, household)
        first, last = check_missing_range(start, end)
        if found:
            todays = {m.owner_today for m in found}
        elif household is not None:
            todays = {profile.date_in_tz(household.now, household.zone)}
        else:
            todays = {await kitchen.household_today(actor, household_id)}
        past = all(last < today for today in todays)
        shown = [m for m in found if with_rows and m.recipe_id == wanted]
        if past and not shown:
            return MissingReading([], [], "past")
        upcoming = [m for m in found if m.day >= m.owner_today]
        cooked = await cooked_meal_ids(tx, household_id, upcoming)
        meals = [m for m in upcoming if m.meal_id not in cooked]
        if not meals and not shown:
            return MissingReading([])
        db = Db(actor, tx)
        recipes: dict[str, Recipe] = {}
        bases: dict[str, list[Ingredient]] = {}
        overrides: dict[str, list[Override]] = {}
        for needed in dict.fromkeys(m.recipe_id for m in [*meals, *shown]):
            recipe = await db.get_recipe(household_id, needed)
            if recipe is None or not recipe.yield_portions > 0:
                continue
            recipes[needed] = recipe
            bases[needed] = list(await db.list_ingredients(household_id, needed))
            overrides[needed] = list(await db.list_overrides(household_id, needed))
        items = await kitchen.list_items_once(actor, tx, household_id)
        on_list = [
            line
            for line in await kitchen.list_lines_once(actor, tx, household_id)
            if not line.checked and line.food_id is not None
        ]
        catalog = await foods.effective_foods_by_ids(
            FoodsStore(tx),
            household_id,
            [
                *(i.food_id for r in bases.values() for i in r if i.food_id),
                *(o.food_id for r in overrides.values() for o in r if o.food_id),
                *(i.food_id for i in items if i.food_id),
                *(line.food_id for line in on_list),
            ],
        )

        def entries_of(
            of: Sequence[UpcomingRecipeMeal],
            split: Callable[[UpcomingRecipeMeal], object] = lambda _: None,
        ) -> list[NeedEntry]:
            grouped: dict[tuple[str, str, str, object], list[UpcomingRecipeMeal]] = {}
            for meal in of:
                version = "base" if meal.recipe_version == "base" else meal.owner_id
                grouped.setdefault(
                    (meal.recipe_id, meal.day, version, split(meal)), []
                ).append(meal)
            made: list[NeedEntry] = []
            for (needed, day, version, _), rows in grouped.items():
                recipe = recipes.get(needed)
                if recipe is None:
                    continue
                portions = js_sum(r.portions for r in rows)
                lines = recipe_needs(
                    ingredients=bases[needed],
                    yield_portions=recipe.yield_portions,
                    overrides=overrides[needed] if version != "base" else [],
                    members=[]
                    if version == "base"
                    else [MemberPortion(version, portions)],
                    total_portions=portions,
                    recipe_id=needed,
                    catalog=catalog,
                )
                info = MealNeed(
                    rows[0].meal_id,
                    needed,
                    recipe.name,
                    day,
                    rows[0].meal_type or "snack",
                    portions,
                    None,
                    # The soonest of the owners: the meal reads as today for any of them.
                    max(r.owner_today for r in rows),
                )
                made.append(NeedEntry(info, lines, 1.0))
            return made

        entries = entries_of(meals)
        stock = [StockRow(Quantity(i.amount, i.unit), i.food_id) for i in items]
        own = own_weights_of(await foods.list_foods(FoodsStore(tx), household_id))
        needs = missing_from_needs(entries, stock, catalog)
        if wanted is not None:
            needs += _to_taste_needs(needs, entries, wanted, stock, catalog)
        lines = still_missing(needs, on_list, own, wanted)
        rows: list[IngredientRow] = []
        weights = family_weights(entries, catalog)
        if with_rows and shown:
            of_log: frozenset[str] = frozenset()
            if key is not None:
                members = await nutrition.member_zones(tx, household_id)
                named = await repo.meal_ids_by_keys(
                    tx, household_id, _log_keys(key, members, first, last)
                )
                of_log = frozenset(m.meal_id for m in shown if m.meal_id in named)
            of_log = of_log or frozenset(m.meal_id for m in shown)
            counts = frozenset(m.meal_id for m in meals)
            sheet = entries_of(
                shown, lambda m: (m.meal_id in of_log, m.meal_id in counts)
            )
            weights = family_weights([*entries, *sheet], catalog)
            rows = ingredient_rows(
                sheet,
                logged=_leaders(shown, of_log),
                counted=_leaders(shown, counts),
                missing=lines,
                stock=stock,
                on_list=on_list,
                catalog=catalog,
                weights=weights,
            )
        return MissingReading(lines, needs, "past" if past else None, rows, weights)


def _to_taste_needs(
    needs: Sequence[MissingLine],
    entries: Sequence[NeedEntry],
    recipe_id: str,
    stock: Sequence[StockRow],
    catalog: Mapping[str, EffectiveFood],
) -> list[MissingLine]:
    """The foods this recipe only uses to taste, with none at home, that ``needs`` has
    as another recipe's measured need alone: the count makes one line of a food by its
    measured needs, and that line isn't this recipe's."""
    own = missing_from_needs(
        [e for e in entries if e.info.recipe_id == recipe_id], stock, catalog
    )
    has = {
        family_id_of(n.food_id, catalog)
        for n in needs
        if n.unmeasured and n.food_id is not None
    }
    return [
        n
        for n in own
        if n.unmeasured
        and n.food_id is not None
        and family_id_of(n.food_id, catalog) not in has
    ]


def still_missing(
    needs: Sequence[MissingLine],
    grocery: Sequence[kitchen.Line],
    own: Mapping[str, EffectiveFood],
    recipe_id: str | None,
) -> list[MissingLine]:
    """Of each food's ``needs`` beyond the stock, what the grocery lines leave missing;
    with ``recipe_id`` only the foods that recipe needs, after every meal is counted."""
    lines = [
        line for line, covering in net_of_list(needs, grocery, own) if not covering
    ]
    lines = listed_unmeasured_is_not_missing(lines, grocery, own)
    if recipe_id is None:
        return lines
    return [
        line
        for line in lines
        if any(need.recipe_id == recipe_id for need in line.needed_by)
    ]


def _leaders(
    shown: Sequence[UpcomingRecipeMeal], within: AbstractSet[str]
) -> frozenset[str]:
    """The ids a group of ``shown`` meals is named by (its first meal's) whose meals
    are all in ``within``: a group is split by its meals' membership, so it is wholly
    in or wholly out."""
    return frozenset(m.meal_id for m in shown if m.meal_id in within)


# ---- the sheet's add: what a person ticked goes on the list, once

SHEET_MAX_PICKS = 200
# Far past anything a person buys, and small enough that a line's new total and its
# thousandths stay exact.
SHEET_MAX_AMOUNT = 1_000_000_000
ADD_KEY_DAYS = 7
TO_TASTE_NOTE = "to taste"


def ceil_thousandth(value: float) -> float:
    """``value`` rounded up at the third decimal. The float noise a sum leaves (0.1 +
    0.2) is dropped first, on the scaled value so a value already on a thousandth stays
    (2.007 is not 2.008): ``round(x, 9)`` before scaling would leave 2007.0000000000002."""
    return math.ceil(round(value * 1000, 6)) / 1000


@dataclass(frozen=True, slots=True)
class GroceryPick:
    """One ticked row of the sheet. ``more`` adds the amount shown whatever the day,
    the fridge or the list holds; without it only what is still missing, up to it."""

    food_id: str
    amount: float | None
    unit: str | None
    more: bool = False


def _check_picks(picks: Sequence[GroceryPick]) -> list[GroceryPick]:
    if len(picks) > SHEET_MAX_PICKS:
        raise ApiError(
            Code.invalid_input, f"Pick at most {SHEET_MAX_PICKS} foods at a time."
        )
    # One food in one unit is one row of the sheet: sent twice, the first counts.
    checked: dict[tuple[str, str], GroceryPick] = {}
    for pick in picks:
        unit = canonical_unit_text(pick.unit or "") if pick.unit is not None else ""
        if pick.amount is None and pick.unit is None:
            amount: float | None = None
        elif (
            pick.amount is None
            or not math.isfinite(pick.amount)
            or not pick.amount > 0
            or not unit
        ):
            raise ApiError(
                Code.invalid_input,
                "A pick's amount must be above zero, with a unit; or neither.",
            )
        elif pick.amount > SHEET_MAX_AMOUNT:
            raise ApiError(Code.invalid_input, "A pick's amount is too large.")
        else:
            amount = pick.amount
        food_id = pick.food_id.lower()
        checked.setdefault(
            (food_id, unit), GroceryPick(food_id, amount, unit or None, pick.more)
        )
    return list(checked.values())


def _pick_wire(pick: GroceryPick) -> dict[str, Any]:
    return {
        "food_id": pick.food_id,
        "amount": pick.amount,
        "unit": pick.unit,
        "more": pick.more,
    }


def _line_wire(line: kitchen.Line) -> dict[str, Any]:
    return {
        "line_id": line.id,
        "food_id": line.food_id,
        "display_name": line.display_name,
        "amount": line.amount,
        "unit": line.unit,
        "store_id": line.store_id,
        "note": line.note,
    }


def _factors_of(
    food_id: str | None,
    own: Mapping[str, EffectiveFood],
    weights: Mapping[str, Factors | None],
) -> Factors | None:
    """What a food converts with in the add: the count's weights for its family, else
    its own."""
    if food_id is None:
        return None
    return weights.get(family_id_of(food_id, own)) or _plain_factors(own.get(food_id))


def _lines_to_raise(
    lines: Sequence[kitchen.Line],
    family: str,
    quantity: Quantity,
    own: Mapping[str, EffectiveFood],
    weights: Mapping[str, Factors | None],
) -> list[tuple[kitchen.Line, float]]:
    """The unchecked lines of the food's family that ``quantity`` can go onto, each with
    the amount in the line's own unit: one in the quantity's unit first, then the oldest
    that converts."""
    wanter = weights.get(family)
    found: list[tuple[kitchen.Line, float]] = []
    for line in lines:
        if line.checked or line.food_id is None:
            continue
        if family_id_of(line.food_id, own) != family:
            continue
        converted = _exact_amount(
            quantity.amount,
            quantity.unit,
            line.unit,
            _plain_factors(own.get(line.food_id)),
            wanter,
        )
        if converted is not None:
            found.append((line, converted))
    return [x for x in found if x[0].unit == quantity.unit] + [
        x for x in found if x[0].unit != quantity.unit
    ]


def _first_covering_thousandth(
    start: float, covers: Callable[[float], bool]
) -> float | None:
    """``start`` or the first thousandth above it for which ``covers`` holds, or None:
    the count's own conversion can fall just short of an amount converted onto a line
    (grams onto tablespoons) and never gets worse as the line grows, so the step is
    doubled and then halved, which finds the least thousandth however far. A line the
    count cannot read the amount back from at all (it converts the other way only) is
    not covered by 5% more, and None says so."""
    low = round(start * 1000)
    if covers(low / 1000):
        return low / 1000
    limit = math.ceil(low * 1.05) + 10
    high = low + 1
    step = 1
    while not covers(high / 1000):
        if high >= limit:
            return None
        low = high
        step *= 2
        high = min(low + step, limit)
    while high - low > 1:
        middle = (low + high) // 2
        if covers(middle / 1000):
            high = middle
        else:
            low = middle
    return high / 1000


def _short_after(
    needs: Sequence[MissingLine],
    lines: Sequence[kitchen.Line],
    own: Mapping[str, EffectiveFood],
    index: int,
) -> float:
    """What the count still finds missing of the need at ``index`` with ``lines``."""
    line, covering = net_of_list(needs, lines, own)[index]
    if covering is not None or line.missing is None:
        return 0.0
    return line.missing.amount


async def _repeated_answer(
    tx: Tx, household_id: str, key: str, picks: Sequence[GroceryPick]
) -> dict[str, Any]:
    """The first send's answer, again, with the picks of this one that the first did
    not hold (a food, or the same food in another unit)."""
    row = await repo.read_add_key(tx, household_id, key)
    stored: Mapping[str, Any] = {}
    if row is not None and isinstance(row["answer"], dict):
        stored = cast(Mapping[str, Any], row["answer"])
    sent = cast(Sequence[Mapping[str, Any]], stored.get("picks") or [])
    seen = {
        (str(p["food_id"]).lower(), canonical_unit_text(p.get("unit") or ""))
        for p in sent
    }
    answer = dict(cast(Mapping[str, Any], stored.get("answer") or {}))
    names = {f.id: f.name for f in await foods.list_foods(FoodsStore(tx), household_id)}
    answer["not_added"] = [
        {
            "food_id": p.food_id,
            "display_name": names.get(p.food_id, ""),
            "unit": p.unit,
        }
        for p in picks
        if (p.food_id, canonical_unit_text(p.unit or "")) not in seen
    ]
    answer["repeated"] = True
    for name in ("added", "on_list", "unknown", "skipped", "raised"):
        answer.setdefault(name, [])
    answer.setdefault("missing", 0)
    return answer


async def add_logged_to_groceries(
    actor: Actor,
    household_id: str,
    start: str,
    end: str,
    recipe_id: str | None,
    submit_key: str | None,
    picks: Sequence[GroceryPick],
) -> dict[str, Any]:
    """The foods a person ticked in the sheet after a Log, on the grocery list, once.

    One transaction, in the repo's lock order (``kitchen/repository.py``, above
    ``lock_places``): the household's ``plan-missing`` lock; the sheet's key, taken
    first (a key that was taken answers with the first send's answer, and writes
    nothing); every pick's food; the stores and sections; every line it may raise, by
    id. Only then it counts what is missing and writes. A send that fails rolls its
    key back, so the same sheet can be sent again."""
    first, last = check_missing_range(start, end)
    key = check_submit_key(submit_key)
    if key is None or recipe_id is None:
        raise ApiError(Code.invalid_input, "A sheet's picks need a recipe and a key.")
    clean = _check_picks(picks)
    async with run(actor) as tx:
        await advisory_xact_lock(tx, repo.plan_lock_key("plan-missing", household_id))
        if not await repo.insert_add_key(tx, household_id, key, clock.now()):
            return await _repeated_answer(tx, household_id, key, clean)
        if not await kitchen.list_stores(tx, household_id):
            raise ApiError(Code.invalid_input, "Add a store first.")
        wanted = list(dict.fromkeys(p.food_id for p in clean))
        live = await kitchen.lock_food_refs_of(tx, household_id, wanted)
        listed = await foods.list_foods(FoodsStore(tx), household_id)
        own = own_weights_of(listed)
        names = {f.id: f.name for f in listed}
        families = {family_id_of(f, own) for f in wanted if live.get(f)}

        def candidates(lines: Sequence[kitchen.Line]) -> list[str]:
            return [
                line.id
                for line in lines
                if not line.checked
                and line.food_id is not None
                and family_id_of(line.food_id, own) in families
            ]

        held = await kitchen.lock_for_sheet_add(tx, household_id, candidates)
        lines = await kitchen.list_lines(tx, household_id)
        # A line that landed after the locks isn't held, so it counts as listed but is
        # never raised: another write to it at this moment would be lost.
        not_held = frozenset(candidates(lines)) - held
        reading = await missing_reading(
            actor, household_id, first, last, None, recipe_id, None, True
        )
        answer: dict[str, Any] = {
            "missing": len(reading.lines),
            "added": [],
            "on_list": [],
            "unknown": [],
            "skipped": [],
            "raised": [],
            "repeated": False,
            "not_added": [],
        }
        for pick in clean:
            lines = await _add_pick(
                actor,
                tx,
                household_id,
                recipe_id,
                pick,
                live,
                names,
                own,
                reading,
                lines,
                not_held,
                answer,
            )
        await repo.sweep_add_keys(
            tx, household_id, clock.now() - timedelta(days=ADD_KEY_DAYS)
        )
        await repo.store_add_key_answer(
            tx,
            household_id,
            key,
            {"picks": [_pick_wire(p) for p in clean], "answer": answer},
        )
        return answer


async def _amount_to_buy(tx: Tx, household_id: str, food_id: str) -> Quantity:
    """What a grocery add with no amount puts on the list: the usual amount, else 1."""
    known = await foods.effective_foods_by_ids(FoodsStore(tx), household_id, [food_id])
    food = known[food_id].food
    amount, unit, _reason = kitchen.pick_amount(
        amount=None, unit=None, usual=food.usual_amount, default_unit=food.default_unit
    )
    return Quantity(amount, unit)


async def _add_pick(
    actor: Actor,
    tx: Tx,
    household_id: str,
    recipe_id: str,
    pick: GroceryPick,
    live: Mapping[str, bool],
    names: Mapping[str, str],
    own: Mapping[str, EffectiveFood],
    reading: MissingReading,
    lines: list[kitchen.Line],
    not_held: AbstractSet[str],
    answer: dict[str, Any],
) -> list[kitchen.Line]:
    """One pick, written under the locks; returns the list as it stands after it."""
    name = names.get(pick.food_id, "")
    if not live.get(pick.food_id):
        answer["skipped"].append(
            {"food_id": pick.food_id, "display_name": name, "reason": "Unknown food."}
        )
        return lines
    family = family_id_of(pick.food_id, own)
    weights = reading.weights
    wanter = _factors_of(pick.food_id, own, weights)
    # The count's own line for this food: what is still missing, beyond the fridge and
    # the list as the picks before this one left it.
    matched = next(
        (
            ln
            for ln in still_missing(reading.needs, lines, own, recipe_id)
            if ln.food_id is not None
            and family_id_of(ln.food_id, own) == family
            and (
                ln.unmeasured
                if pick.unit is None
                else ln.missing is not None
                and _exact_amount(1, pick.unit, ln.missing.unit, wanter, wanter)
                is not None
            )
        ),
        None,
    )
    quantity: Quantity | None = (
        None
        if pick.amount is None or pick.unit is None
        else Quantity(pick.amount, pick.unit)
    )
    if not pick.more:
        if matched is None:
            existing = next(
                (
                    g
                    for g in lines
                    if not g.checked
                    and g.food_id is not None
                    and family_id_of(g.food_id, own) == family
                ),
                None,
            )
            if existing is not None:
                answer["on_list"].append(
                    {
                        "food_id": pick.food_id,
                        "display_name": name,
                        "existing_line_id": existing.id,
                    }
                )
            else:
                answer["skipped"].append(
                    {
                        "food_id": pick.food_id,
                        "display_name": name,
                        "reason": "No longer missing.",
                    }
                )
            return lines
        if matched.missing is not None and not matched.unmeasured:
            shown = matched.missing
            if quantity is not None:
                in_pick = _exact_amount(
                    shown.amount, shown.unit, quantity.unit, wanter, wanter
                )
                if in_pick is not None and in_pick < quantity.amount:
                    quantity = Quantity(
                        min(ceil_thousandth(in_pick), quantity.amount), quantity.unit
                    )
        elif matched.unmeasured:
            quantity = None
    target = None
    if matched is not None and matched.missing is not None and not matched.unmeasured:
        target = next(
            (
                i
                for i, n in enumerate(reading.needs)
                if n.food_id == matched.food_id
                and n.missing is not None
                and n.missing.unit == matched.missing.unit
            ),
            None,
        )
    # What a listed line goes up by: a food "to taste" ticked for more goes up by what a
    # grocery add with no amount would add.
    by = quantity
    if by is None and pick.more:
        by = await _amount_to_buy(tx, household_id, pick.food_id)
    if by is not None:
        may_raise = [g for g in lines if g.id not in not_held]
        for line, converted in _lines_to_raise(may_raise, family, by, own, weights):
            amount = ceil_thousandth(line.amount + converted)
            if (
                target is not None
                and matched is not None
                and matched.missing is not None
            ):
                added = _exact_amount(
                    by.amount, by.unit, matched.missing.unit, wanter, wanter
                )
                before = _short_after(reading.needs, lines, own, target)
                goal = round_amount(max(0.0, before - (added or 0.0)))

                def covers(
                    candidate: float, line: kitchen.Line = line, goal: float = goal
                ) -> bool:
                    trial = [
                        replace(g, amount=candidate) if g.id == line.id else g
                        for g in lines
                    ]
                    return (
                        round_amount(_short_after(reading.needs, trial, own, target))
                        <= goal
                    )

                found = _first_covering_thousandth(amount, covers)
                if found is None:
                    continue
                amount = found
            raised = await kitchen.update_line(tx, replace(line, amount=amount))
            if raised is None:
                continue
            answer["raised"].append(_line_wire(raised))
            return [raised if g.id == raised.id else g for g in lines]
    try:
        added_line = await kitchen.add_line(
            actor,
            household_id,
            kind="food",
            food_id=pick.food_id,
            amount=None if quantity is None else quantity.amount,
            unit=None if quantity is None else quantity.unit,
            source="plan",
        )
    except kitchen.KitchenInputError as err:
        answer["skipped"].append(
            {
                "food_id": pick.food_id,
                "display_name": name,
                "reason": err.detail or str(err),
            }
        )
        return lines
    inserted = added_line.line
    note: str | None = None
    if quantity is None:
        note = TO_TASTE_NOTE
    elif matched is not None and matched.unknown and inserted.note is None:
        note = UNKNOWN_STOCK_NOTE
    if note is not None:
        noted = await kitchen.update_line(tx, replace(inserted, note=note))
        if noted is not None:
            inserted = noted
    answer["added"].append(_line_wire(inserted))
    if matched is not None and matched.unknown and quantity is not None:
        answer["unknown"].append(
            {
                "food_id": pick.food_id,
                "display_name": matched.display_name,
                "notice": unknown_missing_notice(
                    matched, Quantity(inserted.amount, inserted.unit)
                ),
            }
        )
    return [*lines, inserted]


async def add_meal_missing_counted(
    actor: Actor,
    household_id: str,
    start: str,
    end: str,
    food_ids: Sequence[str] | None,
) -> tuple[dict[str, Any], int]:
    """The missing foods of the recipe meals from ``start`` to ``end`` on the
    grocery list (source ``plan``, never doubling the list), and how many lines were
    missing before any was added. A food the list already holds is answered as on it."""
    reading = await missing_reading(actor, household_id, start, end)
    chosen = pick_missing_lines(reading.needs, food_ids)
    structured: dict[str, list[dict[str, Any]]] = {
        "added": [],
        "on_list": [],
        "unknown": [],
        "skipped": [],
    }
    if not chosen:
        return structured, len(reading.lines)
    try:
        result = await add_missing_to_groceries(actor, household_id, chosen)
    except kitchen.KitchenInputError as err:
        raise ApiError(Code.invalid_input, err.detail or str(err)) from err
    _structure_added(result, structured)
    return structured, len(reading.lines)


async def recipe_eaten(
    actor: Actor, household_id: str, recipe_id: str, extra_day: str | None
) -> tuple[str, list[UpcomingRecipeMeal]]:
    """Who has this recipe in a meal today and on ``extra_day`` (the cook sheet's
    people: those who have it in the meal a Cooked it started from, and those
    already logged today): the household's today, then one row per meal."""
    today = await kitchen.household_today(actor, household_id)
    days = [today]
    if extra_day is not None:
        text = js_trim(extra_day)
        if _LOG_DAY.fullmatch(text) is None:
            raise ApiError(Code.invalid_input, "date must be a date (YYYY-MM-DD).")
        if text != today:
            days.append(text)
    rows: list[UpcomingRecipeMeal] = []
    async with run(actor) as tx:
        for day in days:
            rows.extend(
                m
                for m in await upcoming_recipe_needs(tx, household_id, day, day)
                if m.recipe_id == recipe_id.lower()
            )
    return today, rows


# ======== linked edits (``resnapshot_recipe_meals``)


async def resnapshot_recipe_meals(
    tx: Tx, household_id: str, recipe_ids: Sequence[str]
) -> int:
    """Give the recipe items of meals dated today or later (each in its owner's
    zone) the figures their recipe makes now: from the item's stored portions and
    the version it was logged with (the owner's own, or the base for a meal logged
    on it). Only items whose figures changed are written, and a meal's totals move
    by that change alone, so earlier meals, other items and a hand edit of a
    meal stay. Runs under the recipe's lock (``with_recipe_lock``); the meals are
    locked in id order. Returns how many items changed."""
    ids = sorted({r.lower() for r in recipe_ids if repo.is_uuid(r)})
    if not ids:
        return 0
    db = Db(None, tx)
    live: list[str] = []
    for recipe_id in ids:
        recipe = await db.get_recipe(household_id, recipe_id)
        if recipe is not None and not is_draft(recipe):
            live.append(recipe_id)
    if not live:
        return 0
    items = await nutrition.future_recipe_items(tx, household_id, live, clock.now())
    sources: dict[tuple[str, str | None, float], nutrition.RecipeMealSource | None] = {}
    changed = 0
    for item in items:
        owner = None if item.recipe_version == "base" else item.owner_id
        cache_key = (item.recipe_id, owner, item.portions)
        if cache_key not in sources:
            sources[cache_key] = await recipe_portion_source(
                tx, household_id, item.recipe_id, item.portions, owner
            )
        source = sources[cache_key]
        if source is None:
            continue
        figures = {k: source.nutrients.get(k) for k in nutrition.NUTRIENTS}
        if await nutrition.restate_recipe_item(tx, item, figures):
            changed += 1
    return changed


async def recipes_using_foods(
    actor: Actor, household_id: str, food_ids: Sequence[str]
) -> list[str]:
    """The saved recipes whose lines or versions name one of these foods, or the
    plain food one of them is a product of (a product's change reaches the recipes
    that read the plain food through it)."""
    async with run(actor) as tx:
        return await repo.recipes_using_foods(tx, household_id, list(food_ids))


async def resnapshot_after_write(
    actor: Actor,
    household_id: str,
    recipe_ids: Sequence[str],
    counts: dict[str, int] | None = None,
) -> None:
    """After a write that changes what recipes make (a food's nutrition, its usual
    product, a merge): re-snapshot each recipe's future meals, one transaction per
    recipe under its lock. The write has committed; a failure here is logged and the
    next write touching the recipe runs it again. ``counts``, when given, gets how
    many meal items each recipe's re-snapshot changed."""
    for recipe_id in dict.fromkeys(r for r in recipe_ids if repo.is_uuid(r)):
        try:

            async def nothing() -> None:
                return None

            changed: list[int] = []
            await with_recipe_lock(
                Db(actor), household_id, recipe_id, nothing, counted=changed
            )
            if counts is not None:
                counts[recipe_id] = changed[0] if changed else 0
        except Exception:
            logger.exception("re-snapshot of recipe %s meals failed", recipe_id)


async def resnapshot_for_foods(
    actor: Actor,
    household_id: str,
    food_ids: Sequence[str],
    counts: dict[str, int] | None = None,
) -> None:
    """``resnapshot_after_write`` for the recipes that use these foods."""
    if not food_ids:
        return
    try:
        recipe_ids = await recipes_using_foods(actor, household_id, food_ids)
    except Exception:
        logger.exception("could not find the recipes using foods %s", list(food_ids))
        return
    await resnapshot_after_write(actor, household_id, recipe_ids, counts)


# Installed once everything it hands out is defined.
install_seams()
