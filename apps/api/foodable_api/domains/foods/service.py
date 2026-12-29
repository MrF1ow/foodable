"""The foods domain: pure rules plus the flows the tools and routes adapt.

A port of ``domain/foods.ts`` (the catalog rules), the parts of ``foods.ts`` that
read an Open Food Facts hit, ``domain/product-score.ts`` and the usual-list rules.
One ``foods`` row is a food's identity: matching compares ``id`` alone
(``same_food``), names resolve through ``normalize_food_name``, and ``merge_foods``
repoints every reference. Nutrition is per 100 g (per 100 ml when
``nutrition_basis`` says so) and ``None`` is unknown, never zero. The Open Food
Facts quality columns are written only through ``set_food_quality``, where ``[]``
means OFF listed none and ``None`` that it said nothing.

The flows take a ``FoodsStore`` (``repository.py``) bound to one transaction.
"""

import copy
import json
import logging
import math
import re
from calendar import monthrange
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime
from decimal import Context, Decimal
from fractions import Fraction
from functools import cmp_to_key, lru_cache, partial
from typing import Any, Literal, NoReturn, Protocol, cast
from weakref import WeakKeyDictionary

from psycopg import errors as pg_errors

from foodable_api.core import clock, food_source, recipe_follow
from foodable_api.core import flags as feature_flags
from foodable_api.core import product_score as ps
from foodable_api.core.actor import Actor, SystemActor
from foodable_api.core.collation import locale_compare, sort_key
from foodable_api.core.db import (
    DatabaseError,
    Tx,
    advisory_xact_lock,
    lock_until_stable,
    run,
)
from foodable_api.core.dismissals import DismissalKey, key_string, lookup_dismissal_key
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.ids import is_pg_uuid, new_id
from foodable_api.core.js_date import parse as parse_date
from foodable_api.core.js_number import (
    math_round,
    number_to_string,
    string_to_number,
    to_number,
)
from foodable_api.core.js_text import (
    JS_SPACE_RUN,
    JS_WS,
    JS_WS_BODY,
    js_length,
    js_trim,
)
from foodable_api.core.notify import NotificationEvent, Notify
from foodable_api.core.permissions import Denied, can
from foodable_api.core.quantity import (
    ConversionRow,
    Factors,
    Refused,
    ResolvedFactors,
    ServingLine,
    canonical_unit_text,
    convert_amount,
    convert_quantity,
    dimension_of,
    from_grams,
    is_quantity_unit,
    resolve_factors,
    resolve_quantity_unit,
    to_grams,
)
from foodable_api.domains.foods import repository as repo
from foodable_api.domains.foods.repository import FoodLock, FoodsStore
from foodable_api.domains.foods.schemas import (
    ConceptRef,
    EffectiveFoodRow,
    FoodCatalog,
    FoodRow,
    UsualAmountRow,
)
from foodable_api.domains.foods.schemas import ProductRef as ProductRefRow
from foodable_api.domains.goals import service as goals_service
from foodable_api.domains.household import repository as household_repo
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.profile import service as profile
from foodable_api.domains.rules import repository as rules_repo
from foodable_api.domains.rules.service import ALLERGEN_OTHER, NAMED_ALLERGENS

logger = logging.getLogger(__name__)

type FoodKind = Literal["food", "supply"]
type NutritionBasis = Literal["100g", "100ml"]
type ConceptSource = Literal["name", "person"]
CONCEPT_SEARCH_LIMIT = 20
CONCEPT_QUERY_MIN = 2
CONCEPT_QUERY_MAX = 100

NUTRITION_SOURCES = ("openfoodfacts", "manual", "estimate", "recipe")
RESTOCK_SCHEDULES = ("weekly", "every_n_weeks", "monthly")
RESTOCK_MAX_EVERY_WEEKS = 104


class FoodsInputError(ApiError):
    """A catalog rule refused the input; the message is the person's to read."""

    def __init__(self, message: str) -> None:
        super().__init__(Code.invalid_input, message)


def js(value: float | int) -> str:
    """A number as a JS template literal writes it."""
    return number_to_string(float(value))


def iso_now() -> str:
    """``new Date().toISOString()`` on the api's clock."""
    at = clock.now()
    return at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z"


# ---------------------------------------------------------------------------
# The food


@dataclass(slots=True)
class Additive:
    tag: str
    risk: str | None


@dataclass(slots=True)
class FoodQuality:
    nutriscore_grade: str | None = None
    nova_group: int | None = None
    ecoscore_grade: str | None = None
    additives: list[Additive] | None = None
    allergens_tags: list[str] | None = None
    traces_tags: list[str] | None = None
    ingredients_analysis_tags: list[str] | None = None
    labels_tags: list[str] | None = None
    fetched_at: str = ""


@dataclass(slots=True)
class UsualAmount:
    amount: float
    unit: str


@dataclass(slots=True)
class Food:
    id: str
    household_id: str
    kind: FoodKind
    name: str
    normalized_name: str
    brand: str | None = None
    default_unit: str = "g"
    grams_per_each: float | None = None
    grams_per_ml: float | None = None
    serving: ServingLine | None = None
    nutrition_basis: NutritionBasis | None = None
    calories: float | None = None
    protein_g: float | None = None
    carbs_g: float | None = None
    fat_g: float | None = None
    fiber_g: float | None = None
    sugar_g: float | None = None
    saturated_fat_g: float | None = None
    alcohol_g: float | None = None
    caffeine_mg: float | None = None
    nutrition_source: str | None = None
    off_nutrient_levels: dict[str, str] | None = None
    allergens: list[str] = field(default_factory=lambda: [])
    off_source_id: str | None = None
    generic_food_id: str | None = None
    usual_product_id: str | None = None
    usual_store_id: str | None = None
    usual_amount: UsualAmount | None = None
    restock_schedule: str | None = None
    restock_every_weeks: int | None = None
    restock_paused: bool = False
    restock_when_low: bool = False
    restock_low_level: float | None = None
    last_restocked_on: str | None = None
    usual_added_at: str | None = None
    off_quality: FoodQuality | None = None
    # What a plain food with no usual product and no numbers of its own reads
    # (``resolve_product``): a product filed under it, or an Open Food Facts product
    # by its code with the kept fields as the copy held them, read as a lookup reads
    # them (``off_fallback_row``; shared, never changed). At most one of the two, and
    # a full-row write never touches them (``food_to_row`` leaves them out).
    fallback_product_id: str | None = None
    fallback_off_code: str | None = None
    fallback_off: food_source.FoodResult | None = None
    # The document ``fallback_off`` was read from, as stored (``refresh_fallback``
    # keeps it as it is, or replaces it whole).
    fallback_document: dict[str, Any] | None = None
    # The one thing a plain food was matched to (an OFF taxonomy id such as en:egg),
    # read and never written by a whole-row write (``food_to_row`` leaves it out).
    concept: str | None = None
    # Who set it: the name match (``name``) or a person (``person``, also on a food a
    # person cleared the concept of, so a rename does not match it again). Read and
    # never written by a whole-row write, as the concept is.
    concept_source: ConceptSource | None = None
    # Made by a quick log: its numbers are for one serving, whatever its basis says,
    # so a merge never passes them or its ``grams_per_each`` on, and typing any
    # nutrient (an edit, Add a usual filling in a macro) ends the mark.
    quick_logged: bool = False
    # Made while an MCP tool's handler ran (set on insert by ``insert_food`` alone;
    # never written by ``food_to_row``, so no edit, merge or whole-row write changes
    # it). Never sent: a view sends ``ai_icon`` for it.
    ai_made: bool = False
    created_by: str | None = None
    archived_at: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass(slots=True)
class ProductRef:
    id: str
    name: str
    brand: str | None


@dataclass(slots=True)
class EffectiveFood:
    """The food as recipes, stock, groceries and logs read it. ``product`` names the
    usual product only, never a fallback. ``source`` is where the numbers come from:
    ``usual`` (its usual product), ``custom`` (typed on the food), ``fallback`` (a
    product or an OFF product it falls back to) or ``own`` (its own columns, with no
    other source). ``food.quick_logged`` is true only while the food's own numbers
    are in use (``numbers_are_per_serving``)."""

    food: Food
    product: ProductRef | None
    source: Literal["usual", "custom", "fallback", "own"] = "own"


NUTRITION_BLOCK_KEYS = (
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
)
# The macros an OFF refresh fills (``OFF_FILL_KEYS``).
OFF_FILL_KEYS = (
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
)


def copy_food(row: Food) -> Food:
    """A deep copy, field by field: ``copy.deepcopy`` costs three times as much, and
    a catalog read copies every food (the serving line is frozen, so it is shared)."""
    out = copy.copy(row)
    out.allergens = list(row.allergens)
    if row.off_nutrient_levels is not None:
        out.off_nutrient_levels = dict(row.off_nutrient_levels)
    if row.usual_amount is not None:
        out.usual_amount = UsualAmount(row.usual_amount.amount, row.usual_amount.unit)
    if row.off_quality is not None:
        out.off_quality = copy.deepcopy(row.off_quality)
    return out


def same_food(a: Food | str, b: Food | str) -> bool:
    """Whether two rows (or ids) are one food: ``food_id`` alone decides."""
    left = a if isinstance(a, str) else a.id
    right = b if isinstance(b, str) else b.id
    return left == right


def family_of(food: Food) -> str:
    return food.generic_food_id or food.id


def basis_of(food: Food) -> NutritionBasis:
    return food.nutrition_basis or "100g"


def has_any_nutrient(food: _Nutrition) -> bool:
    return any(getattr(food, key) is not None for key in NUTRITION_BLOCK_KEYS)


def basis_adoptable(food: Food) -> bool:
    """The food's per-100 values are OFF's own or absent, never typed-in numbers."""
    return food.nutrition_source == "openfoodfacts" or (
        food.saturated_fat_g is None
        and all(getattr(food, key) is None for key in OFF_FILL_KEYS)
    )


# ---------------------------------------------------------------------------
# Names


_SPACE_RUN = JS_SPACE_RUN


def normalize_food_name(raw: str) -> str:
    """Trimmed, inner spaces collapsed, lower case: the name's identity key."""
    return _SPACE_RUN.sub(" ", js_trim(raw)).lower()


def normalize_brand(brand: str | None) -> str | None:
    if brand is None:
        return None
    trimmed = js_trim(brand)
    return trimmed or None


@lru_cache(maxsize=16384)
def _prepare_for_tokens(text: str) -> str:
    """Pure and called a few times per food on every duplicates read, so cached."""
    return normalize_food_name(text).replace("'", "").replace("&", " and ")


_NOT_ALNUM = re.compile(r"[^a-z0-9]+")


def loose_food_key(name: str) -> str:
    """The name with punctuation and case aside: "All-purpose flour" is
    "all purpose flour"."""
    return js_trim(_NOT_ALNUM.sub(" ", _prepare_for_tokens(name)))


def singularize_token(token: str) -> str:
    if len(token) > 3 and token.endswith("s"):
        return token[:-1]
    return token


_PLURAL_FREE_SS_ES_SINGULAR = frozenset({"molasses"})
_SS_US = re.compile(r"(ss|us)\Z")
_CONSONANT_Y = re.compile(r"[^aeiou]y\Z")
_SIBILANT_ES = re.compile(r"(ch|sh|x|z|ss|o)es\Z")
_SIBILANT_E = re.compile(r"(ch|sh|x|z|ss|o)e\Z")


def _plural_free_token(token: str) -> str:
    if _SS_US.search(token):
        return token
    if token in _PLURAL_FREE_SS_ES_SINGULAR:
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "i"
    if len(token) > 3 and token.endswith("ie"):
        return token[:-1]
    if _CONSONANT_Y.search(token):
        return token[:-1] + "i"
    if _SIBILANT_ES.search(token):
        return token[:-2]
    if _SIBILANT_E.search(token):
        return token[:-1]
    if len(token) <= 3:
        return token
    single = singularize_token(token)
    return token if single == token else _plural_free_token(single)


def plural_free_food_key(name: str) -> str:
    """``loose_food_key`` with each word's plural ending removed ("Eggs" is "egg")."""
    loose = loose_food_key(name)
    if not loose:
        return ""
    return " ".join(_plural_free_token(token) for token in loose.split(" "))


def food_name_tokens(text: str) -> list[str]:
    """The words of a name, singular, for word matching."""
    prepared = _NOT_ALNUM.sub(" ", _prepare_for_tokens(text))
    return [singularize_token(t) for t in js_trim(prepared).split(" ") if t]


async def assign_concept(store: FoodsStore, name: str) -> str | None:
    """The one taxonomy entry whose English name or slug a food named ``name`` folds
    to, else ``None``. Both sides are folded by ``plural_free_food_key`` (the taxonomy
    when it is loaded, the name here), whatever the household's setting for plurals is:
    the setting decides what is one food in the household, not what an ingredient is.
    Two entries (one by its name, another by its slug, or two with one name) are no
    match: the name does not say which."""
    return one_concept(await concept_matches(store, name))


async def concept_matches(store: FoodsStore, name: str) -> list[str]:
    """The taxonomy entries a food named ``name`` folds to (``assign_concept`` takes
    the one there is): none, one, or the first two when it stands for several."""
    key = plural_free_food_key(name)
    if not key:
        return []
    return await store.concepts_folding_to(key)


def one_concept(found: Sequence[str]) -> str | None:
    """The entry a name stands for when the taxonomy has exactly one that it folds to:
    the one rule of the name match, for a food made now and for the sync's pass over
    every food."""
    return found[0] if len(found) == 1 else None


def own_off_key(food: Food) -> str | None:
    """The code of the Open Food Facts row that is the food's own, in OFF's form of
    the barcode it was scanned with, whatever its source says now: the one pick that
    is no pick of an ingredient (``set_concept``, a rename)."""
    digits = food_source.normalize_barcode(food.off_source_id)
    return None if digits is None else food_source.off_key(digits)


def concept_slug_name(concept: str) -> str:
    """The name an entry with no English name is shown by: its id without the
    language prefix, hyphens as spaces ("en:black-pepper" is "black pepper"). An
    ingredient a person set that a newer taxonomy no longer has is shown by it too."""
    slug = concept.split(":", 1)[1] if ":" in concept else concept
    return slug.replace("-", " ")


def concept_name(concept: str, name_en: str | None) -> str:
    return name_en or concept_slug_name(concept)


async def set_concept(
    store: FoodsStore, household_id: str, food_id: str, concept: str | None
) -> Food:
    """A person sets a plain food's ingredient (an entry of the taxonomy), or clears it
    with ``None``: either way the source is the person's, so a rename does not match
    the name again. Refuses an id the taxonomy does not have (``unknown_concept``) and
    a food that is not a plain food (``not_a_plain_food``), by name or by brand: a
    branded or scanned food a person gives an ingredient merges like any other.

    A different ingredient says the old match was wrong: the pick of the old one goes
    (never the food's own Open Food Facts code, never a bought product), the fallback
    is chosen again, searching the new one once the copy is whole, and with
    ``strict-macros`` on a food left with no numbers is refused (``last_numbers``) and
    nothing is written. The same ingredient again only takes the person's name for
    it, and writes nothing at all when it is theirs already. The plain food is locked
    ``no key update`` with its products, step 0 of the lock order."""
    if not is_pg_uuid(food_id):
        raise FoodsInputError("Unknown food.")

    async def plan() -> dict[str, FoodLock]:
        return await with_plain_foods(store, household_id, {food_id: "no key update"})

    await lock_foods_until_stable(store, household_id, plan)
    current = await get_food(store, household_id, food_id)
    if current is None or current.archived_at:
        raise FoodsInputError("Unknown food.")
    if current.kind != "food" or current.generic_food_id is not None:
        raise ApiError(
            Code.not_a_plain_food,
            f"{current.name} is not a plain food, so it has no ingredient.",
            food_id=food_id,
        )
    if concept is not None and not await store.concept_exists(concept):
        raise ApiError(
            Code.unknown_concept, "That is not an ingredient Foodable knows."
        )
    if (current.concept, current.concept_source) == (concept, "person"):
        return current
    changing = concept != current.concept
    was = (
        await standing_of(store, household_id, [food_id])
        if changing and await strict_macros_on(household_id)
        else {}
    )
    await store.set_concept_by_person(household_id, food_id, concept, iso_now())
    if changing:
        own_code = own_off_key(current)
        await store.drop_concept_pick(household_id, food_id, own_code)
        changed = await refresh_for_event(store, household_id, [food_id])
        await refuse_lost_numbers(store, household_id, was, "cleared")
        recipe_follow.note_fallbacks_changed(household_id, [food_id, *changed])
    saved = await get_food(store, household_id, food_id)
    if saved is None:
        raise FoodsInputError("Unknown food.")
    return saved


async def search_concepts(
    store: FoodsStore, text: str | None, limit: int = CONCEPT_SEARCH_LIMIT
) -> list[tuple[str, str]]:
    """The taxonomy entries a person's text names, as ``(id, name)``: the text trimmed
    and 2 to 100 characters long (UTF-16 units, as everywhere), else a refusal; the
    closest first, at most ``limit``, in an order that is the same on every call."""
    trimmed = js_trim(text or "")
    length = js_length(trimmed)
    if length < CONCEPT_QUERY_MIN or length > CONCEPT_QUERY_MAX:
        raise ApiError(
            Code.bad_request,
            f"Type {CONCEPT_QUERY_MIN} to {CONCEPT_QUERY_MAX} characters to search "
            "ingredients.",
        )
    rows = await store.search_concepts(
        trimmed.lower(), plural_free_food_key(trimmed), limit
    )
    return [(str(r["id"]), concept_name(str(r["id"]), r["name_en"])) for r in rows]


def food_display_name(food: Food) -> str:
    """A food's name with its brand, as lists show it: "Milk (Horizon)"."""
    return f"{food.name} ({food.brand})" if food.brand else food.name


# ---------------------------------------------------------------------------
# Rows


def _text_array(value: object) -> list[str] | None:
    if value is None or not isinstance(value, list):
        return None
    return [str(item) for item in cast("list[object]", value)]


def _grade(value: object) -> str | None:
    if value is None:
        return None
    g = str(value).strip().lower()
    return g if g in ("a", "b", "c", "d", "e") else None


def _ecoscore(value: object) -> str | None:
    if value is None:
        return None
    g = str(value).strip().lower()
    return g if g in ("a-plus", "a", "b", "c", "d", "e", "f") else None


def _nova(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)  # pyright: ignore[reportArgumentType]
    except TypeError, ValueError:
        return None
    return int(n) if n in (1, 2, 3, 4) else None


def _number(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, int | float):
        return value  # pyright: ignore[reportReturnType]
    try:
        return float(str(value))
    except ValueError:
        return float("nan")


def off_quality_from_row(row: Mapping[str, Any]) -> FoodQuality | None:
    raw_at = row.get("off_quality_fetched_at")
    fetched_at = None if raw_at is None or not str(raw_at).strip() else str(raw_at)
    if fetched_at is None:
        return None
    tags = _text_array(row.get("additives_tags"))
    return FoodQuality(
        nutriscore_grade=_grade(row.get("nutriscore_grade")),
        nova_group=_nova(row.get("nova_group")),
        ecoscore_grade=_ecoscore(row.get("ecoscore_grade")),
        additives=None
        if tags is None
        else [Additive(tag, additive_risk(tag)) for tag in tags],
        allergens_tags=_text_array(row.get("allergens_tags")),
        traces_tags=_text_array(row.get("traces_tags")),
        ingredients_analysis_tags=_text_array(row.get("ingredients_analysis_tags")),
        labels_tags=_text_array(row.get("labels_tags")),
        fetched_at=fetched_at,
    )


def off_quality_row_fields(q: FoodQuality | None) -> dict[str, Any]:
    if q is None:
        return {
            "nutriscore_grade": None,
            "nova_group": None,
            "ecoscore_grade": None,
            "additives_tags": None,
            "allergens_tags": None,
            "traces_tags": None,
            "ingredients_analysis_tags": None,
            "labels_tags": None,
            "off_quality_fetched_at": None,
        }
    return {
        "nutriscore_grade": q.nutriscore_grade,
        "nova_group": q.nova_group,
        "ecoscore_grade": q.ecoscore_grade,
        "additives_tags": None if q.additives is None else [a.tag for a in q.additives],
        "allergens_tags": q.allergens_tags,
        "traces_tags": q.traces_tags,
        "ingredients_analysis_tags": q.ingredients_analysis_tags,
        "labels_tags": q.labels_tags,
        "off_quality_fetched_at": q.fetched_at,
    }


_NUTRIENT_LEVELS = frozenset({"low", "moderate", "high"})


def filter_off_nutrient_levels(raw: object) -> dict[str, str] | None:
    """Only OFF's low/moderate/high values; empty or invalid input is ``None``."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, str] = {}
    for key, value in raw.items():  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(value, str):
            continue
        level = js_trim(value).lower()
        if level in _NUTRIENT_LEVELS:
            out[str(key)] = level  # pyright: ignore[reportUnknownArgumentType]
    return out or None


def _serving_from_row(row: Mapping[str, Any]) -> ServingLine | None:
    raw = row.get("serving_amount")
    amount = float("nan") if raw is None else _number(raw)
    unit = row.get("serving_unit")
    if amount is None or not (amount > 0) or unit not in ("g", "ml"):
        return None
    label = row.get("serving_label")
    text = (
        label if isinstance(label, str) and js_trim(label) else f"{js(amount)} {unit}"
    )
    return ServingLine(text, amount, unit)


def _schedule_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    schedule = row.get("restock_schedule")
    every = _number(row.get("restock_every_weeks"))
    low = _number(row.get("restock_low_level"))
    last = row.get("last_restocked_on")
    return {
        "restock_schedule": schedule if schedule in RESTOCK_SCHEDULES else None,
        "restock_every_weeks": int(every)
        if every is not None and every == every and every.is_integer() and every > 0
        else None,
        "restock_paused": row.get("restock_paused") is True,
        "restock_when_low": row.get("restock_when_low") is True,
        "restock_low_level": low
        if low is not None and low == low and abs(low) != float("inf")
        else None,
        "last_restocked_on": None if last in (None, "") else str(last)[:10],
    }


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def writable_document(value: object) -> bool:
    """Whether a document read from JSON can be written back to a ``jsonb`` column as
    it was read: every number finite (a number past a double's range is infinity to
    Python, which JSON has no word for, so ``json.dumps`` writes ``Infinity`` and
    Postgres refuses it) and every text one ``jsonb`` takes (no NUL, no lone
    surrogate). A walk with no recursion, so how deep the document nests costs
    nothing."""
    pending: list[object] = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key, inner in cast("dict[object, object]", item).items():
                pending.append(key)
                pending.append(inner)
        elif isinstance(item, list):
            pending.extend(cast("list[object]", item))
        elif isinstance(item, float):
            if not math.isfinite(item):
                return False
        elif isinstance(item, str):
            if "\x00" in item:
                return False
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return False
    return True


def _stored_document(value: object) -> dict[str, Any] | None:
    """An OFF document as the fallback stores it, from the JSON text a read gives or
    the object: the one place a document enters the catalog's fallback, whether it
    came from a row of the copy or from a food's own column. ``None`` for anything
    that is not an object and for a document that cannot be written back as it was
    read (``writable_document``), however it fails: such a document is no row, so one
    odd row never fails a read or the other rows' write."""
    try:
        parsed: object = json.loads(value) if isinstance(value, str) else value
    except Exception:  # a document that cannot be read is no document
        return None
    if not isinstance(parsed, dict):
        return None
    document = cast("dict[str, Any]", parsed)
    if not writable_document(document):
        return None
    return document


def food_from_row(row: Mapping[str, Any]) -> Food:
    source = row.get("nutrition_source")
    usual_unit_raw = row.get("usual_unit")
    usual_amt = (
        _number(row.get("usual_amount"))
        if row.get("usual_amount") is not None
        and usual_unit_raw is not None
        and js_trim(str(usual_unit_raw)) != ""
        else None
    )
    usual = (
        UsualAmount(usual_amt, js_trim(str(usual_unit_raw)))
        if usual_amt is not None
        and usual_amt == usual_amt
        and abs(usual_amt) != float("inf")
        and usual_amt > 0
        else None
    )
    allergens = row.get("allergens")
    basis = row.get("nutrition_basis")
    off_code = _text_or_none(row.get("fallback_off_code"))
    document = None if off_code is None else _stored_document(row.get("fallback_off"))
    return Food(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        kind="supply" if row.get("kind") == "supply" else "food",
        name=str(row["name"]),
        normalized_name=str(row["normalized_name"]),
        brand=_text_or_none(row.get("brand")),
        default_unit=str(
            row.get("default_unit") if row.get("default_unit") is not None else "g"
        ),
        grams_per_each=_number(row.get("grams_per_each")),
        grams_per_ml=_number(row.get("grams_per_ml")),
        serving=_serving_from_row(row),
        nutrition_basis=basis if basis in ("100g", "100ml") else None,
        calories=_number(row.get("calories")),
        protein_g=_number(row.get("protein_g")),
        carbs_g=_number(row.get("carbs_g")),
        fat_g=_number(row.get("fat_g")),
        fiber_g=_number(row.get("fiber_g")),
        sugar_g=_number(row.get("sugar_g")),
        saturated_fat_g=_number(row.get("saturated_fat_g")),
        alcohol_g=_number(row.get("alcohol_g")),
        caffeine_mg=_number(row.get("caffeine_mg")),
        nutrition_source=source if source in NUTRITION_SOURCES else None,
        off_nutrient_levels=filter_off_nutrient_levels(row.get("off_nutrient_levels")),
        allergens=[str(a) for a in cast("list[object]", allergens)]
        if isinstance(allergens, list)
        else [],
        off_source_id=_text_or_none(row.get("off_source_id")),
        generic_food_id=_text_or_none(row.get("generic_food_id")),
        usual_product_id=_text_or_none(row.get("usual_product_id")),
        usual_store_id=_text_or_none(row.get("usual_store_id")),
        usual_amount=usual,
        **_schedule_from_row(row),
        usual_added_at=_text_or_none(row.get("usual_added_at")),
        off_quality=off_quality_from_row(row),
        fallback_product_id=_text_or_none(row.get("fallback_product_id")),
        fallback_off_code=off_code,
        fallback_off=None
        if off_code is None or document is None
        else food_source.off_fallback_row(document, off_code),
        fallback_document=document,
        concept=_text_or_none(row.get("concept")),
        concept_source="name"
        if row.get("concept_source") == "name"
        else "person"
        if row.get("concept_source") == "person"
        else None,
        quick_logged=row.get("quick_logged") is True,
        ai_made=row.get("ai_made") is True,
        created_by=_text_or_none(row.get("created_by")),
        archived_at=_text_or_none(row.get("archived_at")),
        created_at=str(row.get("created_at") or ""),
        updated_at=str(row.get("updated_at") or ""),
    )


def food_to_row(food: Food) -> dict[str, Any]:
    """Every column a write sets, the quality columns from ``off_quality``. The
    fallback columns and the concept are not among them: a whole-row write never
    overwrites a fallback a refresh stored, and a fallback is only ever set by its own
    update."""
    return {
        "id": food.id,
        "household_id": food.household_id,
        "kind": food.kind,
        "name": food.name,
        "normalized_name": food.normalized_name,
        "brand": food.brand,
        "default_unit": food.default_unit,
        "grams_per_each": food.grams_per_each,
        "grams_per_ml": food.grams_per_ml,
        "serving_label": food.serving.label if food.serving else None,
        "serving_amount": food.serving.amount if food.serving else None,
        "serving_unit": food.serving.unit if food.serving else None,
        "nutrition_basis": food.nutrition_basis,
        "calories": food.calories,
        "protein_g": food.protein_g,
        "carbs_g": food.carbs_g,
        "fat_g": food.fat_g,
        "fiber_g": food.fiber_g,
        "sugar_g": food.sugar_g,
        "saturated_fat_g": food.saturated_fat_g,
        "alcohol_g": food.alcohol_g,
        "caffeine_mg": food.caffeine_mg,
        "nutrition_source": food.nutrition_source,
        "off_nutrient_levels": food.off_nutrient_levels,
        "allergens": list(food.allergens),
        "off_source_id": food.off_source_id,
        "generic_food_id": food.generic_food_id,
        "usual_product_id": food.usual_product_id,
        "usual_store_id": food.usual_store_id,
        "usual_amount": food.usual_amount.amount if food.usual_amount else None,
        "usual_unit": food.usual_amount.unit if food.usual_amount else None,
        "restock_schedule": food.restock_schedule,
        "restock_every_weeks": food.restock_every_weeks,
        "restock_paused": food.restock_paused,
        "restock_when_low": food.restock_when_low,
        "restock_low_level": food.restock_low_level,
        "last_restocked_on": food.last_restocked_on,
        "usual_added_at": food.usual_added_at,
        **off_quality_row_fields(food.off_quality),
        "quick_logged": food.quick_logged,
        "created_by": food.created_by,
        "archived_at": food.archived_at,
        "created_at": food.created_at,
        "updated_at": food.updated_at,
    }


def new_food_from_patch(
    household_id: str,
    kind: FoodKind,
    name: str,
    brand: str | None,
    patch: FoodPatch,
) -> Food:
    """A new row that already has the patch's nutrients and source. Making a food is no
    edit of one: numbers copied from a lookup keep the ``openfoodfacts`` sent with them,
    so a later scan of the barcode still fills what they left out."""
    given = (*_PATCH_NUTRIENTS, "nutrition_source")
    fields = {k: getattr(patch, k) for k in given if patch.given(k)}
    for key in _PATCH_NUTRIENTS:
        if key in fields:
            fields[key] = parse_typed_nutrient(key, fields[key])
    return new_food(household_id, kind, name, brand=brand, **fields)


def new_food(household_id: str, kind: FoodKind, name: str, **fields: Any) -> Food:
    """A new row: a fresh id, the name trimmed, the brand trimmed or ``None``."""
    trimmed = js_trim(name)
    stamp = iso_now()
    brand = fields.pop("brand", None)
    return Food(
        id=new_id(),
        household_id=household_id,
        kind=kind,
        name=trimmed,
        normalized_name=normalize_food_name(trimmed),
        brand=normalize_brand(brand),
        created_at=stamp,
        updated_at=stamp,
        **fields,
    )


# ---------------------------------------------------------------------------
# Additives: the api's copy of ``apps/web/src/view/lib/additive-risk.ts``, which is
# generated from OFF's taxonomy.

_ADDITIVE_HIGH = (
    "155 200 202 210 211 212 213 220 221 222 223 224 226 227 228 250 251 252 338 "
    "339 340 341 343 407 407a 450 451 452 459 473 481 482 491 492 493 494 495 621"
)
_ADDITIVE_MODERATE = "131 133 142 150c 432 433 434 435 436 507 508 509 511 960"
_ADDITIVE_NONE = "122 123 129 132 150a 150b 150d 151 1520 170i 315 316 951"
ADDITIVE_RISK: Mapping[str, str] = {
    **{f"en:e{code}": "high" for code in _ADDITIVE_HIGH.split()},
    **{f"en:e{code}": "moderate" for code in _ADDITIVE_MODERATE.split()},
    **{f"en:e{code}": "none" for code in _ADDITIVE_NONE.split()},
}


def additive_risk(tag: str) -> str | None:
    return ADDITIVE_RISK.get(js_trim(tag).lower())


# ---------------------------------------------------------------------------
# The effective food (``effectiveFood``)


def merge_allergens(plain: Sequence[str], *others: Sequence[str]) -> list[str]:
    """Each list's codes in the order they first appear, once each, as a list of its
    own: the food's, then each of the others'."""
    out: list[str] = []
    seen: set[str] = set()
    for codes in (plain, *others):
        for code in codes:
            if code not in seen:
                seen.add(code)
                out.append(code)
    return out


class _Macros(Protocol):
    """The four numbers and the source a food's own row holds (a stored food or a
    catalog row)."""

    @property
    def calories(self) -> float | None: ...
    @property
    def protein_g(self) -> float | None: ...
    @property
    def carbs_g(self) -> float | None: ...
    @property
    def fat_g(self) -> float | None: ...
    @property
    def nutrition_source(self) -> str | None: ...


class _Nutrition(_Macros, Protocol):
    """The macros and the rest of the nutrients a food's own row holds."""

    @property
    def fiber_g(self) -> float | None: ...
    @property
    def sugar_g(self) -> float | None: ...
    @property
    def alcohol_g(self) -> float | None: ...
    @property
    def caffeine_mg(self) -> float | None: ...


class Resolvable(_Nutrition, Protocol):
    """What ``resolve_product`` reads of a food: a stored food or a row of the
    catalog."""

    @property
    def id(self) -> str: ...
    @property
    def household_id(self) -> str: ...
    @property
    def kind(self) -> str: ...
    @property
    def generic_food_id(self) -> str | None: ...
    @property
    def usual_product_id(self) -> str | None: ...
    @property
    def fallback_product_id(self) -> str | None: ...
    @property
    def fallback_off(self) -> Mapping[str, Any] | None: ...
    @property
    def archived_at(self) -> str | None: ...


MACRO_KEYS = ("calories", "protein_g", "carbs_g", "fat_g")


def has_all_macros(food: _Macros) -> bool:
    """Whether the row's own calories, protein, carbs and fat are all set."""
    return all(getattr(food, key) is not None for key in MACRO_KEYS)


def has_custom_numbers(food: _Macros) -> bool:
    """Whether numbers were typed on the food itself: all four macros are set on its
    own row, and they did not come from Open Food Facts. Any other source counts
    (``manual``, ``estimate``, ``recipe`` or none), and one to three macros are no
    custom numbers. Read from columns that exist, on every read, so an edit takes
    effect at once whichever api version wrote it."""
    return has_all_macros(food) and food.nutrition_source != "openfoodfacts"


def off_fallback_numbers(hit: Mapping[str, Any]) -> dict[str, float | None] | None:
    """An OFF fallback's per-100 numbers (``catalog_nutrition_from_off``), or ``None``
    unless its calories, protein, carbs and fat are all there per 100. The row's
    top-level macros are per serving when OFF gives serving values, so a product
    with only per-serving numbers has none."""
    per_100 = hit.get("per_100")
    if not isinstance(per_100, Mapping):
        return None
    numbers = catalog_nutrition_from_off(hit)
    if any(numbers[key] is None for key in MACRO_KEYS):
        return None
    return numbers


@dataclass(frozen=True, slots=True)
class NumbersFrom[F: Resolvable]:
    """Where a plain food's numbers come from (``resolve_product``): ``usual`` is the
    live usual product filed under it, whatever its numbers (it stays the food's named
    product, and gives its store and usual amount and, after a fallback, its
    conversion factors); ``source`` is ``usual`` (that product's numbers), ``custom``
    (the food's own, typed on it), ``fallback`` (``fallback``'s numbers, or the OFF
    numbers in ``fallback_off``) or ``own`` (the food's own columns, such as one to
    three macros with no fallback, or no numbers at all)."""

    source: Literal["usual", "custom", "fallback", "own"]
    usual: F | None = None
    fallback: F | None = None
    fallback_off: Mapping[str, Any] | None = None


def live_usual[F: Resolvable](food: F, catalog: Mapping[str, F]) -> F | None:
    """The usual product a plain food reads: live and filed under it."""
    if food.generic_food_id or not food.usual_product_id:
        return None
    u = catalog.get(food.usual_product_id)
    if u is None or u.archived_at or u.generic_food_id != food.id:
        return None
    return u


def stored_fallback[F: Resolvable](
    food: F, catalog: Mapping[str, F]
) -> tuple[F | None, Mapping[str, Any] | None]:
    """The fallback a plain food has stored, as far as a read can use it: a product
    that is live, filed under the food, of its household and has all four macros, else
    the OFF numbers kept on the food when they hold all four per 100. A product that
    is gone, archived, filed elsewhere, of another household or short of a macro
    counts as none, so the food reads
    its own columns until the next refresh changes the pick. The ids of the
    household's own rows only: ``catalog`` is read inside it."""
    if food.generic_food_id or food.kind == "supply":
        return None, None
    if food.fallback_product_id:
        product = catalog.get(food.fallback_product_id)
        if (
            product is not None
            and not product.archived_at
            and product.generic_food_id == food.id
            and product.household_id == food.household_id
            and has_all_macros(product)
        ):
            return product, None
        return None, None
    if food.fallback_off is not None and off_fallback_numbers(food.fallback_off):
        return None, food.fallback_off
    return None, None


def resolve_product[F: Resolvable](food: F, catalog: Mapping[str, F]) -> NumbersFrom[F]:
    """Where a food's numbers come from, in this order: its usual product (one with
    no nutrients counts as no usual for the numbers), the custom numbers typed on
    it, its stored fallback, then its own columns. A product (a food filed under
    another) reads its own. The one place the order is decided: the numbers, the
    factors and the badge all read it."""
    if food.generic_food_id:
        return NumbersFrom("own")
    usual = live_usual(food, catalog)
    if usual is not None and has_any_nutrient(usual):
        return NumbersFrom("usual", usual)
    if has_custom_numbers(food):
        return NumbersFrom("custom", usual)
    product, off = stored_fallback(food, catalog)
    if product is not None or off is not None:
        return NumbersFrom("fallback", usual, product, off)
    return NumbersFrom("own", usual)


def _nutrition_block(source: Food) -> dict[str, Any]:
    return {
        **{key: getattr(source, key) for key in NUTRITION_BLOCK_KEYS},
        "saturated_fat_g": source.saturated_fat_g,
        "nutrition_source": source.nutrition_source,
        "nutrition_basis": source.nutrition_basis,
    }


def _off_block(hit: Mapping[str, Any]) -> dict[str, Any]:
    """An OFF fallback's numbers as the effective food's nutrition block: per 100 g or
    per 100 ml as the product says, never the per-serving top-level values."""
    numbers = catalog_nutrition_from_off(hit)
    basis = hit.get("nutrition_basis")
    return {
        **{key: numbers.get(key) for key in NUTRITION_BLOCK_KEYS},
        "saturated_fat_g": numbers["saturated_fat_g"],
        "nutrition_source": "openfoodfacts",
        "nutrition_basis": basis if basis in ("100g", "100ml") else "100g",
    }


def conversion_row(food: Food) -> ConversionRow:
    return ConversionRow(
        food.id, food.name, food.grams_per_ml, food.grams_per_each, food.serving
    )


def _off_conversion_row(food: Food, hit: Mapping[str, Any]) -> ConversionRow:
    """What an OFF fallback offers a conversion: the weight of one piece and the
    serving it states, as a scan of the same product would have stored them. It
    carries the plain food's id and name, so nothing names the OFF product."""
    return ConversionRow(
        food.id,
        food.name,
        None,
        grams_per_each_from_off(hit),
        serving_from_off(hit),
    )


def _fallback_conversion_row(food: Food, nf: NumbersFrom[Food]) -> ConversionRow | None:
    """What the fallback the numbers come from offers a conversion, under the plain
    food's id and name: a conversion that read it never names the product."""
    if nf.fallback_off is not None:
        return _off_conversion_row(food, nf.fallback_off)
    if nf.fallback is not None:
        product = nf.fallback
        return ConversionRow(
            food.id,
            food.name,
            product.grams_per_ml,
            product.grams_per_each,
            product.serving,
        )
    return None


def resolved_factors(food: Food, nf: NumbersFrom[Food]) -> ResolvedFactors:
    """The conversion factors of a plain food, each from the first source that has it:
    the fallback the numbers come from (only when they do), then the usual product,
    then the food's own row. A usual product with no nutrients still gives its
    factors, and a food whose numbers come from the usual, custom numbers or its own
    columns reads the usual first, as it always did."""
    own = resolve_factors(
        conversion_row(food), None if nf.usual is None else conversion_row(nf.usual)
    )
    lead = _fallback_conversion_row(food, nf) if nf.source == "fallback" else None
    if lead is None:
        return own
    first = resolve_factors(lead, None)
    return ResolvedFactors(
        grams_per_ml=first.grams_per_ml or own.grams_per_ml,
        grams_per_each=first.grams_per_each or own.grams_per_each,
    )


def _effective_nutrition(food: Food, nf: NumbersFrom[Food]) -> EffectiveFood:
    """The effective food's numbers, basis, store and usual amount, and the product it
    is named by (the usual, only ever the usual: a fallback is never a product the
    food shows or stocks). The numbers come from the one source ``nf`` names."""
    u = nf.usual
    if u is None and nf.source != "fallback":
        return EffectiveFood(copy_food(food), None, nf.source)
    if nf.source == "usual" and u is not None:
        block = _nutrition_block(u)
    elif nf.source == "fallback" and nf.fallback is not None:
        block = _nutrition_block(nf.fallback)
    elif nf.source == "fallback" and nf.fallback_off is not None:
        block = _off_block(nf.fallback_off)
    else:
        block = _nutrition_block(food)
    block_basis = block["nutrition_basis"] or "100g"
    saturated = block["saturated_fat_g"]
    # A saturated fat the numbers' source lacks is filled from the food's own row. When
    # a fallback gives the numbers, a usual product with no nutrients adds nothing.
    if (
        saturated is None
        and u is not None
        and nf.source != "fallback"
        and basis_of(u) == block_basis
    ):
        saturated = u.saturated_fat_g
    if saturated is None and basis_of(food) == block_basis:
        saturated = food.saturated_fat_g
    if u is None:
        eff = replace(copy_food(food), **block)
        eff.saturated_fat_g = saturated
        return EffectiveFood(eff, None, nf.source)
    usual_amount = u.usual_amount or food.usual_amount
    eff = replace(
        copy_food(food),
        **block,
        usual_store_id=u.usual_store_id or food.usual_store_id,
        usual_amount=None
        if usual_amount is None
        else UsualAmount(usual_amount.amount, usual_amount.unit),
    )
    eff.saturated_fat_g = saturated
    return EffectiveFood(eff, ProductRef(u.id, u.name, u.brand), nf.source)


def fallback_allergens(nf: NumbersFrom[Food]) -> list[str]:
    """The allergens of the fallback a food's numbers come from: a bought product's own
    list, or an Open Food Facts product's as a scan of it reads them
    (``allergens_of_hit``). Numbers from anywhere else (custom numbers, a usual product
    with numbers, a food's own columns) have no fallback, so they add none."""
    if nf.fallback is not None:
        return list(nf.fallback.allergens)
    if nf.fallback_off is not None:
        return allergens_of_hit(nf.fallback_off)
    return []


def joined_allergens(food: Food, nf: NumbersFrom[Food]) -> list[str]:
    """A plain food's allergens as it is read: its own, then its usual product's (a
    usual with no nutrients still adds its own), then the fallback's its numbers come
    from, each once, in that order. Joined when the food is read and never written onto
    it, so they go when the usual or the fallback does."""
    usual = [] if nf.usual is None else nf.usual.allergens
    return merge_allergens(food.allergens, usual, fallback_allergens(nf))


def numbers_are_per_serving(food: Food, source: str) -> bool:
    """Whether the numbers a food is read by are one serving's: it is a quick log
    (``quick_logged``) and its own numbers are the ones in use (``source`` is
    ``custom``, or ``own`` for the one to three it may hold), not a usual product's or a
    fallback's, whose weights then apply as for any food. The one rule behind
    ``per_serving`` in the views and the tools' words and ``Factors.per_serving``."""
    return food.quick_logged and source in ("own", "custom")


def effective_food(food: Food, catalog: Mapping[str, Food]) -> EffectiveFood:
    """The food's numbers from ``resolve_product`` (the usual product's where it has
    any, else custom numbers, a stored fallback or its own columns) and the
    conversion factors ``resolved_factors`` reads (the fallback's the numbers come
    from, then the usual product's, then the plain food's). Only a usual product is
    named in ``product``: a fallback is never a product the food shows or stocks.

    On the food it holds, ``quick_logged`` is the mark only while the food's own numbers
    are in use (``numbers_are_per_serving``): every reader that builds conversion
    factors from it (``Factors.per_serving``) then reads the numbers as one serving's,
    and one whose numbers come from a usual product or a fallback reads none."""
    nf = resolve_product(food, catalog)
    eff = _effective_nutrition(food, nf)
    eff.food.allergens = joined_allergens(food, nf)
    eff.food.quick_logged = numbers_are_per_serving(food, nf.source)
    factors = resolved_factors(food, nf)
    eff.food.grams_per_ml = factors.grams_per_ml.value if factors.grams_per_ml else None
    eff.food.grams_per_each = (
        factors.grams_per_each.value if factors.grams_per_each else None
    )
    return eff


def conversion_factors(plain: Food, usual: Food | None) -> ResolvedFactors:
    return resolve_factors(
        conversion_row(plain), conversion_row(usual) if usual else None
    )


# ---------------------------------------------------------------------------
# Merging two foods' fields (``mergedFoodFields``)


def _merge_tags(keep: list[str] | None, drop: list[str] | None) -> list[str] | None:
    if keep is not None:
        return list(keep)
    if drop is not None:
        return list(drop)
    return None


def merge_off_quality(
    keep: FoodQuality | None, drop: FoodQuality | None
) -> FoodQuality | None:
    if keep is None and drop is None:
        return None
    if keep is None:
        return copy.deepcopy(drop)
    if drop is None:
        return copy.deepcopy(keep)
    additives = keep.additives if keep.additives is not None else drop.additives
    return FoodQuality(
        nutriscore_grade=keep.nutriscore_grade or drop.nutriscore_grade,
        nova_group=keep.nova_group or drop.nova_group,
        ecoscore_grade=keep.ecoscore_grade or drop.ecoscore_grade,
        additives=None if additives is None else copy.deepcopy(additives),
        allergens_tags=_merge_tags(keep.allergens_tags, drop.allergens_tags),
        traces_tags=_merge_tags(keep.traces_tags, drop.traces_tags),
        ingredients_analysis_tags=_merge_tags(
            keep.ingredients_analysis_tags, drop.ingredients_analysis_tags
        ),
        labels_tags=_merge_tags(keep.labels_tags, drop.labels_tags),
        fetched_at=keep.fetched_at,
    )


def _merged_schedule(keep: Food, drop: Food) -> dict[str, Any]:
    take_drop = keep.restock_schedule is None and drop.restock_schedule is not None
    neither = keep.restock_schedule is None and drop.restock_schedule is None
    if neither:
        paused = keep.restock_paused or drop.restock_paused
        when_low = keep.restock_when_low or drop.restock_when_low
    else:
        side = drop if take_drop else keep
        paused, when_low = side.restock_paused, side.restock_when_low
    days = sorted(d for d in (keep.last_restocked_on, drop.last_restocked_on) if d)
    low = keep.restock_low_level
    if low is None and keep.usual_amount is None:
        low = drop.restock_low_level
    return {
        "restock_schedule": drop.restock_schedule
        if take_drop
        else keep.restock_schedule,
        "restock_every_weeks": drop.restock_every_weeks
        if take_drop
        else keep.restock_every_weeks,
        "restock_paused": paused,
        "restock_when_low": when_low,
        "restock_low_level": low,
        "last_restocked_on": days[-1] if days else None,
    }


def numbers_come_from_drop(keep: Food, drop: Food, *, picked: bool = False) -> bool:
    """Whether the kept food ends with the dropped food's numbers: the one rule of
    every merge.

    A quick-logged dropped food gives none (its numbers are per serving), unless
    ``picked``, the web's pair merge, where the person has already chosen which
    numbers stay: the kept food's own then stand whatever the other has, and only a
    kept food with none takes the dropped one's. Otherwise a kept food with custom
    numbers keeps them (a quick-logged one has none: its numbers are per serving),
    one without takes the dropped food's custom numbers, and when neither food has
    custom numbers the kept food keeps what it has and a kept food with none takes the
    dropped food's."""
    fills = not has_any_nutrient(keep) and has_any_nutrient(drop)
    if picked:
        return fills
    if drop.quick_logged:
        return False
    if has_custom_numbers(keep) and not keep.quick_logged:
        return False
    if has_custom_numbers(drop):
        return True
    return fills


def merged_food_fields(
    keep: Food, drop: Food, *, picked: bool = False
) -> dict[str, Any]:
    """The kept food's fields with its unknowns filled from the dropped one.

    The numbers are those of one food, whole: its nutrients, saturated fat, source
    and basis, the serving that is per the same unit, the OFF nutrient levels (the
    labels OFF puts on its own numbers), and, for a quick-logged food, the mark and
    ``grams_per_each`` its numbers are per. Which food that is, see
    ``numbers_come_from_drop``. When it is the dropped food's while the kept food has
    numbers of its own (custom numbers win), nothing of the kept food's numbers stays
    but a serving per the same unit, and the OFF quality (the product's grade,
    additives and tags, not its numbers) merges with the dropped food's first. The
    kept food keeps its ``off_source_id``, and its source now says it is no longer
    OFF's numbers, so the follow step leaves it alone."""
    from_drop = numbers_come_from_drop(keep, drop, picked=picked)
    own = from_drop and has_any_nutrient(keep)
    block_food = drop if from_drop else keep
    block = _nutrition_block(block_food)
    block_basis = block["nutrition_basis"] or "100g"
    saturated = keep.saturated_fat_g if basis_of(keep) == block_basis else None
    if saturated is None and basis_of(drop) == block_basis:
        saturated = drop.saturated_fat_g
    if own:
        saturated = drop.saturated_fat_g
    block_unit = "ml" if block_basis == "100ml" else "g"
    serving = next(
        (
            s
            for s in (block_food.serving, keep.serving, drop.serving)
            if s is not None and s.unit == block_unit
        ),
        None,
    )
    usual_amount = keep.usual_amount or drop.usual_amount
    # Every weight on a quick log is one somebody typed, and it changes nothing while the
    # mark stands, so it is never lost with the numbers. No other food takes a dropped
    # quick log's weight. A kept quick log that takes the other food's numbers takes its
    # weight too when it has one, and keeps its own otherwise. In any other merge the
    # kept food's weight stands and an empty one is filled from the other food, as in
    # the pair merge, where a weight picked from the other food is already on the kept
    # food.
    grams_per_each = (
        keep.grams_per_each if keep.grams_per_each is not None else drop.grams_per_each
    )
    if not picked and drop.quick_logged:
        grams_per_each = keep.grams_per_each
    elif (
        not picked
        and keep.quick_logged
        and from_drop
        and drop.grams_per_each is not None
    ):
        grams_per_each = drop.grams_per_each
    # The labels follow their numbers: custom numbers and a quick log's keep only
    # those of the food they are on, never the other food's OFF labels.
    off_nutrient_levels = keep.off_nutrient_levels or drop.off_nutrient_levels
    if block_food.quick_logged or has_custom_numbers(block_food):
        off_nutrient_levels = block_food.off_nutrient_levels
    off_quality = merge_off_quality(keep.off_quality, drop.off_quality)
    if own:
        off_quality = merge_off_quality(drop.off_quality, keep.off_quality)
    return {
        **block,
        "saturated_fat_g": saturated,
        "serving": serving,
        "grams_per_each": grams_per_each,
        "quick_logged": drop.quick_logged if from_drop else keep.quick_logged,
        "grams_per_ml": keep.grams_per_ml
        if keep.grams_per_ml is not None
        else drop.grams_per_ml,
        "default_unit": keep.default_unit
        if js_trim(keep.default_unit)
        else drop.default_unit,
        "allergens": merge_allergens(keep.allergens, drop.allergens),
        "usual_store_id": keep.usual_store_id or drop.usual_store_id,
        "usual_amount": None
        if usual_amount is None
        else UsualAmount(usual_amount.amount, usual_amount.unit),
        **_merged_schedule(keep, drop),
        "usual_added_at": keep.usual_added_at or drop.usual_added_at,
        "off_quality": off_quality,
        "off_nutrient_levels": off_nutrient_levels,
    }


def usual_low_level(food: Food) -> float | None:
    if food.restock_low_level is not None:
        return food.restock_low_level
    if food.usual_amount is not None:
        return food.usual_amount.amount / 4
    return None


def by_name_locale(items: Iterable[Food]) -> list[Food]:
    return sorted(items, key=lambda f: sort_key(f.name))


# ---------------------------------------------------------------------------
# Word matching and similar foods


def _token_set(food: Food, aliases: Sequence[str]) -> tuple[set[str], list[str]]:
    tokens: list[str] = []
    for part in (food.name, food.brand or "", *aliases):
        tokens.extend(food_name_tokens(part))
    return set(tokens), tokens


def _query_matches(query: Sequence[str], tokens: tuple[set[str], list[str]]) -> bool:
    if not query:
        return False
    found, listed = tokens
    if any(token not in found for token in query[:-1]):
        return False
    last = query[-1]
    return last in found or any(token.startswith(last) for token in listed)


def match_foods_by_words(
    query: str, foods: Sequence[Food], aliases: Mapping[str, Sequence[str]]
) -> list[Food]:
    """Live foods every query word names (the last may be a prefix), best first:
    an exact name, then no prefix needed, then fewer extra words, a shorter name,
    the name as ``localeCompare`` sorts it, the id."""
    query_tokens = food_name_tokens(query)
    if not query_tokens:
        return []
    query_norm = normalize_food_name(query)
    query_loose = loose_food_key(query)
    query_set = set(query_tokens)
    hits: list[Food] = []
    needs_prefix: dict[str, int] = {}
    for food in foods:
        if food.archived_at:
            continue
        tokens = _token_set(food, aliases.get(food.id, ()))
        if not _query_matches(query_tokens, tokens):
            continue
        hits.append(food)
        needs_prefix[food.id] = 0 if all(t in tokens[0] for t in query_tokens) else 1

    def rank(food: Food) -> tuple[Any, ...]:
        exact = (
            0
            if normalize_food_name(food.name) == query_norm
            or loose_food_key(food.name) == query_loose
            else 1
        )
        extra = sum(1 for t in food_name_tokens(food.name) if t not in query_set)
        return (
            exact,
            needs_prefix.get(food.id, 1),
            extra,
            js_length(food.name),
            sort_key(food.name),
            sort_key(food.id),
        )

    return sorted(hits, key=rank)


SIMILAR_FOODS_LIMIT = 3

type SimilarWhy = Literal["same_words", "contains_words", "word_match"]


@dataclass(slots=True)
class SimilarCandidate:
    food: Food
    why: SimilarWhy


@dataclass(slots=True)
class SimilarEntry:
    name: str
    candidates: list[SimilarCandidate]


class SimilarFoodsError(Exception):
    def __init__(self, entries: list[SimilarEntry]) -> None:
        parts = [
            f'"{e.name}" may be {e.candidates[0].food.name}'
            if e.candidates
            else f'"{e.name}"'
            for e in entries
        ]
        super().__init__(f"Similar foods: {'; '.join(parts)}.")
        self.entries = entries


def _resolves_to_name(name: str, food: Food, aliases: Sequence[str]) -> bool:
    norm = normalize_food_name(name)
    if normalize_food_name(food.name) == norm or loose_food_key(
        food.name
    ) == loose_food_key(name):
        return True
    return any(normalize_food_name(alias) == norm for alias in aliases)


def similar_foods(
    name: str,
    foods: Sequence[Food],
    aliases: Mapping[str, Sequence[str]],
    *,
    kind: FoodKind,
    branded: bool = False,
    keep_resolved: bool = False,
) -> list[SimilarCandidate]:
    """Up to three live plain foods a new name may mean: the same words, then a
    name the new one strictly contains (not for a branded name), then word
    matches."""

    def resolved(food: Food) -> bool:
        return not keep_resolved and _resolves_to_name(
            name, food, aliases.get(food.id, ())
        )

    query = food_name_tokens(name)
    if not query:
        return []
    eligible = [
        f
        for f in foods
        if f.archived_at is None and f.kind == kind and f.generic_food_id is None
    ]
    seen: set[str] = set()
    result: list[SimilarCandidate] = []

    def push(food: Food, why: SimilarWhy) -> bool:
        if food.id not in seen and not resolved(food):
            seen.add(food.id)
            result.append(SimilarCandidate(food, why))
        return len(result) >= SIMILAR_FOODS_LIMIT

    def by_name_id(food: Food) -> tuple[Any, ...]:
        return (sort_key(food.name), sort_key(food.id))

    query_set = set(query)
    same = [
        f
        for f in eligible
        if not resolved(f)
        and any(
            len(tokens) == len(query) and all(t in query_set for t in tokens)
            for tokens in (
                food_name_tokens(label) for label in (f.name, *aliases.get(f.id, ()))
            )
        )
    ]
    for food in sorted(same, key=by_name_id):
        if push(food, "same_words"):
            return result
    if not branded:
        contains = [
            f
            for f in eligible
            if not resolved(f)
            and any(
                0 < len(tokens) < len(query) and all(t in query_set for t in tokens)
                for tokens in (
                    food_name_tokens(label)
                    for label in (f.name, *aliases.get(f.id, ()))
                )
            )
        ]
        for food in sorted(contains, key=by_name_id):
            if push(food, "contains_words"):
                return result
    for food in match_foods_by_words(name, eligible, aliases):
        if push(food, "word_match"):
            return result
    return result


# ---------------------------------------------------------------------------
# Usuals


@dataclass(slots=True)
class UsualProductRow:
    food: Food
    products: list[Food]
    usual: Food | None


def usual_product_rows(
    foods: Sequence[Food], barcoded_food_ids: frozenset[str] | set[str] = frozenset()
) -> tuple[list[UsualProductRow], list[Food]]:
    """The one rule for what is a usual: a live plain food with a live product, or
    one added to Usuals by hand (``usual_added_at``). Rows and the addable rest,
    each sorted by name as ``localeCompare`` sorts it."""
    live = [f for f in foods if not f.archived_at]
    products_by_plain: dict[str, list[Food]] = {}
    for row in live:
        if row.generic_food_id:
            products_by_plain.setdefault(row.generic_food_id, []).append(row)
    rows: list[UsualProductRow] = []
    addable: list[Food] = []
    for food in (f for f in live if not f.generic_food_id):
        products = sorted(
            products_by_plain.get(food.id, []), key=lambda p: sort_key(p.name)
        )
        if not products:
            if food.usual_added_at is not None:
                rows.append(UsualProductRow(food, [], None))
            elif food.id not in barcoded_food_ids and not food.off_source_id:
                addable.append(food)
            continue
        usual = next((p for p in products if p.id == food.usual_product_id), None)
        rows.append(UsualProductRow(food, products, usual))
    rows.sort(key=lambda r: sort_key(r.food.name))
    addable.sort(key=lambda f: sort_key(f.name))
    return rows, addable


def is_usual_in(food: Food, listed: Sequence[Food]) -> bool:
    """Whether a plain food is on the Usuals list (``usual_product_rows``' rule)."""
    if food.archived_at or food.generic_food_id:
        return False
    if food.usual_added_at is not None:
        return True
    return any(row.generic_food_id == food.id and not row.archived_at for row in listed)


def effective_foods_from_listed(
    listed: Sequence[Food],
) -> Mapping[str, EffectiveFood]:
    """Each listed food's effective food, by id, in the listing's order. Each is
    resolved when first read, so a caller that looks a few up (the running-low
    usuals, a plan's ingredients) does not pay for the whole catalog."""
    memo = _listing.get()
    if memo is not None:
        for household_id, (foods, resolved) in memo.items():
            if len(listed) == len(foods) and all(
                a is b for a, b in zip(listed, foods, strict=True)
            ):
                if resolved is None:
                    resolved = EffectiveCatalog(listed)
                    memo[household_id] = (foods, resolved)
                return resolved
    return EffectiveCatalog(listed)


class EffectiveCatalog(Mapping[str, EffectiveFood]):
    """``{food.id: effective_food(food, catalog)}`` for a listing, read-only, each
    value resolved on first read and kept."""

    def __init__(self, listed: Sequence[Food]) -> None:
        self._catalog = {food.id: food for food in listed}
        self._resolved: dict[str, EffectiveFood] = {}

    def __getitem__(self, food_id: str) -> EffectiveFood:
        found = self._resolved.get(food_id)
        if found is None:
            found = effective_food(self._catalog[food_id], self._catalog)
            self._resolved[food_id] = found
        return found

    def __iter__(self) -> Iterator[str]:
        return iter(self._catalog)

    def __len__(self) -> int:
        return len(self._catalog)

    def __contains__(self, food_id: object) -> bool:
        return food_id in self._catalog


# A household's catalog, read and resolved once per read-only scope:
# household id -> (its foods, their effective foods once asked for).
type _Listing = dict[str, tuple[list[Food], EffectiveCatalog | None]]
_listing: ContextVar[_Listing | None] = ContextVar("foods_listing", default=None)
# household id -> its possible-duplicate pairs, dismissed ones included, once asked.
_duplicates: ContextVar[dict[str, list[PossibleDuplicate]] | None] = ContextVar(
    "foods_duplicates", default=None
)


@contextmanager
def read_only_listing() -> Generator[None]:
    """Inside, ``list_foods`` reads each household's catalog once and
    ``effective_foods_from_listed`` resolves it once: for a request that only
    reads the catalog, such as the shell view's notices. So are the catalog's
    possible duplicates (``open_possible_duplicates``). Each caller still gets
    its own list and dict; the foods in them are shared, so nothing inside may
    change one."""
    token = _listing.set({})
    pairs = _duplicates.set({})
    try:
        yield
    finally:
        _duplicates.reset(pairs)
        _listing.reset(token)


# ---------------------------------------------------------------------------
# Reading the catalog through a store


async def get_food(store: FoodsStore, household_id: str, food_id: str) -> Food | None:
    row = await store.get_food(household_id, food_id)
    return None if row is None else food_from_row(row)


async def list_foods(store: FoodsStore, household_id: str) -> list[Food]:
    memo = _listing.get()
    if memo is not None and household_id in memo:
        return list(memo[household_id][0])
    listed = [food_from_row(row) for row in await store.list_foods(household_id)]
    if memo is not None:
        memo[household_id] = (listed, None)
        return list(listed)
    return listed


async def find_food_by_id(store: FoodsStore, household_id: str, food_id: str) -> Food:
    """A live food of the household, or "Unknown food."."""
    food = await get_food(store, household_id, food_id)
    if food is None or food.archived_at:
        raise FoodsInputError("Unknown food.")
    return food


require_live_food = find_food_by_id


async def foods_by_ids(
    store: FoodsStore, household_id: str, ids: Iterable[str | None]
) -> dict[str, Food]:
    unique = [i for i in dict.fromkeys(ids) if i and js_trim(i)]
    if not unique:
        return {}
    rows = await store.get_foods_by_ids(household_id, unique)
    return {str(row["id"]): food_from_row(row) for row in rows}


async def quick_logged_among(
    tx: Tx, household_id: str, ids: Iterable[str | None]
) -> set[str]:
    """Which of these foods are live and still marked ``quick_logged``."""
    loaded = await foods_by_ids(FoodsStore(tx), household_id, ids)
    return {
        food_id
        for food_id, food in loaded.items()
        if food.quick_logged and not food.archived_at
    }


async def with_linked_products(
    store: FoodsStore, household_id: str, loaded: Mapping[str, Food]
) -> dict[str, Food]:
    """``loaded`` and the usual and fallback products they read, which is the catalog
    ``effective_food`` resolves them in."""
    linked = {f.usual_product_id for f in loaded.values()}
    linked |= {f.fallback_product_id for f in loaded.values()}
    extra = {fid for fid in linked if fid and fid not in loaded}
    return {**loaded, **(await foods_by_ids(store, household_id, extra))}


async def effective_foods_by_ids(
    store: FoodsStore, household_id: str, ids: Iterable[str | None]
) -> dict[str, EffectiveFood]:
    loaded = await foods_by_ids(store, household_id, ids)
    catalog = await with_linked_products(store, household_id, loaded)
    return {fid: effective_food(food, catalog) for fid, food in loaded.items()}


async def foods_by_ids_in_use(
    store: FoodsStore, household_id: str, ids: Iterable[str | None]
) -> dict[str, Food]:
    """``foods_by_ids`` with ``quick_logged`` only while the food's own numbers are in
    use (``numbers_are_per_serving``); its weights stay the row's own. Without a marked
    food it costs no more than ``foods_by_ids``."""
    loaded = await foods_by_ids(store, household_id, ids)
    marked = {fid: food for fid, food in loaded.items() if food.quick_logged}
    if not marked:
        return loaded
    catalog = await with_linked_products(store, household_id, marked)
    return loaded | {
        fid: replace(food, quick_logged=effective_food(food, catalog).food.quick_logged)
        for fid, food in marked.items()
    }


async def per_serving_in_use(store: FoodsStore, household_id: str, food: Food) -> bool:
    """Whether the numbers ``food`` is read by are one serving's
    (``numbers_are_per_serving``), for a writer that holds only its row. Only a marked
    food can be, so any other costs no read; a marked one reads its catalog once, to
    see whether a usual product's numbers are the ones in use."""
    if not food.quick_logged:
        return False
    found = (await effective_foods_by_ids(store, household_id, [food.id])).get(food.id)
    return found.food.quick_logged if found is not None else food.quick_logged


# ---------------------------------------------------------------------------
# A plain food's fallback: what it reads when it has no numbers of its own
#
# ``refresh_fallback`` stores the choice ``pick_fallback`` makes in the food's three
# fallback columns. Every write that changes what the choice is made from calls it in
# its own transaction (``refresh_for_event``), a merge and an undo once they have
# committed (``refresh_after_commit``), and the Open Food Facts sync after each file
# (``refresh_off_fallbacks``).

# What scores an Open Food Facts row: the household's default choice of weights.
ScoreSettings = ps.ScoreChoice


@dataclass(frozen=True, slots=True)
class Fallback:
    """What a plain food's three fallback columns hold: a product filed under it, or
    an Open Food Facts code with the document stored for it, never both. Nothing set
    means no fallback."""

    product_id: str | None = None
    off_code: str | None = None
    off: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        """Refuses a pair that is half there, or a product with an OFF code."""
        if (self.off_code is None) != (self.off is None) or (
            self.product_id is not None and self.off_code is not None
        ):
            raise ValueError(
                "a fallback is a product, or an OFF code with its document, never both"
            )


@dataclass(frozen=True, slots=True)
class OffRow:
    """A row of the Open Food Facts copy: its code (OFF's own form), the kept
    ``document`` as the copy holds it, that document read as a lookup reads it
    (``product``), the similarity of its name to the food's, the time it last changed,
    the concept it was matched to and, for a row the ingredient search found, the
    similarity of its name to the ingredient's own (0 for a row read by its code)."""

    code: str
    document: Mapping[str, Any]
    product: Mapping[str, Any]
    similarity: float
    last_modified_t: int
    concept: str | None = None
    ingredient_similarity: float = 0.0


def off_obsolete(document: Mapping[str, Any]) -> bool:
    """Whether OFF marks the product obsolete: ``true``, ``1``, ``"on"``, ``"1"`` or
    ``"true"`` (the search reads the same ones, in SQL)."""
    marker = document.get("obsolete")
    if isinstance(marker, bool):
        return marker
    if isinstance(marker, int):
        return marker == 1
    return isinstance(marker, str) and marker.lower() in ("true", "1", "on")


def off_row_qualifies(row: OffRow) -> bool:
    """Whether the row can be a fallback: all four macros per 100 as a lookup reads
    them (a per-serving figure is not), and not obsolete."""
    return off_fallback_numbers(row.product) is not None and not off_obsolete(
        row.document
    )


# ---------------------------------------------------------------------------
# Which row of an ingredient a plain food reads
#
# ``pick_from_ingredient`` is the whole rule over the rows ``load_off_rows`` finds for a
# food's ingredient (the 200 whose product name is closest to the food's). Each limit
# says why it is what it is. The figures are the four macros per 100 as
# ``off_fallback_numbers`` reads them, one decimal each, so every comparison is exact
# (101 g is not 101.00000000000001) and the answer never depends on the order of the
# rows. A food's own barcode row is not read through any of it.

# Protein, carbs and fat of 100 g cannot weigh more than 100 g; the extra gram is the
# rounding of three figures.
MAX_MACROS_G = Decimal(101)
# Fat, the densest food, gives 9 kcal a gram, 900 in 100 g; the rest is rounding.
MAX_KCAL = Decimal(910)
# Over this much of macros is at least 40 kcal: a label that says 0 beside it is a
# slip, not rounding.
ZERO_KCAL_MAX_MACROS_G = Decimal(10)
# Fewer rows than this say nothing about what the ingredient is.
MIN_INGREDIENT_ROWS = 3
# US labels round under 5 kcal a serving to 0, so a spice's zeros are rounding while
# water's are true. The zeros go only when the rows say so: at least this share of
# them is all zero ...
ZEROS_SHARE = Fraction(1, 2)
# ... and at least this share is named like the ingredient and has real energy.
NAMED_SHARE = Fraction(1, 10)
# The trigram similarity pg_trgm itself counts as similar.
NAMED_SIMILARITY = 0.3
# Below this a row is no real energy: it could be a rounded zero.
NAMED_MIN_KCAL = Decimal(20)
# The rows that stand for the ingredient are the ones within this many kcal of the
# median, or within this share of it, whichever is larger.
NEAR_KCAL = Decimal(25)
NEAR_SHARE = Decimal("0.3")

_Figures = tuple[Decimal, Decimal, Decimal, Decimal]


def _figures(row: OffRow) -> _Figures | None:
    """The row's calories, protein, carbs and fat per 100 as ``off_fallback_numbers``
    reads them, exact; ``None`` when it reads none (a figure that is missing, of the
    wrong type or negative has none: such a row goes with the ones short of a macro)."""
    numbers = off_fallback_numbers(row.product)
    if numbers is None:
        return None
    kcal, protein, carbs, fat = (Decimal(str(numbers[key])) for key in MACRO_KEYS)
    return kcal, protein, carbs, fat


def _possible(figures: _Figures) -> bool:
    kcal, protein, carbs, fat = figures
    macros = protein + carbs + fat
    if macros > MAX_MACROS_G:
        return False
    if kcal > MAX_KCAL:
        return False
    return not (kcal == 0 and macros > ZERO_KCAL_MAX_MACROS_G)


def off_row_is_possible(row: OffRow) -> bool:
    """Whether the row's figures can be a food's: no more than 101 g of protein, carbs
    and fat together, no more than 910 kcal, and not 0 kcal beside more than 10 g of
    the three. A row with no figures (``_figures``) is none either. A pick of an
    ingredient is let go when its row stops being possible; a food's own barcode row is
    never judged by it (``off_row_qualifies`` is all it asks)."""
    figures = _figures(row)
    return figures is not None and _possible(figures)


def _median(values: Sequence[Decimal]) -> Decimal:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def pick_from_ingredient(rows: Sequence[OffRow], score: ScoreSettings) -> OffRow | None:
    """The row of an ingredient a plain food reads, from the rows its search found
    (pure; the order of ``rows`` does not matter), or ``None``:

    1. the rows that cannot be a food's go (``off_row_is_possible``);
    2. the all-zero rows go, only when at least half of the rows left are all zero and
       at least 1 in 10 of them is named like the ingredient
       (``OffRow.ingredient_similarity`` of 0.3 or more) with 20 kcal or more;
    3. fewer than three rows left, after step 1 and again after step 2: none;
    4. the rows within 25 kcal or 30 % of the median energy of the rows left, whichever
       is larger, both ends included; none of them: none;
    5. of those the closest name to the food's, then the higher score under ``score``
       (a row with none last), then the newest change, then the lowest code."""
    left = [
        (row, figures)
        for row in rows
        if (figures := _figures(row)) is not None and _possible(figures)
    ]
    if len(left) < MIN_INGREDIENT_ROWS:
        return None
    zeros = sum(1 for _, figures in left if not any(figures))
    named = sum(
        1
        for row, figures in left
        if row.ingredient_similarity >= NAMED_SIMILARITY
        and figures[0] >= NAMED_MIN_KCAL
    )
    if zeros >= ZEROS_SHARE * len(left) and named >= NAMED_SHARE * len(left):
        left = [(row, figures) for row, figures in left if any(figures)]
        if len(left) < MIN_INGREDIENT_ROWS:
            return None
    median = _median([figures[0] for _, figures in left])
    reach = max(NEAR_KCAL, NEAR_SHARE * median)
    weights = ps.resolve_weights(None, score)

    def rank(row: OffRow) -> tuple[float, bool, float, int, str]:
        value, _ = hit_badge(row.product, weights)
        return (
            -row.similarity,
            value is None,
            -(value or 0),
            -row.last_modified_t,
            row.code,
        )

    near = [row for row, figures in left if abs(figures[0] - median) <= reach]
    return min(near, key=rank, default=None)


def _usable_products(food: Food, products: Sequence[Food]) -> list[Food]:
    return [
        p
        for p in products
        if p.generic_food_id == food.id and p.archived_at is None and has_all_macros(p)
    ]


def _bought_product(
    food: Food, products: Sequence[Food], purchases: Mapping[str, datetime] | None
) -> Food | None:
    """Step 1: the product filed under the food with all four macros that was bought
    last, else the newest made, else the lowest id. Never bought comes after bought."""
    ordered = _usable_products(food, products)
    ordered.sort(key=lambda p: p.id)
    ordered.sort(key=lambda p: p.created_at, reverse=True)
    bought = purchases or {}
    ordered.sort(
        key=lambda p: -bought[p.id].timestamp() if p.id in bought else float("inf")
    )
    return ordered[0] if ordered else None


def _own_off_code(food: Food) -> str | None:
    """The code of the row the food's own numbers came from, OFF's form of the
    barcode it was scanned with, while its source says they are still OFF's."""
    if food.nutrition_source != "openfoodfacts":
        return None
    digits = food_source.normalize_barcode(food.off_source_id)
    return None if digits is None else food_source.off_key(digits)


def holds_pick_over_borrowed_numbers(food: Food) -> bool:
    """Whether the food holds an Open Food Facts pick over four macros that are not its
    own: they are marked ``openfoodfacts`` and it has no code of its own to read them
    from, as a shared recipe's food arrives (``own_numbers: false``). That match is made
    once, when the food is made (``pick_for_new_foods``), and kept like any held pick;
    no refresh makes it for a food that holds none, and a write that gives a food these
    numbers lets the pick go (``let_go_of_a_pick_over_numbers``). Read from the columns
    alone: the food may be plain, filed under another food or archived when it is
    asked, and the answer is the same."""
    return (
        has_all_macros(food)
        and food.nutrition_source == "openfoodfacts"
        and _own_off_code(food) is None
        and food.fallback_off_code is not None
    )


# Every field a held pick sets on a food: the product, the Open Food Facts code, the
# row it was read as and the document it was read from. Found by name, so a field
# added to ``Food`` later is cleared with the rest.
_PICK_FIELDS = tuple(f.name for f in fields(Food) if f.name.startswith("fallback_"))


def without_fallback(food: Food) -> Food:
    """``food`` holding no pick: every ``fallback_`` field unset (pure)."""
    return replace(food, **dict.fromkeys(_PICK_FIELDS))


async def let_go_of_a_pick_over_numbers(
    store: FoodsStore, before: Food, after: Food
) -> Food:
    """``after``, the food as a write left it, without the pick it holds when the write
    gave it four numbers it has no code of its own for (``holds_pick_over_borrowed_numbers``)
    and ``before`` did not hold one over them: the numbers it was given are the ones it
    reads, as a refresh read them before such a pick could be held. Whatever the food is
    when the write gives it the numbers (plain, filed under another food or archived):
    taken out of that, or put back, it reads them still. For the writes that can give a
    food numbers marked ``openfoodfacts``: an edit, a merge, and a scan filling a food's
    last macro. The food it answers is the one stored: the pick is cleared from the row
    and from every field of the food that holds it. A food that held the pick before
    keeps it."""
    if holds_pick_over_borrowed_numbers(after) and not holds_pick_over_borrowed_numbers(
        before
    ):
        await store.write_fallbacks(after.household_id, [(after.id, None, None, None)])
        return without_fallback(after)
    return after


def _kept_off(food: Food) -> Fallback:
    """The Open Food Facts pick the food holds, as it holds it (none if it holds a
    product or nothing)."""
    if food.fallback_off_code is not None and food.fallback_document is not None:
        return Fallback(
            off_code=food.fallback_off_code, off=dict(food.fallback_document)
        )
    return Fallback()


def pair_that_goes_with_the_numbers(
    keep: Food, drop: Food, merged: Food
) -> Fallback | None:
    """The dropped food's stored Open Food Facts pair when it goes to the kept food
    with the numbers, as one unit; else ``None`` (pure). ``merged`` is the kept food
    as the merge writes it.

    The dropped food read that pair for the numbers it has none of its own (or only
    some of), so a kept food that takes its numbers, or meets a dropped food with
    none either, must take it too, or it reads less than the dropped one did. A kept
    food with no numbers of its own takes the dropped food's under
    ``numbers_come_from_drop``, or there are none to take, so that is the one test of
    whether the pair goes with them. It goes only to a kept food with no fallback of
    its own (a pair or a product pick), and only to one that stays a plain food that
    reads a fallback: not to a product (a kept food that is one, or becomes one by the
    merge, reads its own columns), nor to one that ends with all four macros, which
    covers custom numbers, and which a refresh clears a pair from. The exception is the
    dropped food that reads its pick over four borrowed numbers
    (``holds_pick_over_borrowed_numbers``): the pick goes with them to a kept food that
    holds it the same way, which one with a code of its own does not. A quick log gives
    none. The kept food never takes the dropped food's code (``off_source_id``): the
    pair is the whole of it, and the sync follows the pair by its code."""
    held = _kept_off(drop)
    if held.off_code is None:
        return None
    if drop.quick_logged:
        return None
    if keep.fallback_product_id is not None or keep.fallback_off_code is not None:
        return None
    if has_any_nutrient(keep):
        return None
    if merged.generic_food_id is not None:
        return None
    if has_all_macros(merged) and not (
        holds_pick_over_borrowed_numbers(drop)
        and holds_pick_over_borrowed_numbers(
            replace(merged, fallback_off_code=held.off_code)
        )
    ):
        return None
    return held


def _decided_without_a_search(
    food: Food, rows: Mapping[str, OffRow]
) -> Fallback | None:
    """Step 2 when the rows of its own and its stored code settle it, else ``None``:
    the concept is searched.

    A food whose source is still ``openfoodfacts`` and that has a code of its own reads
    its own row while it qualifies; else the document it already holds, only if that is
    from its own code. Then, with a code or without, nothing when its own columns have
    all four macros (a pick made from its concept never outranks them), unless it holds
    a pick over four numbers it has no code of its own for
    (``holds_pick_over_borrowed_numbers``), which are kept like any held pick; else the
    concept. There a pick it holds is kept when there is no concept to search by, or its
    row still qualifies in the same concept, with the row's document as it is now, and
    stays possible (``off_row_is_possible``): it is let go only when its row is gone,
    obsolete, short of a macro, of another ingredient or no longer possible, and never
    because the other rows of the ingredient moved."""
    own = _own_off_code(food)
    held = _kept_off(food)
    if own is not None:
        found = rows.get(own)
        if found is not None and off_row_qualifies(found):
            return Fallback(off_code=own, off=dict(found.document))
        if held.off_code == own:
            return held
    if holds_pick_over_borrowed_numbers(food):
        return _by_the_pick_it_holds(food, held, rows)
    if has_all_macros(food):
        return Fallback()
    return _by_the_pick_it_holds(food, held, rows)


def _by_the_pick_it_holds(
    food: Food, held: Fallback, rows: Mapping[str, OffRow]
) -> Fallback | None:
    """The part of step 2 the pick a food holds decides: that pick again when it is to
    be kept (see ``_decided_without_a_search``), else ``None`` and the concept is
    searched."""
    stored = None if held.off_code is None else rows.get(held.off_code)
    kept = (
        stored is not None and off_row_qualifies(stored) and off_row_is_possible(stored)
    )
    if food.concept is None:
        if stored is not None and kept:
            return Fallback(off_code=stored.code, off=dict(stored.document))
        return held
    if stored is not None and stored.concept == food.concept and kept:
        return Fallback(off_code=stored.code, off=dict(stored.document))
    return None


def pick_fallback(
    food: Food,
    products: Sequence[Food],
    off_rows: Sequence[OffRow],
    score: ScoreSettings,
    *,
    purchases: Mapping[str, datetime] | None = None,
) -> Fallback:
    """What a plain food's fallback should be, from what is known of it (pure).

    Custom numbers need none: all three columns clear. Step 1 is a product filed under
    the food with all four macros (``purchases``: when each was bought; see
    ``_bought_product``). Step 2 is an Open Food Facts row of ``off_rows``. For a food
    whose source is still ``openfoodfacts`` and that has a code of its own: its own
    row while it qualifies (``off_row_qualifies``); else the document it holds, only if
    that is from its own code. Then, for any food, none when its own columns have all
    four macros (but the pick of a food that holds one over numbers it has no code of
    its own for, ``holds_pick_over_borrowed_numbers``, is kept like any held pick); else
    the concept. A pick it holds from its concept is kept while its
    row still qualifies in the same concept and stays possible; else the row
    ``pick_from_ingredient`` reads from the rows of the food's concept: the ones that
    can be a food's, the ones near the middle of their energy, then the closest name,
    the higher score under ``score`` (a row with none last), the newest change, the lowest
    code, and none when too few rows are left to say. A held OFF pick is never swapped
    for nothing by the search: with no row to replace it, it stays. A product, a supply
    or an archived food has no fallback."""
    if food.kind != "food" or food.generic_food_id is not None:
        return Fallback()
    if food.archived_at is not None:
        return Fallback()
    if has_custom_numbers(food):
        return Fallback()
    product = _bought_product(food, products, purchases)
    if product is not None:
        return Fallback(product_id=product.id)
    # One row for a code: the row the search found (it carries the similarities) comes
    # after the same row read by its code, and wins. A row counted twice would move the
    # median of its ingredient.
    rows = {row.code: row for row in off_rows}
    decided = _decided_without_a_search(food, rows)
    if decided is not None:
        return decided
    candidates = [
        r for r in rows.values() if r.concept == food.concept and off_row_qualifies(r)
    ]
    chosen = pick_from_ingredient(candidates, score)
    if chosen is not None:
        return Fallback(off_code=chosen.code, off=dict(chosen.document))
    return _kept_off(food)


def _off_row(record: Mapping[str, Any]) -> OffRow | None:
    """A row the copy gave, read as a lookup reads it; ``None`` if it cannot be (its
    document, which comes as text, is no JSON object, holds a number Python cannot
    read, one of more than 4,300 digits, or cannot be written back as it was read:
    ``writable_document``)."""
    code, kept = record.get("code"), _stored_document(record.get("product"))
    if not isinstance(code, str) or kept is None:
        return None
    product = food_source.off_fallback_row(kept, code)
    if product is None:
        return None
    changed, concept = record.get("last_modified_t"), record.get("concept")
    similarity, named = record.get("similarity"), record.get("ingredient_similarity")
    return OffRow(
        code,
        kept,
        product,
        float(similarity) if isinstance(similarity, int | float) else 0.0,
        int(changed) if isinstance(changed, int) else 0,
        concept if isinstance(concept, str) else None,
        float(named) if isinstance(named, int | float) else 0.0,
    )


@dataclass(frozen=True, slots=True)
class OffRows:
    """What ``load_off_rows`` found: the rows by code, and for each searched food the
    rows of its concept with the closest names."""

    by_code: dict[str, OffRow]
    found: dict[str, list[OffRow]]


# The foods one search statement serves. A search reads the trigram similarity of every
# row of the concept (20,000 rows take about 55 ms a food here), so 50 foods keep a
# statement near 3 s, far inside the sync's 60 s statement limit on a host twice as slow.
OFF_SEARCH_BATCH = 50


async def load_off_rows(
    store: FoodsStore,
    codes: Sequence[str],
    searches: Sequence[tuple[str, str, str]],
) -> OffRows:
    """The one read of the Open Food Facts copy a fallback is chosen from: the rows
    with these codes (OFF's own form), and for each ``(food id, concept, name)`` the
    200 rows of that concept with all four macros and not obsolete whose product name
    is closest to the name. The codes are one statement and the searches one for each
    ``OFF_SEARCH_BATCH`` foods, so none runs long; a row that
    cannot be read as a lookup reads it is left out. It reads whatever state the copy
    is in: the role a person's request runs as cannot read the sync state, so a caller
    that must wait for a ready copy has to know it before it asks."""
    by_code: dict[str, OffRow] = {}
    for record in await store.off_rows_by_code(list(dict.fromkeys(codes))):
        loaded = _off_row(record)
        if loaded is not None:
            by_code[loaded.code] = loaded
    found: dict[str, list[OffRow]] = {}
    for record in await store.off_concept_rows(searches):
        loaded = _off_row(record)
        if loaded is not None:
            found.setdefault(str(record["food_id"]), []).append(loaded)
    return OffRows(by_code, found)


async def household_score(store: FoodsStore, household_id: str) -> ScoreSettings:
    """The weights a pick from the copy is scored by: the household's default choice,
    else Balanced (a person's own settings never decide which row a food reads)."""
    return ps.parse_score_choice(
        await repo.household_score_default(store.tx, household_id)
    ) or ScoreSettings(ps.DEFAULT_SCORE_PRESET, None)


@dataclass(slots=True)
class SearchRoom:
    """How many more foods a transaction may search the copy for (``left``), and the
    foods it had no room for (``later``): the sync searches those once it has
    committed."""

    left: int
    later: list[str] = field(default_factory=lambda: [])


async def decide_fallbacks(
    store: FoodsStore,
    household_id: str,
    foods: Sequence[Food],
    *,
    search_off: bool | None,
    room: SearchRoom | None = None,
) -> list[tuple[Food, Fallback]]:
    """What ``refresh_fallback`` would store for each plain food among ``foods`` (the
    plain foods and the live products filed under them): the food and its pick
    (``pick_fallback``), in id order, whether or not it differs from the stored one.
    Reads only, and takes no lock: ``refresh_fallback`` calls it under its locks, and
    the operator report (``cli/concepts_report``) calls it in a read-only transaction.
    ``search_off`` and ``room`` are as ``refresh_fallback`` takes them."""
    from foodable_api.domains.kitchen import service as kitchen

    plains = sorted(
        (f for f in foods if f.generic_food_id is None and f.kind == "food"),
        key=lambda f: f.id,
    )
    if not plains:
        return []
    products: dict[str, list[Food]] = {}
    for food in foods:
        if food.generic_food_id is not None:
            products.setdefault(food.generic_food_id, []).append(food)
    bought = await kitchen.newest_purchases(
        store.tx,
        household_id,
        [p.id for f in plains for p in _usable_products(f, products.get(f.id, ()))],
    )
    wanting = [
        f
        for f in plains
        if not has_custom_numbers(f)
        and _bought_product(f, products.get(f.id, ()), bought) is None
    ]
    codes = [
        c
        for f in wanting
        for c in (_own_off_code(f), f.fallback_off_code)
        if c is not None
    ]
    loaded = await load_off_rows(store, codes, [])
    unsettled = [
        f
        for f in wanting
        if f.concept is not None
        and _decided_without_a_search(f, loaded.by_code) is None
    ]
    searching = (
        unsettled
        if search_off
        or (search_off is None and unsettled and await off_concepts_assigned())
        else []
    )
    if room is not None:
        room.later.extend(f.id for f in searching[room.left :])
        searching = searching[: room.left]
        room.left -= len(searching)
    score = (
        await household_score(store, household_id)
        if searching
        else ScoreSettings(ps.DEFAULT_SCORE_PRESET, None)
    )
    searched = OffRows({}, {})
    # One statement searches at most ``OFF_SEARCH_BATCH`` foods: a food takes 55 to 65
    # ms of it (an ingredient of 20,000 rows, 1 KB documents, the second similarity
    # included), so fifty are about 3 s, far inside the sync's 60 s statement limit,
    # however many foods wait.
    batches = [searching] if searching else []
    if len(searching) > OFF_SEARCH_BATCH:
        batches = [
            searching[start : start + OFF_SEARCH_BATCH]
            for start in range(0, len(searching), OFF_SEARCH_BATCH)
        ]
    for batch in batches:
        found = await load_off_rows(
            store,
            [],
            [(f.id, cast("str", f.concept), f.name) for f in batch],
        )
        searched.found.update(found.found)
    picked: list[tuple[Food, Fallback]] = []
    for food in plains:
        its_own = [
            loaded.by_code[c]
            for c in (_own_off_code(food), food.fallback_off_code)
            if c is not None and c in loaded.by_code
        ]
        pick = pick_fallback(
            food,
            products.get(food.id, ()),
            [*its_own, *searched.found.get(food.id, ())],
            score,
            purchases=bought,
        )
        picked.append((food, pick))
    return picked


async def refresh_fallback(
    store: FoodsStore,
    household_id: str,
    food_ids: Iterable[str],
    *,
    search_off: bool | None = True,
    wait: bool = True,
    left: list[str] | None = None,
    room: SearchRoom | None = None,
) -> list[str]:
    """Sets the fallback of each plain food the ids stand for (a product stands for
    the plain food it is filed under; supplies and archived foods are skipped), in
    the caller's transaction, so it commits or rolls back with the write that
    caused it. Returns the ids of the foods whose stored pick changed, in id order.

    ``search_off`` is whether a food's ingredient is searched in the Open Food Facts
    copy, the one step that cannot be trusted while the copy is half filled (a first
    import, a rewrite or a change of region is running, or one failed half way and
    waits for its retry): a search there could store a
    worse row than the whole copy holds, and a pick stored is kept, never swapped for a
    better one.
    Without a search a food reads the products filed under it, the row of its own code
    (the one row that is its own, whatever else the copy holds) and the document it
    already holds; a pick it holds is kept, never dropped or swapped.

    ``None``, what every write and every follow-up after a commit passes
    (``refresh_for_event``, ``refresh_after_commit``), decides here and in one place: a
    food with an ingredient and no pick its own rows settle (it would otherwise read no
    four numbers, whatever took them away: its typed numbers, its usual, a product
    archived or unfiled) searches the ingredient, and only while the copy is whole now
    (``off_concepts_assigned``: the sync's first match of it to the ingredients has
    finished, it is ready, of the version the code keeps and of the region the sync is
    set to; asked only when such a food is there). While it is not, no event searches:
    the food keeps the pick it holds, or none, and the sync chooses it when the import
    ends (the file's own refresh, then the first match). A weekly import of the same
    version and region updates rows in place and leaves the copy whole, so events keep
    searching through it. A food that holds a row still of its ingredient is never
    searched, so a better row never swaps it. ``True``, the default, is for a caller
    that knows the copy is whole (the sync, which has just filled it, and the tests);
    ``False`` searches never. ``refresh_off_fallbacks`` also searches after every file,
    whoever missed.

    ``wait=False`` is for the one caller that holds food locks before it comes here
    and cannot wait for another (the sync, after its follow step): it takes the plain
    foods and their products nobody else holds, never waits for one, and leaves a
    plain food out when it or any of its products is held. The ids of the plain foods
    it left out are added to ``left``: that caller chooses them again once it has
    committed (``refresh_after_commit``), so a change it made to one of their products
    is not lost. ``room`` is that caller's too: the most foods it searches for while it
    holds every food of its step, whatever made each of them want a search (no pick, or
    a pick whose row went bad); a food past it keeps the pick it holds, or none, and is
    added to ``room.later``.

    The plain foods are locked ``no key update`` and each of their live products
    ``key share`` (storing a pick takes that lock on the product it names, and any
    product can be the pick), by id and in one run, as step 0 of the lock order, and
    never raised later. That is step 0 only for a caller that has locked nothing yet:
    a caller that locks any food first (a product it archives or files, a usual it
    sets) must put ``refresh_locks`` of the foods it writes into its own step 0
    (``with_plain_foods``), in id order with its other food locks, before it calls
    this, which then finds them held. Taking a plain food or a product after a food
    with a higher id deadlocks with any write that takes them in order. Then it reads,
    once whatever the number of foods: the foods and their products, when each was
    bought (``kitchen.newest_purchases``), the Open Food Facts rows (``load_off_rows``,
    a search for at most ``OFF_SEARCH_BATCH`` foods in each statement) and the
    household's score default; and writes the three fallback columns of the foods
    whose choice differs (``pick_fallback``), and nothing else, not ``updated_at``. A
    failure here fails the caller's transaction."""
    ids = [i for i in dict.fromkeys(food_ids) if is_pg_uuid(i)]
    if not ids:
        return []

    async def plan() -> dict[str, FoodLock]:
        return await refresh_locks(store, household_id, ids)

    if wait:
        held = list(await lock_foods_until_stable(store, household_id, plan))
        foods = [
            food_from_row(r)
            for r in await store.plain_foods_with_products(household_id, sorted(held))
        ]
    else:
        foods = await _free_plain_foods(store, household_id, await plan(), left)
    picks = await decide_fallbacks(
        store, household_id, foods, search_off=search_off, room=room
    )
    writes: list[tuple[str, str | None, str | None, dict[str, Any] | None]] = [
        (food.id, pick.product_id, pick.off_code, pick.off)
        for food, pick in picks
        if (pick.product_id, pick.off_code, pick.off)
        != (food.fallback_product_id, food.fallback_off_code, food.fallback_document)
    ]
    if picks:
        await store.write_fallbacks(household_id, writes)
    return [w[0] for w in writes]


async def refresh_for_event(
    store: FoodsStore,
    household_id: str,
    food_ids: Iterable[str | None],
) -> list[str]:
    """The refresh every write that can change a plain food's fallback makes, in its
    own transaction (a put-away, a usual set or cleared, a product made, filed,
    unfiled or archived, a nutrient edit, an ingredient set): ``refresh_fallback``
    with its own decision whether to search an ingredient (see there), and the plain
    foods it changed are noted for the recipes to follow once the write commits
    (``recipe_follow.note_fallbacks_changed``).

    The caller has put ``refresh_locks`` of the foods it names (the plain foods, and
    each live product of them) in its own first lock step (``with_plain_foods``), with
    its other food locks, by id; this only finds them held and asks for them again.

    Returns the ids of the plain foods whose stored pick changed: a write that answers
    with one of them reads it again (``fresh``), so its answer shows the numbers its
    own refresh gave."""
    changed = await refresh_fallback(
        store, household_id, [f for f in food_ids if f], search_off=None
    )
    recipe_follow.note_fallbacks_changed(household_id, changed)
    return changed


async def fresh(
    store: FoodsStore, household_id: str, food: Food, changed: Collection[str]
) -> Food:
    """``food`` as it stands now when a refresh changed it (``changed``, the ids
    ``refresh_for_event`` answered), else ``food``: the row a write saved was read
    before the refresh that followed it, so its fallback columns are the old pick's."""
    if food.id not in changed:
        return food
    return await get_food(store, household_id, food.id) or food


async def refresh_after_commit(
    actor: Actor,
    household_id: str,
    food_ids: Sequence[str],
    *,
    search_off: bool | None = None,
    wait: bool = True,
    left: list[str] | None = None,
) -> list[str]:
    """The follow-up of a write that can leave a stored fallback stale on a plain food
    it did not lock: a merge (the plain food a merged-away product was filed under
    keeps it as its fallback; the survivor holds new products and numbers) and an undo
    that brings foods back. Once the write has committed, in a transaction of its own
    where the plain foods are the first locks taken, it chooses again the fallback of
    each plain food the ids stand for and of every food that names one of them as its
    fallback product. Returns the plain foods it changed.

    ``resolve_product`` reads no fallback whose product is archived or no longer
    filed under the food, so between the commit and this call a food reads its own
    columns, never a merged-away product's numbers.

    ``search_off`` is the sync's to set (see ``refresh_fallback``): once its file has
    committed the copy is whole, so the foods it left out search their ingredient;
    every other caller leaves it to decide. ``wait=False`` and ``left`` are its too: the foods it left out go in batches that
    never wait, a food held by another transaction is added to ``left``, and the sync
    chooses each of those again alone, waiting for its holder."""
    async with run(actor) as tx:
        store = FoodsStore(tx)
        naming = await store.foods_with_fallback_product(household_id, food_ids)
        return await refresh_fallback(
            store,
            household_id,
            [*food_ids, *naming],
            search_off=search_off,
            wait=wait,
            left=left,
        )


async def refresh_locks(
    store: FoodsStore, household_id: str, food_ids: Iterable[str | None]
) -> dict[str, FoodLock]:
    """The locks a refresh of the plain foods these ids stand for takes: the plain foods
    ``no key update`` and each live product filed under them ``key share``, the lock
    the foreign key takes on the product a pick names, whichever of them it names. A
    write puts these in its first lock step. Read without a lock, as every plan is
    (``lock_foods_until_stable`` reads it again under the locks)."""
    plain = await store.plain_food_ids(
        household_id, list(dict.fromkeys(f for f in food_ids if f))
    )
    locks: dict[str, FoodLock] = dict.fromkeys(plain, "no key update")
    products = await store.live_products_of(household_id, plain)
    locks.update(dict.fromkeys(products, "key share"))
    return locks


def merged_locks(*parts: Iterable[tuple[str, FoodLock]]) -> dict[str, FoodLock]:
    """The lock of each food in these ``(food id, mode)`` lists, the strongest of the
    modes it is named with."""
    out: dict[str, FoodLock] = {}
    for part in parts:
        for food_id, mode in part:
            out[food_id] = repo.stronger_lock(out.get(food_id), mode)
    return out


async def with_plain_foods(
    store: FoodsStore,
    household_id: str,
    locks: Mapping[str, FoodLock],
    touching: Iterable[str | None] = (),
) -> dict[str, FoodLock]:
    """``locks`` plus ``refresh_locks`` of the foods it names, and of ``touching``:
    the plain foods a refresh will write, ``no key update``, and their products,
    ``key share``, each covered by any stronger lock the caller takes already. A write
    puts the result in its first lock step, so they are taken by id together with its
    products and never after one: taking a plain food or a product after a food that
    sorts above it deadlocks with any write that takes them in order."""
    named = [*locks, *(t for t in touching if t)]
    return repo.widen_locks(locks, await refresh_locks(store, household_id, named))


async def _free_plain_foods(
    store: FoodsStore,
    household_id: str,
    wanted: Mapping[str, FoodLock],
    left: list[str] | None = None,
) -> list[Food]:
    """The plain foods of ``wanted`` that this transaction now holds, with their live
    products, never waiting: a plain food that is held by another transaction, or has
    a product that is held or that nobody locked (filed since the plan was read), is
    left out, and its id added to ``left``."""
    held = await store.lock_foods_free(household_id, wanted)
    plain = [i for i in held if wanted.get(i) == "no key update"]
    foods = [
        food_from_row(r)
        for r in await store.plain_foods_with_products(household_id, plain)
    ]
    short = {
        f.generic_food_id
        for f in foods
        if f.generic_food_id is not None and f.id not in held
    }
    if left is not None:
        left.extend(
            i
            for i, mode in wanted.items()
            if mode == "no key update" and (i not in held or i in short)
        )
    return [f for f in foods if f.id not in short and f.generic_food_id not in short]


async def save_food(store: FoodsStore, food: Food) -> Food:
    """Writes the whole row with a fresh ``updated_at``."""
    row = await store.update_food_row(food_to_row(replace(food, updated_at=iso_now())))
    if row is None:
        raise FoodsInputError("Unknown food.")
    return food_from_row(row)


async def write_food(store: FoodsStore, food: Food) -> Food | None:
    row = await store.update_food_row(food_to_row(food))
    return None if row is None else food_from_row(row)


# The foods each open transaction has made, by id: a refusal rolls the transaction back,
# so the id of a food it made names nothing (``needs_macros_error``). Every food row
# is made through ``insert_food``.
_MADE: WeakKeyDictionary[Tx, set[str]] = WeakKeyDictionary()


def made_in(tx: Tx) -> frozenset[str]:
    """The ids of the foods this transaction has made."""
    return frozenset(_MADE.get(tx, ()))


def concept_eligible(food: Food) -> bool:
    """Whether the food's name is matched to an ingredient: a plain food, not a supply,
    a product (filed under another food, branded or scanned from Open Food Facts) or a
    quick log's food. A branded or scanned food is one particular product, even when
    its name is only "Eggs"; a person can still set an ingredient on one
    (``set_concept``)."""
    if food.kind != "food" or food.quick_logged:
        return False
    return is_plain_food_row(food)


async def insert_food(
    store: FoodsStore, food: Food, *, pick: Fallback | None = None
) -> Food:
    """Makes the food row. Every food is made here, so a plain food whose name folds to
    one ingredient (``assign_concept``) is made with it, and reads the numbers of that
    ingredient in the same transaction (``read_ingredient_numbers``).

    ``pick`` is for a caller that chose before it wrote (``pick_for_new_foods``): the
    product it found, or ``Fallback()`` for none. The food is then made holding it and
    the ingredient is not searched again."""
    row = food_to_row(food)
    matched = await assign_concept(store, food.name) if concept_eligible(food) else None
    if matched is not None:
        row = {**row, "concept": matched, "concept_source": "name"}
    made = food_from_row(await store.insert_food(row))
    _MADE.setdefault(store.tx, set()).add(made.id)
    if matched is None:
        return made
    if pick is None:
        return await read_ingredient_numbers(store, made)
    if pick.off_code is None:
        return made
    await store.write_fallbacks(
        made.household_id, [(made.id, None, pick.off_code, pick.off)]
    )
    return await get_food(store, made.household_id, made.id) or made


@dataclass(frozen=True, slots=True)
class OffCopyState:
    """What the sync's state row says of the copy: its first match to ingredients has
    finished (``matched``), it is ``ready``, the ``kept_version`` it was written in and
    the ``region`` it holds."""

    matched: bool
    ready: bool
    kept_version: int
    region: str | None


def off_copy_is_filled(
    *,
    ready: bool,
    kept_version: int,
    region: str | None,
    expected_version: int,
    expected_region: str,
) -> bool:
    """Whether the copy holds every row it will hold, so that a search of one
    ingredient reads all of that ingredient's rows. ``expected_version`` and
    ``expected_region`` are the ones the sync is set to. It does not while it is not
    ready (an import that failed half way, or a copy reset), while a rewrite is owed or
    running (the copy is of an older ``kept_version`` until the import that rewrites it
    ends: rows already written have their ingredient, the others do not yet) and while
    it holds another region than the sync is set to (an import for the new region
    brings its rows in and drops the old ones, then names the region). A weekly import
    of the same version and region is none of these: it updates rows in place, each
    with its ingredient in the same statement, so the copy stays filled through it. The
    one rule of every search of the copy that waits for it: a person's write, the sync's
    delta files and the sync's first match (``off_copy_is_whole`` adds that the first
    match has finished, which that match itself cannot ask)."""
    if not ready:
        return False
    if kept_version != expected_version:
        return False
    return region == expected_region


def off_copy_is_whole(
    state: OffCopyState | None, *, kept_version: int, region: str
) -> bool:
    """Whether a person's write may search the copy now: it is filled
    (``off_copy_is_filled``, judged against the ``kept_version`` and ``region`` the sync
    is set to) and the sync's first match to ingredients has finished, which the first
    import's own pass has not before it does."""
    if state is None:
        return False
    if not state.matched:
        return False
    return off_copy_is_filled(
        ready=state.ready,
        kept_version=state.kept_version,
        region=state.region,
        expected_version=kept_version,
        expected_region=region,
    )


async def off_copy_state(tx: Tx) -> OffCopyState | None:
    """The sync's state row as ``OffCopyState`` reads it: ``None`` before the first sync.
    The row is the sync's own table, which the people's role cannot read: a caller runs
    this as the system, in a run of its own."""
    found = await repo.off_copy_state(tx)
    if found is None:
        return None
    return OffCopyState(
        matched=bool(found["matched"]),
        ready=bool(found["ready"]),
        kept_version=int(found["kept_version"]),
        region=None if found["region"] is None else str(found["region"]),
    )


async def off_concepts_assigned() -> bool:
    """Whether the copy of Open Food Facts is whole now (``off_copy_is_whole``), judged
    against the version and the region the sync is set to in this process (``configure``
    sets the region at boot, whether or not this process runs the jobs; a process that
    never configures it holds the default). The sync's state is the sync's own table,
    which the people's role cannot read: this runs as the system, in a run of its own.
    The lazy import is the one way round the cycle with the sync, which imports this
    module."""
    from foodable_api.core import off_sync

    async with run(SystemActor()) as tx:
        state = await off_copy_state(tx)
    return off_copy_is_whole(
        state, kept_version=off_sync.KEPT_VERSION, region=off_sync.current_region()
    )


async def read_ingredient_numbers(store: FoodsStore, food: Food) -> Food:
    """Chooses the fallback of a plain food that has just been given an ingredient, in
    the caller's transaction, and returns the food as it reads now. While the copy is
    whole (``refresh_fallback`` asks ``off_concepts_assigned``: the first match has
    finished and the copy is ready, of the current version and of the sync's region)
    that searches the ingredient's rows, so the answer of the write that gave it shows
    the numbers it reads; while it is not, the food keeps the pick it holds, or none,
    and the sync chooses it when the import ends (a search of a half-filled copy could
    keep a worse row for good)."""
    changed = await refresh_for_event(store, food.household_id, [food.id])
    return await fresh(store, food.household_id, food, changed)


async def pick_for_new_foods(
    store: FoodsStore, household_id: str, candidates: Sequence[Food]
) -> dict[str, Fallback]:
    """The Open Food Facts product each of these foods would read once made, chosen
    before any of them is written (reads only), from the rows of its ingredient as a
    food already made chooses (``pick_from_ingredient``): the ones that have an
    ingredient by their name (``assign_concept``) and no numbers typed on them,
    searched one concept at a time (``load_off_rows``, ``OFF_SEARCH_BATCH`` foods to a
    statement), and only while the copy is whole (``off_concepts_assigned``: a search
    of a half-filled copy could settle on a worse row for good). A new food holds no
    product and no pick, so the numbers it carries do not decide it: a shared recipe's
    food that arrives with numbers it borrowed (``own_numbers: false``) is matched
    here, once, and no refresh gives such a food a pick later. A food in no answer has
    no pick: no ingredient, no row to choose, or a copy not whole. The answer is by
    food id; the foods are not changed."""
    wanting: list[Food] = []
    for food in candidates:
        if not concept_eligible(food) or has_custom_numbers(food):
            continue
        concept = await assign_concept(store, food.name)
        if concept is not None:
            wanting.append(replace(food, concept=concept, concept_source="name"))
    if not wanting or not await off_concepts_assigned():
        return {}
    score = await household_score(store, household_id)
    found: dict[str, list[OffRow]] = {}
    for start in range(0, len(wanting), OFF_SEARCH_BATCH):
        batch = wanting[start : start + OFF_SEARCH_BATCH]
        rows = await load_off_rows(
            store, [], [(f.id, cast("str", f.concept), f.name) for f in batch]
        )
        found.update(rows.found)
    picks: dict[str, Fallback] = {}
    for food in wanting:
        rows = [
            r
            for r in found.get(food.id, ())
            if r.concept == food.concept and off_row_qualifies(r)
        ]
        chosen = pick_from_ingredient(rows, score)
        if chosen is not None:
            picks[food.id] = Fallback(off_code=chosen.code, off=dict(chosen.document))
    return picks


@dataclass(frozen=True, slots=True)
class ImportWant:
    """A recipe line's food as the line names it, and whether the line needs numbers: it
    has an amount and ``strict-macros`` is on, so no plain food without numbers is made
    for it. A line without an amount ("to taste"), or any line while the flag is off,
    does not."""

    name: str
    needs_numbers: bool


@dataclass(slots=True)
class ImportMade:
    """What one import has decided for the names no household food answers (by
    ``normalize_food_name``): the food it would make and the product that food would
    read. Kept for the import's second look at the same lines (``hold_resolved_foods``
    resolves them again once the foods are held), so no ingredient is searched twice.
    ``bare`` is the foods the import made for lines that need no numbers and have no
    product to read: a line that needs numbers never stands on one of those, and goes
    on to the next narrower name's food (``household_food_for_import``'s ``skip``)."""

    decided: dict[str, tuple[Food, Fallback]] = field(default_factory=lambda: {})
    bare: set[str] = field(default_factory=lambda: set())


async def resolve_import_foods(
    store: FoodsStore,
    household_id: str,
    wanted: Sequence[ImportWant],
    made: ImportMade,
    *,
    strict: bool = True,
) -> list[Food | None]:
    """The food each recipe line stands on, one answer per line in order:

    1. a food of the household that the line's name stands for (``household_food_for_import``:
       its narrowed names, aliases and the plurals setting), whatever numbers it has;
    2. else, when the name has an ingredient and the copy gives a product for it
       (``pick_for_new_foods``), a new plain food made with that product as its
       fallback, whether the line needs numbers or not;
    3. else, for a line that needs none, a new plain food as it always was;
    4. else ``None``: nothing is made for a line that needs numbers, and the caller
       leaves the line in the draft's unresolved lines. A food this import made for a
       line that needs none and has no product to read is not one a line that needs
       numbers stands on (``ImportMade.bare``), and it does not hide the food of a
       wider or narrower name that would be.

    Whether a line is not found is decided by the set of lines and never by their
    order, and every choice is made before the first food is written, so a food is never
    made and left with no use. The foods are made in three steps: first those that hold
    a product (one per name, the narrowest name first), then every line that has no food
    yet looks in the household again, so a prepared form ("chopped basil") finds the
    food of its narrower name ("basil") whichever line came first, and only then the
    plain foods without a product. With ``strict`` (``strict-macros`` on) these are made
    the narrowest name first too: of two such names where one narrows to the other
    ("chopped zzyzx", "zzyzx") that makes one food, the narrower name's, and the other
    line stands on it. Without it they are made in the order of the lines, the foods an
    import has always made. Of names that stand for one food the first line's spelling
    names it. ``made`` remembers the choices of a first pass, so a second look at the
    same lines answers what the first did."""
    answers = [await _line_food(store, household_id, want, made) for want in wanted]
    open_lines = [index for index, food in enumerate(answers) if food is None]
    keys = {
        index: normalize_food_name(js_trim(wanted[index].name)) for index in open_lines
    }
    fresh_names: dict[str, Food] = {}
    for index in open_lines:
        key = keys[index]
        if key not in made.decided and key not in fresh_names:
            fresh_names[key] = new_food(
                household_id, "food", js_trim(wanted[index].name)
            )
    picks = await pick_for_new_foods(store, household_id, list(fresh_names.values()))
    for key, candidate in fresh_names.items():
        made.decided[key] = (candidate, picks.get(candidate.id, Fallback()))
    wrote = False
    lost = False
    names = list(dict.fromkeys(keys.values()))
    for key in await _narrowest_first(store, household_id, made, names):
        candidate, pick = made.decided[key]
        if pick.off_code is None:
            continue
        # The food of an earlier name in this step may already stand for this one.
        stands = await household_food_for_import(
            store, household_id, "food", candidate.name, skip=made.bare
        )
        if stands is not None:
            continue
        _, ours = await _make_import_food(store, household_id, candidate, pick)
        wrote = True
        lost = lost or not ours
    if wrote:
        for index in open_lines:
            answers[index] = await _line_food(store, household_id, wanted[index], made)
        open_lines = [index for index in open_lines if answers[index] is None]
    to_taste: dict[str, list[int]] = {}
    for index in open_lines:
        if wanted[index].needs_numbers:
            continue
        to_taste.setdefault(keys[index], []).append(index)
    plain = list(to_taste)
    if strict:
        plain = await _narrowest_first(store, household_id, made, plain)
    for key in plain:
        candidate, pick = made.decided[key]
        food = await household_food_for_import(
            store, household_id, "food", candidate.name
        )
        if food is None:
            food, ours = await _make_import_food(store, household_id, candidate, pick)
            lost = lost or not ours
            if ours and pick.off_code is None:
                made.bare.add(food.id)
        for index in to_taste[key]:
            answers[index] = food
    open_lines = [index for index in open_lines if answers[index] is None]
    if lost:
        # Another write made a food while this one waited: it is the household's
        # food now, whatever numbers it has, and a line that needs numbers may stand
        # on it.
        for index in open_lines:
            answers[index] = await _line_food(store, household_id, wanted[index], made)
    return answers


async def _line_food(
    store: FoodsStore, household_id: str, want: ImportWant, made: ImportMade
) -> Food | None:
    """The household's food a recipe line stands on now (``household_food_for_import``);
    a line that needs numbers passes over the foods this import made with no product to
    read (``ImportMade.bare``) and goes on to the next narrower name."""
    return await household_food_for_import(
        store,
        household_id,
        "food",
        want.name,
        skip=made.bare if want.needs_numbers else (),
    )


async def _narrowest_first(
    store: FoodsStore, household_id: str, made: ImportMade, names: list[str]
) -> list[str]:
    """The names an import decided on, the narrowest first (a name that has fewer
    narrowed names to try before it runs out, so "zzyzx" before "chopped zzyzx"), so
    the food a line stands on does not depend on the order the lines came in. Names
    with as many stay in the order given: neither narrows to the other, or they are two
    spellings of one food ("Eggs", "egg"), which the first line names."""
    if len(names) < 2:
        return names
    plurals = await store.plurals_same_food(household_id)
    return sorted(
        names,
        key=lambda key: len(
            ingredient_lookup_variants(made.decided[key][0].name, plurals=plurals)
        ),
    )


async def _make_import_food(
    store: FoodsStore, household_id: str, candidate: Food, pick: Fallback
) -> tuple[Food, bool]:
    """``find_or_create_manual_food``'s making of a food, with the product chosen for
    it, and whether this write made it: a savepoint, so losing the name to another
    write made at once leaves the transaction usable and the food that write made is
    the answer (not this import's: it is a food of the household, whatever numbers it
    has)."""
    try:
        async with store.tx.connection.transaction():
            return await insert_food(store, candidate, pick=pick), True
    except DatabaseError as err:
        if not is_name_taken(err):
            raise
        raced = await find_manual_food(store, household_id, "food", candidate.name)
        if raced is None:
            raise
        return raced, False


def is_name_taken(err: BaseException) -> bool:
    """Whether a failed write lost ``foods_household_name_uniq`` (one live food per
    kind, name and brand) to another write made at once, which has committed (or
    this write would still be waiting on it)."""
    cause = err.__cause__
    return (
        isinstance(err, DatabaseError)
        and isinstance(cause, pg_errors.UniqueViolation)
        and cause.diag.constraint_name == "foods_household_name_uniq"
    )


@contextmanager
def name_race_refused(text: str | None = None) -> Generator[None]:
    """A write that lost the name key to another one made at once is refused in
    place: in ``text``, else in the words TS gave that failure (``pgError``'s
    "Failed to add food: duplicate key …"), never as a server fault."""
    try:
        yield
    except DatabaseError as err:
        if is_name_taken(err):
            raise FoodsInputError(text or str(err)) from err
        raise


async def file_barcode(
    store: FoodsStore, household_id: str, barcode: str, food_id: str
) -> None:
    """Files a barcode under a food, holding the food (key share, step 0 of the
    lock order) so a merge of it waits or is waited for; a food merged away
    meanwhile is refused as unknown, as filing it afterwards is."""
    if not (await store.lock_foods(household_id, {food_id: "key share"})).get(food_id):
        raise FoodsInputError("Unknown food.")
    await store.set_barcode(household_id, barcode, food_id)


# ---------------------------------------------------------------------------
# Input rules


def parse_optional_nutrient(value: float | None) -> float | None:
    if value is None:
        return None
    if value != value or abs(value) == float("inf") or value < 0:
        raise FoodsInputError("Nutrition values cannot be negative.")
    return value


# Postgres keeps 15 significant digits of a float it is sent.
_STORED_DIGITS = Context(prec=15)


def parse_typed_nutrient(
    key: str, value: float | None, held: float | None = None
) -> float | None:
    """A nutrient a person or an agent types on a food: ``parse_optional_nutrient``,
    and a macro is also at most its limit (calories ``MAX_CALORIES``, the others
    ``MAX_MACRO_G``), flag on or off, as the ``macros`` of a write are. ``held`` is
    the number the food has: the same number sent again is no edit of it, so it is
    never refused for being over."""
    number = parse_optional_nutrient(value)
    if number is None or key not in _MACRO_WORDS:
        return number
    limit = _macro_limit(key)
    if number > limit and not (
        held is not None and _nutrient_or_held(number, held) == held
    ):
        raise UsualInputError(
            f"The {_MACRO_WORDS[key]} must be a number from 0 to {limit}.", key
        )
    return number


def _nutrient_or_held(sent: float | None, held: float | None) -> float | None:
    """The number sent, or the one the food holds when the database could not tell the
    two apart (3.5999999999999996 sent for a stored 3.6): the same number sent again is
    no edit."""
    if sent is None or held is None:
        return sent
    same = _STORED_DIGITS.create_decimal(sent) == _STORED_DIGITS.create_decimal(held)
    return held if same else sent


def parse_positive_factor(value: float | None) -> float | None:
    if value is None:
        return None
    if value != value or abs(value) == float("inf") or value <= 0:
        raise FoodsInputError(
            "Grams per item and grams per millilitre must be greater than zero."
        )
    return value


_ABSENT: Any = object()
ABSENT: Any = _ABSENT


@dataclass(slots=True)
class UsualPurchase:
    """What a write says about the usual store and amount; ``_ABSENT`` keys are
    left as they are."""

    usual_store_id: Any = _ABSENT
    usual_amount: Any = _ABSENT  # None, or (amount, unit)

    @property
    def empty(self) -> bool:
        return self.usual_store_id is _ABSENT and self.usual_amount is _ABSENT


async def parse_usual_purchase(
    store: FoodsStore, household_id: str, patch: UsualPurchase
) -> UsualPurchase:
    out = UsualPurchase()
    if patch.usual_store_id is not _ABSENT:
        raw = patch.usual_store_id
        if raw is None or (isinstance(raw, str) and js_trim(raw) == ""):
            out.usual_store_id = None
        else:
            store_id = js_trim(str(raw))
            # Kitchen owns the stores; imported here, as kitchen imports foods.
            from foodable_api.domains.kitchen import service as kitchen

            ids = {
                str(s["id"]) for s in await kitchen.store_rows(store.tx, household_id)
            }
            if store_id not in ids:
                raise FoodsInputError("Unknown store.")
            out.usual_store_id = store_id
    if patch.usual_amount is not _ABSENT:
        amount, unit = patch.usual_amount or (None, None)
        blank = patch.usual_amount is None or (
            amount is None and js_trim(unit or "") == ""
        )
        if blank:
            out.usual_amount = None
        else:
            unit_text = canonical_unit_text(unit or "")
            has_amount = amount is not None
            has_unit = unit_text != ""
            if has_amount != has_unit:
                raise FoodsInputError("Enter a usual amount with its unit.")
            if not has_amount:
                out.usual_amount = None
            else:
                if not is_quantity_unit(unit_text):
                    raise FoodsInputError("Pick a known unit for the usual amount.")
                if amount != amount or abs(amount) == float("inf") or amount <= 0:
                    raise FoodsInputError("The usual amount must be greater than zero.")
                out.usual_amount = UsualAmount(amount, unit_text)
    return out


async def hold_usual_store(store: FoodsStore, household_id: str, raw: Any) -> None:
    """The usual store's key-share lock, taken just before the write that names it
    (step 2 of the lock order, after the foods): a store deleted since
    ``parse_usual_purchase`` checked it is refused as "Unknown store.", never the
    foreign key's error. Blank or absent names no store."""
    if raw is _ABSENT or raw is None:
        return
    store_id = js_trim(str(raw))
    if not store_id:
        return
    # Kitchen owns the stores; imported here, as kitchen imports foods.
    from foodable_api.domains.kitchen import service as kitchen

    if not await kitchen.hold_store(store.tx, household_id, store_id):
        raise FoodsInputError("Unknown store.")


@dataclass(slots=True)
class FoodPatch:
    """An edit; a field left ``_ABSENT`` keeps its value (``undefined`` in TS)."""

    name: Any = _ABSENT
    brand: Any = _ABSENT
    default_unit: Any = _ABSENT
    grams_per_each: Any = _ABSENT
    grams_per_ml: Any = _ABSENT
    calories: Any = _ABSENT
    protein_g: Any = _ABSENT
    carbs_g: Any = _ABSENT
    fat_g: Any = _ABSENT
    fiber_g: Any = _ABSENT
    sugar_g: Any = _ABSENT
    alcohol_g: Any = _ABSENT
    caffeine_mg: Any = _ABSENT
    nutrition_source: Any = _ABSENT
    allergens: Any = _ABSENT
    aliases: Any = _ABSENT
    archived: Any = _ABSENT
    usual_store_id: Any = _ABSENT
    usual_amount: Any = _ABSENT

    def given(self, key: str) -> bool:
        return getattr(self, key) is not _ABSENT


_PATCH_NUTRIENTS = (
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
)

_RECIPE_FIGURE_FIELDS = (
    *_PATCH_NUTRIENTS,
    "default_unit",
    "grams_per_each",
    "grams_per_ml",
    "archived",
)


_FALLBACK_FIELDS = (*_PATCH_NUTRIENTS, "nutrition_source", "archived")


def patch_moves_fallback(patch: FoodPatch) -> bool:
    """Whether an edit can change which numbers a plain food reads from a stored
    fallback: typing a nutrient (on the food, which then has custom numbers, or on a
    product, which can complete or lose its four macros), the source of its numbers,
    archiving or restoring it. An alias cannot. A rename can too (it matches the new
    name to an ingredient again), but only a name that differs from the food's does:
    ``update_food`` takes the locks for any edit that names one, and each adapter tells
    the recipes of a food whose ingredient the edit changed (its answer carries it)."""
    return any(patch.given(key) for key in _FALLBACK_FIELDS)


def patch_tells_recipes(patch: FoodPatch) -> bool:
    """Whether the recipes are told after an edit: it can change what a recipe makes
    (``patch_moves_recipes``) or which numbers a plain food reads from its stored
    fallback (``patch_moves_fallback``, the test ``update_food`` chooses the fallback
    again by), so the future meals of the recipes reading the food follow it. Every
    adapter of an edit asks this one question."""
    tells = patch_moves_recipes(patch)
    tells |= patch_moves_fallback(patch)
    return tells


def patch_moves_recipes(patch: FoodPatch) -> bool:
    """Whether an edit can change what a recipe using the food makes (its
    nutrition, the weights its units convert by, archiving it), and so the future
    meals of those recipes; a rename or an alias cannot."""
    return any(patch.given(key) for key in _RECIPE_FIGURE_FIELDS)


def _allergen_codes(codes: Sequence[str]) -> list[str]:
    return [c for c in codes if c in NAMED_ALLERGENS or c == ALLERGEN_OTHER]


async def assert_barcode_free(
    store: FoodsStore, household_id: str, barcode: str, target_id: str | None
) -> None:
    owner_id = await store.get_barcode_food_id(household_id, barcode)
    if not owner_id or owner_id == target_id:
        return
    owner = await get_food(store, household_id, owner_id)
    if owner is not None and not owner.archived_at:
        raise FoodsInputError(f"That barcode already belongs to {owner.name}.")


async def assert_food_patch_valid(
    store: FoodsStore, household_id: str, food_id: str | None, patch: FoodPatch
) -> None:
    if patch.given("name") and patch.name is not None and not js_trim(patch.name):
        raise FoodsInputError("Enter a food name.")
    parse_positive_factor(
        patch.grams_per_each if patch.given("grams_per_each") else None
    )
    parse_positive_factor(patch.grams_per_ml if patch.given("grams_per_ml") else None)
    for key in _PATCH_NUTRIENTS:
        if patch.given(key):
            parse_optional_nutrient(getattr(patch, key))
    aliases = cast("list[str]", patch.aliases) if patch.given("aliases") else []
    for raw in aliases or []:
        alias = normalize_food_name(raw)
        if not alias:
            continue
        taken = await store.get_alias_food_id(household_id, alias)
        if taken and taken != food_id:
            raise FoodsInputError("That alias is already used.")


# ---------------------------------------------------------------------------
# Resolving a name (``findUpsertFoodByName``)


async def find_food_by_name_and_brand(
    store: FoodsStore,
    household_id: str,
    kind: FoodKind,
    name: str,
    brand: str | None,
    catalog: Sequence[Food] | None = None,
) -> Food | None:
    normalized = normalize_food_name(js_trim(name))
    if not normalized:
        return None
    want = normalize_brand(brand)
    listed = catalog if catalog is not None else await list_foods(store, household_id)
    for food in listed:
        if (
            food.kind == kind
            and food.normalized_name == normalized
            and normalize_brand(food.brand) == want
        ):
            return copy_food(food)
    return None


def _loose_matches(
    foods: Sequence[Food], kind: FoodKind, name: str, plurals: bool
) -> list[Food]:
    live = [f for f in foods if f.kind == kind and f.archived_at is None]
    key = loose_food_key(name)
    loose = [f for f in live if loose_food_key(f.name) == key]
    if loose or not plurals:
        return loose
    plural_free = plural_free_food_key(name)
    if not plural_free:
        return []
    return [f for f in live if plural_free_food_key(f.name) == plural_free]


def _prefer_loose(food: Food) -> tuple[Any, ...]:
    return (
        0 if food.brand is None else 1,
        sort_key(food.created_at),
        sort_key(food.id),
    )


async def _find_by_loose_key(
    store: FoodsStore,
    household_id: str,
    kind: FoodKind,
    name: str,
    *,
    reject_branded: bool = False,
    required_brand: Any = _ABSENT,
) -> Food | None:
    listed = await list_foods(store, household_id)
    plurals = await store.plurals_same_food(household_id)
    matches = _loose_matches(listed, kind, name, plurals)
    if reject_branded:
        matches = [f for f in matches if f.brand is None]
    if required_brand is not _ABSENT:
        want = normalize_brand(required_brand)
        matches = [f for f in matches if normalize_brand(f.brand) == want]
    if not matches:
        return None
    return copy_food(sorted(matches, key=_prefer_loose)[0])


async def _existing_by_name_or_alias(
    store: FoodsStore, household_id: str, kind: FoodKind, normalized: str
) -> Food | None:
    row = await store.get_by_normalized_name(household_id, kind, normalized)
    if row is not None:
        return food_from_row(row)
    alias_id = await store.get_alias_food_id(household_id, normalized)
    if not alias_id:
        return None
    aliased = await get_food(store, household_id, alias_id)
    if aliased is None or aliased.kind != kind or aliased.archived_at:
        return None
    return aliased


@dataclass(slots=True)
class Resolved:
    """The name found a food (``food``), or it names a new one (``name``,
    ``brand``)."""

    food: Food | None
    name: str = ""
    brand: str | None = None


async def find_upsert_food_by_name(
    store: FoodsStore, household_id: str, kind: FoodKind, name: str, brand: str | None
) -> Resolved:
    trimmed = js_trim(name)
    if not trimmed:
        raise FoodsInputError(
            "Enter a supply name." if kind == "supply" else "Enter a food name."
        )
    key_brand = normalize_brand(brand)
    exact = await find_food_by_name_and_brand(
        store, household_id, kind, trimmed, key_brand
    )
    if exact is not None:
        return Resolved(exact)
    if key_brand is None:
        existing = await _existing_by_name_or_alias(
            store, household_id, kind, normalize_food_name(trimmed)
        )
        if existing is not None and not existing.brand:
            return Resolved(existing)
        loose = await _find_by_loose_key(
            store, household_id, kind, trimmed, reject_branded=True
        )
    else:
        loose = await _find_by_loose_key(
            store, household_id, kind, trimmed, required_brand=key_brand
        )
    if loose is not None:
        return Resolved(loose)
    return Resolved(None, trimmed, key_brand)


async def similar_foods_for_new_name(
    store: FoodsStore,
    household_id: str,
    kind: FoodKind,
    name: str,
    *,
    branded: bool = False,
) -> list[SimilarEntry]:
    trimmed = js_trim(name)
    if not trimmed:
        return []
    foods = await list_foods(store, household_id)
    aliases = await store.list_all_aliases(household_id)
    candidates = similar_foods(
        trimmed, foods, aliases, kind=kind, branded=branded, keep_resolved=True
    )
    return [SimilarEntry(trimmed, candidates)] if candidates else []


def store_of(tx: Tx) -> FoodsStore:
    """The catalog store bound to ``tx``, for another domain's flow that resolves
    foods inside its own transaction (a meal's items)."""
    return FoodsStore(tx)


async def find_manual_food(
    store: FoodsStore, household_id: str, kind: FoodKind, name: str
) -> Food | None:
    """``findManualFood``: the food ``find_or_create_manual_food`` would return
    without creating one."""
    trimmed = js_trim(name)
    if not trimmed:
        return None
    existing = await _existing_by_name_or_alias(
        store, household_id, kind, normalize_food_name(trimmed)
    )
    if existing is not None:
        return existing
    return await _find_by_loose_key(store, household_id, kind, trimmed)


async def find_or_create_manual_food(
    store: FoodsStore,
    household_id: str,
    kind: FoodKind,
    name: str,
    *,
    on_similar: Literal["ask", "create"] = "create",
    fields: Mapping[str, Any] | None = None,
) -> Food:
    """``findOrCreateManualFood``: the household's food by that name (or alias, or
    loose key), else a new one; with ``ask``, a name close to existing foods is
    refused with ``SimilarFoodsError`` instead. ``fields`` are the new food's
    columns, used only when it is made: a food found is never changed."""
    trimmed = js_trim(name)
    if not trimmed:
        raise FoodsInputError(
            "Enter a supply name." if kind == "supply" else "Enter a food name."
        )
    found = await find_manual_food(store, household_id, kind, trimmed)
    if found is not None:
        return found
    if on_similar == "ask":
        entries = await similar_foods_for_names(store, household_id, kind, [trimmed])
        if entries:
            raise SimilarFoodsError(entries)
    try:
        # A savepoint: losing the name to another write made at once leaves the
        # transaction usable, and the food that write made is this one's answer, as
        # it is for a submit made a moment later.
        async with store.tx.connection.transaction():
            return await insert_food(
                store, new_food(household_id, kind, trimmed, **(fields or {}))
            )
    except DatabaseError as err:
        if not is_name_taken(err):
            raise
        raced = await find_manual_food(store, household_id, kind, trimmed)
        if raced is None:
            raise
        return raced


# ---- recipe import's name lookup (``ingredientLookupVariants``)

_LOOKUP_SIZE_WORDS = frozenset(
    {
        "extra",
        "extra-large",
        "jumbo",
        "large",
        "lg",
        "md",
        "med",
        "medium",
        "sm",
        "small",
        "x-large",
        "xl",
    }
)
_LOOKUP_PREP_WORDS = frozenset(
    {
        "beaten",
        "chopped",
        "crushed",
        "cubed",
        "diced",
        "drained",
        "fresh",
        "grated",
        "halved",
        "julienned",
        "melted",
        "minced",
        "peeled",
        "quartered",
        "rinsed",
        "seeded",
        "shredded",
        "sliced",
        "softened",
        "thawed",
        "trimmed",
    }
)
_PARENTHETICAL = re.compile(r"\([^()]*\)")
_WS = JS_WS_BODY
# JS: no "." matches a line break; "\\w" is ASCII.
_COMMA_PREP = re.compile(
    rf"^([^\n\r\u2028\u2029]+?),[{_WS}]*([A-Za-z0-9_-]+)[{_WS}]*\Z"
)


def _strip_parentheticals(name: str) -> str:
    s = name
    prev = ""
    while s != prev:
        prev = s
        s = _PARENTHETICAL.sub(" ", s)
    return js_trim(JS_SPACE_RUN.sub(" ", s))


def _lookup_token_key(token: str) -> str:
    return re.sub(r"[,.;:]+\Z", "", token.lower())


def _size_or_prep(token: str) -> bool:
    key = _lookup_token_key(token)
    return key in _LOOKUP_SIZE_WORDS or key in _LOOKUP_PREP_WORDS


def _strip_leading(tokens: list[str]) -> list[str] | None:
    if not tokens:
        return None
    if _size_or_prep(tokens[0]):
        return tokens[1:]
    if (
        len(tokens) >= 2
        and _lookup_token_key(tokens[0]) == "extra"
        and _size_or_prep(tokens[1])
    ):
        return tokens[2:]
    return None


def _strip_trailing(tokens: list[str]) -> list[str] | None:
    if not tokens:
        return None
    return tokens[:-1] if _size_or_prep(tokens[-1]) else None


def _strip_comma_prep(name: str) -> str | None:
    found = _COMMA_PREP.match(name)
    if not found:
        return None
    prep = _lookup_token_key(found.group(2))
    if prep not in _LOOKUP_PREP_WORDS and prep not in _LOOKUP_SIZE_WORDS:
        return None
    return js_trim(found.group(1))


def _gradual_variants(name: str) -> list[str]:
    variants: list[str] = []
    seen: set[str] = set()

    def push(text: str) -> None:
        t = js_trim(text)
        if not t or t in seen:
            return
        seen.add(t)
        variants.append(t)

    comma = _strip_comma_prep(name)
    if comma:
        push(comma)
    base = comma if comma is not None else name
    tokens = [t for t in JS_SPACE_RUN.split(base) if t]
    while True:
        nxt = _strip_leading(tokens)
        if nxt is None:
            nxt = _strip_trailing(tokens)
        if not nxt:
            break
        tokens = nxt
        push(" ".join(tokens))
    return variants


def ingredient_lookup_variants(raw: str, *, plurals: bool) -> list[str]:
    """``ingredientLookupVariants``: the names recipe import tries, narrowest last."""
    trimmed = js_trim(raw)
    if not trimmed:
        return []
    variants: list[str] = []

    def push(name: str) -> None:
        t = js_trim(name)
        if t and t not in variants:
            variants.append(t)

    push(trimmed)
    no_parens = _strip_parentheticals(trimmed)
    push(no_parens)
    for step in _gradual_variants(no_parens):
        push(step)
    most = variants[-1] if variants else no_parens
    if plurals:
        free = plural_free_food_key(most)
        if free:
            push(free)
    return variants


async def find_or_create_manual_food_for_recipe_import(
    store: FoodsStore,
    household_id: str,
    kind: FoodKind,
    name: str,
    *,
    on_similar: Literal["ask", "create"] = "create",
) -> Food:
    """``findOrCreateManualFoodForRecipeImport``: an import's line links to an
    existing food by its narrowed names before it creates one."""
    found = await household_food_for_import(store, household_id, kind, name)
    if found is not None:
        return found
    return await find_or_create_manual_food(
        store, household_id, kind, js_trim(name), on_similar=on_similar
    )


async def household_food_for_import(
    store: FoodsStore,
    household_id: str,
    kind: FoodKind,
    name: str,
    *,
    skip: Collection[str] = (),
) -> Food | None:
    """The household's food a recipe line's ``name`` stands for, by its narrowed names
    (``ingredient_lookup_variants``, one by one, with aliases and the household's
    setting for plurals), else ``None``: nothing is made. A food in ``skip`` (by id)
    is passed over, and the narrower names are tried after it."""
    trimmed = js_trim(name)
    if not trimmed:
        raise FoodsInputError(
            "Enter a supply name." if kind == "supply" else "Enter a food name."
        )
    plurals = await store.plurals_same_food(household_id)
    for variant in ingredient_lookup_variants(trimmed, plurals=plurals):
        found = await find_manual_food(store, household_id, kind, variant)
        if found is not None and found.id not in skip:
            return found
    return None


def _manual_food_in_listed(
    listed: Sequence[Food],
    aliases: Mapping[str, Sequence[str]],
    kind: FoodKind,
    name: str,
    plurals: bool,
) -> Food | None:
    """``findManualFoodInListed``: ``find_manual_food`` over a catalog already read."""
    trimmed = js_trim(name)
    if not trimmed:
        return None
    normalized = normalize_food_name(trimmed)
    for food in listed:
        if (
            food.kind == kind
            and not food.archived_at
            and food.normalized_name == normalized
        ):
            return food
    for food in listed:
        if food.kind != kind or food.archived_at:
            continue
        if any(normalize_food_name(a) == normalized for a in aliases.get(food.id, ())):
            return food
    matches = _loose_matches(listed, kind, trimmed, plurals)
    if not matches:
        return None
    return copy_food(sorted(matches, key=_prefer_loose)[0])


async def similar_foods_for_names(
    store: FoodsStore, household_id: str, kind: FoodKind, names: Sequence[str]
) -> list[SimilarEntry]:
    """``similarFoodsForNames``: the names that would create a new food and have
    similar ones in the catalog. Writes nothing."""
    listed = await list_foods(store, household_id)
    aliases = await store.list_all_aliases(household_id)
    plurals = await store.plurals_same_food(household_id)
    seen: set[str] = set()
    entries: list[SimilarEntry] = []
    for raw in names:
        trimmed = js_trim(raw)
        if not trimmed:
            continue
        norm = normalize_food_name(trimmed)
        if norm in seen:
            continue
        seen.add(norm)
        if _manual_food_in_listed(listed, aliases, kind, trimmed, plurals):
            continue
        candidates = similar_foods(trimmed, listed, aliases, kind=kind)
        if candidates:
            entries.append(SimilarEntry(trimmed, candidates))
    return entries


# ---------------------------------------------------------------------------
# Products and usuals


async def announce_new_usual(
    notify: Notify | None, food: Food, product_name: str | None
) -> None:
    if notify is not None:
        await notify(
            NotificationEvent(
                kind="new_usuals",
                subject_kind="food",
                subject_id=food.id,
                payload={"foodName": food.name, "productName": product_name},
            )
        )


def _assert_same_kind(a: Food, b: Food, a_id: str, b_id: str) -> None:
    if a_id == b_id:
        raise FoodsInputError("Pick two different foods.")
    if a.kind != b.kind:
        raise FoodsInputError("A product must be the same kind as its food.")


async def lock_foods_until_stable(
    store: FoodsStore,
    household_id: str,
    plan: Callable[[], Awaitable[Mapping[str, FoodLock]]],
) -> dict[str, FoodLock]:
    """Step 0 for a write that reads which foods to lock before it locks them
    (``plan``, read without a lock): they are locked by id, ``plan`` is read again,
    and a food that joined meanwhile is taken with all of them again in id order,
    never late (``lock_until_stable``)."""

    async def planned() -> dict[str, FoodLock]:
        return dict(await plan())

    async def lock(modes: dict[str, FoodLock]) -> None:
        await store.lock_foods(household_id, modes)

    return await lock_until_stable(store.tx, planned, lock, repo.widen_locks)


async def filing_locks(
    store: FoodsStore,
    household_id: str,
    product_id: str,
    food_id: str | None,
    food_lock: FoodLock = "key share",
) -> dict[str, FoodLock]:
    """Step 0 of the lock order for filing a product under a plain food (or taking
    it out with ``food_id=None``): the product, rewritten; the plain food it leaves,
    whose usual link is cleared; and the food it goes under, ``food_lock`` (key
    share to file under it, ``no key update`` when the write then makes it the
    usual, so the lock is never raised later), and the plain foods whose fallback
    the write refreshes (``with_plain_foods``), so none is taken after a product.
    The product's plain food is read without a lock, to know what to lock."""
    locks: dict[str, FoodLock] = {product_id: "no key update"}
    before = (
        await get_food(store, household_id, product_id)
        if is_pg_uuid(product_id)
        else None
    )
    if before is not None and before.generic_food_id not in (None, food_id):
        locks[before.generic_food_id] = "no key update"
    if food_id is not None:
        locks.setdefault(food_id, food_lock)
    # The plain foods whose fallback the filing changes: the one the product leaves
    # and the one it goes under, ``no key update`` since they are refreshed.
    locks = await with_plain_foods(store, household_id, locks, [product_id, food_id])
    return locks


def refuse_quick_logged(product: Food) -> None:
    """A food a quick log made is no product and no usual product: its numbers are
    for one serving, so the plain food it went under would read them as 100 g. Edit
    its numbers first, which ends the mark. Flag on or off."""
    if product.quick_logged:
        raise ApiError(
            Code.quick_logged_food,
            f"{product.name} came from a quick log. Edit its numbers first.",
        )


def refuse_merge_that_files_a_quick_log(
    kept: Food, dropped_id: str, listed: Sequence[Food]
) -> None:
    """A merge files the kept food under the dropped food's plain food and makes it
    the usual product of every food that had the dropped one: when the food it ends
    with is still a quick log, that is a filing ``link_product`` refuses, so the merge
    is refused too. ``kept`` is the food as the merge would write it, so a merge that
    ends on the other food's numbers (a person picked them) has no mark left to refuse,
    and one that files nothing is not refused."""
    if kept.quick_logged and (
        kept.generic_food_id is not None
        or any(f.usual_product_id in (kept.id, dropped_id) for f in listed)
    ):
        refuse_quick_logged(kept)


async def link_product(
    store: FoodsStore,
    household_id: str,
    product_id: str,
    food_id: str | None,
    notify: Notify | None = None,
    *,
    filing_left: dict[str, Standing] | None = None,
) -> Food:
    """Files a product under a plain food, or takes it out with ``food_id=None``.
    The product is locked to be rewritten and the food it goes under key-share
    (step 0 of the lock order), so a merge of either waits or is waited for, and a
    food merged away meanwhile is refused as unknown. The plain food the product
    leaves is locked with them, as its usual link is cleared (only that column). The
    plain foods whose fallback the write refreshes are locked with them
    (``filing_locks``), and refreshed once it is made: the one the product leaves, the
    one it goes under, and the product itself when it was a plain food and is now a
    product (it has no fallback, so its stored one goes) or a product taken out (it is
    a plain food again).

    With ``strict-macros`` on, a plain food filed over numbers it only read from its
    fallback is refused here (``last_numbers``). A caller that writes numbers of its
    own in the same edit passes ``filing_left``: the food's standing before is put in
    it, and the caller asks ``refuse_lost_numbers(..., "filing")`` once its numbers are
    written, so the edit is judged on what it leaves."""
    await lock_foods_until_stable(
        store,
        household_id,
        lambda: filing_locks(store, household_id, product_id, food_id),
    )
    before = (
        await get_food(store, household_id, product_id)
        if is_pg_uuid(product_id)
        else None
    )
    # With ``strict-macros`` on: the plain food the product leaves, and the product
    # itself when it is a plain food that becomes one, as they read their numbers now.
    if food_id is not None and before is not None:
        refuse_quick_logged(before)
    strict = before is not None and await strict_macros_on(household_id)
    leaving = (
        before.generic_food_id
        if before is not None and before.generic_food_id != food_id
        else None
    )
    becoming = (
        product_id
        if before is not None and before.generic_food_id is None and food_id
        else None
    )
    was_leaving = await standing_of(store, household_id, [leaving]) if strict else {}
    was_becoming = await standing_of(store, household_id, [becoming]) if strict else {}
    saved = await _file_product(store, household_id, product_id, food_id, notify)
    if before is not None:
        cleared: list[str] = []
        if before.generic_food_id is None and saved.generic_food_id is not None:
            # A product reads no fallback and has no concept, so its product pick and
            # its concept go with the filing; the Open Food Facts pair stays, for the
            # day it is taken out again (nothing reads or refreshes a fallback on a
            # product). Taking it out again gives it no concept: none is guessed.
            await store.clear_product_fallbacks(household_id, [product_id])
            cleared.append(product_id)
        changed = await refresh_for_event(
            store,
            household_id,
            [product_id, before.generic_food_id, saved.generic_food_id, food_id],
        )
        # Decided on what the refresh left, in this transaction: a refusal rolls the
        # filing back with it.
        await refuse_lost_numbers(store, household_id, was_leaving, "product")
        if filing_left is None:
            await refuse_lost_numbers(store, household_id, was_becoming, "filing")
        else:
            filing_left.update(was_becoming)
        return await fresh(store, household_id, saved, [*cleared, *changed])
    return saved


async def _file_product(
    store: FoodsStore,
    household_id: str,
    product_id: str,
    food_id: str | None,
    notify: Notify | None,
) -> Food:
    """``link_product`` once its locks are held."""
    product = await require_live_food(store, household_id, product_id)
    if food_id is None:
        if not product.generic_food_id:
            return product
        await store.clear_usual_product(
            household_id, product.generic_food_id, product_id, iso_now()
        )
        taken_out = await save_food(store, replace(product, generic_food_id=None))
        # A person just separated the two: it is a plain food with no ingredient, and
        # the name is not matched again, so it does not merge straight back.
        await store.set_concept_by_person(household_id, product_id, None, iso_now())
        return taken_out
    if product_id == food_id:
        raise FoodsInputError("Pick two different foods.")
    food = await require_live_food(store, household_id, food_id)
    listed = await list_foods(store, household_id)
    children = [row for row in listed if row.generic_food_id == product_id]
    if product.generic_food_id:
        if product.usual_product_id or children:
            raise FoodsInputError("A product can't have its own products.")
    else:
        if product.usual_product_id:
            raise FoodsInputError("That food already has a usual product.")
        if children:
            raise FoodsInputError("A product can't have its own products.")
    if food.generic_food_id:
        raise FoodsInputError("That food is a product of another food.")
    _assert_same_kind(product, food, product_id, food_id)
    filed = (
        replace(product, usual_added_at=None)
        if product.usual_added_at is not None
        else product
    )
    if product.generic_food_id == food_id:
        return product if filed is product else await save_food(store, filed)
    if product.generic_food_id and product.generic_food_id != food_id:
        # Only the old plain food's usual link, so an edit of it made meanwhile is
        # kept (the Saved edit locks it at step 0, as a food linked to the product).
        await store.clear_usual_product(
            household_id, product.generic_food_id, product_id, iso_now()
        )
    was_usual = is_usual_in(food, listed)
    saved = await save_food(store, replace(filed, generic_food_id=food_id))
    if not was_usual:
        await announce_new_usual(notify, food, saved.name)
    return saved


async def set_usual_purchase(
    store: FoodsStore, household_id: str, food_id: str, patch: UsualPurchase
) -> Food:
    await store.lock_foods(household_id, {food_id: "no key update"})
    parsed = await parse_usual_purchase(store, household_id, patch)
    await hold_usual_store(store, household_id, parsed.usual_store_id)
    current = await find_food_by_id(store, household_id, food_id)
    if parsed.usual_store_id is not _ABSENT:
        current.usual_store_id = parsed.usual_store_id
    if parsed.usual_amount is not _ABSENT:
        current.usual_amount = parsed.usual_amount
    return await save_food(store, current)


async def set_restock_when_low(
    store: FoodsStore, household_id: str, food_id: str, when_low: bool
) -> Food:
    """``setUsualSchedule``'s add-when-low switch: it lives on the plain food, so a
    product is refused; an unchanged value writes nothing."""
    await store.lock_foods(household_id, {food_id: "no key update"})
    food = await require_live_food(store, household_id, food_id)
    if food.generic_food_id:
        raise FoodsInputError("That food is a product of another food.")
    if food.restock_when_low == when_low:
        return food
    return await save_food(store, replace(food, restock_when_low=when_low))


def _blank(raw: str | None) -> bool:
    return raw is None or js_trim(raw) == ""


def _restock_schedule_of(raw: str | None) -> str | None:
    if _blank(raw):
        return None
    value = js_trim(cast(str, raw))
    if value in RESTOCK_SCHEDULES:
        return value
    raise FoodsInputError("Pick weekly, every N weeks, monthly, or no schedule.")


def _restock_every_weeks_of(raw: str | None) -> int | None:
    if _blank(raw):
        return None
    n = string_to_number(js_trim(cast(str, raw)))
    whole = n == n and abs(n) != float("inf") and n == int(n)
    if not whole or not 1 <= n <= RESTOCK_MAX_EVERY_WEEKS:
        raise FoodsInputError(
            f"Enter a whole number of weeks from 1 to {RESTOCK_MAX_EVERY_WEEKS}."
        )
    return int(n)


def _restock_low_level_of(raw: str | None) -> float | None:
    if _blank(raw):
        return None
    n = string_to_number(js_trim(cast(str, raw)))
    if n != n or abs(n) == float("inf") or n < 0:
        raise FoodsInputError("The low level must be zero or more.")
    return n


async def set_restock_schedule(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    *,
    schedule: str | None,
    every_weeks: str | None,
    paused: bool,
    low_level: str | None,
) -> Food:
    """``setUsualSchedule`` with the Restock sheet's whole form (the schedule, its
    weeks, paused and the low level; "Add when it runs low" is the edit sheet's).
    It lives on the plain food, so a product is refused; an unchanged schedule
    writes nothing. The food is locked before it is read (step 0 of the lock
    order), so the whole row written back is the one read."""
    await store.lock_foods(household_id, {food_id: "no key update"})
    food = await require_live_food(store, household_id, food_id)
    if food.generic_food_id:
        raise FoodsInputError("That food is a product of another food.")
    parsed = _restock_schedule_of(schedule)
    weeks = _restock_every_weeks_of(every_weeks)
    if parsed == "every_n_weeks":
        if weeks is None:
            raise FoodsInputError("Enter how many weeks between restocks.")
    elif weeks is not None:
        raise FoodsInputError("Only an every N weeks schedule takes a number of weeks.")
    nxt = replace(
        food,
        restock_schedule=parsed,
        restock_every_weeks=weeks,
        restock_paused=paused,
        restock_low_level=_restock_low_level_of(low_level),
    )
    keys = ("restock_schedule", "restock_every_weeks", "restock_paused",
            "restock_low_level")  # fmt: skip
    if all(getattr(food, k) == getattr(nxt, k) for k in keys):
        return food
    return await save_food(store, nxt)


async def set_usual_product(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    product_id: str | None,
    purchase: UsualPurchase | None = None,
    notify: Notify | None = None,
    macros: MacroFields | None = None,
) -> Food:
    """Makes a product the food's usual, or clears it with ``None``; ``purchase``
    goes on the product (on the food when clearing). Both are locked first, to be
    rewritten (step 0 of the lock order), with the plain foods whose fallback is
    refreshed once the usual is set or cleared.

    A product can't become the usual without its four macros, because a short usual
    would hide the food's own complete numbers: with ``strict-macros`` on it is
    refused with ``needs_macros`` naming the product, unless ``macros`` came with the
    request, which are saved on it first (``require_numbers``). The product's locks
    are in the first step, with the rest."""
    check = bool(product_id) and await checks_numbers(household_id, macros)

    async def plan() -> dict[str, FoodLock]:
        locks: dict[str, FoodLock] = dict.fromkeys(
            [food_id, *([product_id] if product_id else [])], "no key update"
        )
        locks = await with_plain_foods(store, household_id, locks)
        if check:
            locks = repo.widen_locks(
                locks, await numbers_locks(store, household_id, [product_id])
            )
        return locks

    await lock_foods_until_stable(store, household_id, plan)
    if check and product_id and is_pg_uuid(product_id):
        picked = await get_food(store, household_id, product_id)
        if picked is not None and not picked.archived_at:
            await require_numbers(store, household_id, picked, macros, filing=True)
    saved = await _set_usual_product(
        store, household_id, food_id, product_id, purchase, notify
    )
    # Read again when the refresh moved its pick: a food whose usual was cleared reads
    # that pick, and the row saved above holds the old one.
    changed = await refresh_for_event(store, household_id, [food_id, product_id])
    return await fresh(store, household_id, saved, changed)


async def _set_usual_product(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    product_id: str | None,
    purchase: UsualPurchase | None,
    notify: Notify | None,
) -> Food:
    """``set_usual_product`` once its locks are held."""
    if purchase is not None:
        await parse_usual_purchase(store, household_id, purchase)
        await hold_usual_store(store, household_id, purchase.usual_store_id)
    food = await require_live_food(store, household_id, food_id)
    if food.generic_food_id:
        raise FoodsInputError("That food is a product of another food.")
    if product_id is None:
        if not food.usual_product_id and purchase is None:
            return food
        if food.usual_product_id:
            await save_food(store, replace(food, usual_product_id=None))
        if purchase is not None:
            await set_usual_purchase(store, household_id, food_id, purchase)
        return await require_live_food(store, household_id, food_id)
    if product_id == food_id:
        raise FoodsInputError("Pick two different foods.")
    product = await require_live_food(store, household_id, product_id)
    refuse_quick_logged(product)
    _assert_same_kind(food, product, food_id, product_id)

    async def announce() -> None:
        if food.usual_product_id != product_id:
            await announce_new_usual(notify, food, product.name)

    if product.generic_food_id == food_id:
        await save_food(store, replace(food, usual_product_id=product_id))
    elif product.generic_food_id:
        raise FoodsInputError(
            "That product belongs to another food. Link it here first."
        )
    else:
        await link_product(store, household_id, product_id, food_id)
        refreshed = await require_live_food(store, household_id, food_id)
        await save_food(store, replace(refreshed, usual_product_id=product_id))
    if purchase is not None:
        await set_usual_purchase(store, household_id, product_id, purchase)
    await announce()
    return await require_live_food(store, household_id, food_id)


async def is_usual_food(store: FoodsStore, household_id: str, food: Food) -> bool:
    if food.archived_at or food.generic_food_id:
        return False
    if food.usual_added_at is not None or food.usual_product_id is not None:
        return True
    return is_usual_in(food, await list_foods(store, household_id))


async def create_product(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    name: str,
    fields: Mapping[str, Any],
    notify: Notify | None = None,
    *,
    make_usual: bool = False,
) -> Food:
    """A new product under a plain food, with hand-entered nutrition; with
    ``make_usual`` it becomes the food's usual (which tells the household). The
    plain food is locked first (step 0 of the lock order): a merge of it waits or is
    waited for, and two products typed under it at once are made one at a time."""

    async def plan() -> dict[str, FoodLock]:
        # With its other products (``key share``): any of them can be the pick.
        locks: dict[str, FoodLock] = {food_id: "no key update"}
        locks = await with_plain_foods(store, household_id, locks)
        return locks

    await lock_foods_until_stable(store, household_id, plan)
    plain = await require_live_food(store, household_id, food_id)
    if plain.generic_food_id:
        raise FoodsInputError("That food is a product of another food.")
    trimmed = js_trim(name)
    if not trimmed:
        raise FoodsInputError("Enter a food name.")
    nutrients = {k: parse_typed_nutrient(k, fields.get(k)) for k in _PATCH_NUTRIENTS}
    has_nutrient = any(v is not None for v in nutrients.values())
    # A supply needs no numbers, so a product typed under one is never checked.
    checked = plain.kind != "supply" and await strict_macros_on(household_id)
    if checked:
        # A product typed with only some of the four never becomes the usual over a
        # food's complete numbers: it is refused naming what it lacks.
        assert_has_macros(nutrients, name=trimmed)
    allergens = _allergen_codes(fields.get("allergens") or [])
    # Only a product that is not made the usual needs this: ``set_usual_product``
    # tells it, and says it once.
    was_usual = (
        await is_usual_food(store, household_id, plain)
        if notify is not None and not make_usual
        else True
    )
    default_unit = fields.get("default_unit")
    source = fields.get("nutrition_source")
    with name_race_refused():
        created = await insert_food(
            store,
            new_food(
                household_id,
                plain.kind,
                trimmed,
                brand=fields.get("brand"),
                default_unit=default_unit
                if default_unit is not None
                else plain.default_unit,
                grams_per_each=parse_positive_factor(fields.get("grams_per_each")),
                grams_per_ml=parse_positive_factor(fields.get("grams_per_ml")),
                **nutrients,
                saturated_fat_g=None,
                nutrition_source=source
                if source is not None
                else ("manual" if has_nutrient else None),
                allergens=allergens,
                generic_food_id=food_id,
            ),
        )
    if make_usual:
        await set_usual_product(store, household_id, food_id, created.id, None, notify)
    elif not was_usual:
        await announce_new_usual(notify, plain, created.name)
    # A product with its four macros is a candidate for the food's fallback.
    await refresh_for_event(store, household_id, [food_id])
    return created


async def add_product(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    product_id: str,
    notify: Notify | None = None,
    macros: MacroFields | None = None,
) -> tuple[Food, bool]:
    """``addProduct``: files the product under the plain food; the first one
    becomes its usual. Returns the product and whether it was made the usual. The
    plain food is locked to be rewritten from the start, as it may become the
    usual's food. A product filed under a food has its four macros, as one made the
    usual does: with ``strict-macros`` on a short one is refused naming it, unless
    ``macros`` came with the request (``require_numbers``, its locks in the first
    step)."""
    check = await checks_numbers(household_id, macros)

    async def plan() -> dict[str, FoodLock]:
        locks = await filing_locks(
            store, household_id, product_id, food_id, "no key update"
        )
        if check:
            locks = repo.widen_locks(
                locks, await numbers_locks(store, household_id, [product_id])
            )
        return locks

    await lock_foods_until_stable(store, household_id, plan)
    food = await require_live_food(store, household_id, food_id)
    if food.generic_food_id:
        raise FoodsInputError("That food is a product of another food.")
    if check:
        await require_numbers(
            store,
            household_id,
            await require_live_food(store, household_id, product_id),
            macros,
            filing=True,
        )
    product = await link_product(store, household_id, product_id, food_id)
    refreshed = await require_live_food(store, household_id, food_id)
    if refreshed.usual_product_id:
        return product, False
    await set_usual_product(store, household_id, food_id, product_id, None, notify)
    return product, True


async def remove_product(
    store: FoodsStore, household_id: str, food_id: str, product_id: str
) -> Food:
    """``removeProduct``: off the plain food's list; it stays as its own food."""
    product = await require_live_food(store, household_id, product_id)
    if product.generic_food_id != food_id:
        raise FoodsInputError("That product is not on this food's list.")
    return await link_product(store, household_id, product_id, None)


# ---------------------------------------------------------------------------
# Editing a food (``buildFoodUpdate``, ``updateFood``)


async def build_food_update(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    patch: FoodPatch,
    *,
    typed: bool = True,
) -> Food:
    """The food as ``patch`` leaves it, checked and not yet written. ``typed`` is
    ``False`` for a merge, whose patch carries numbers another food already holds:
    the limits are for numbers someone types."""
    current = await find_food_by_id(store, household_id, food_id)
    name = (
        js_trim(patch.name)
        if patch.given("name") and patch.name is not None
        else current.name
    )
    if not name:
        raise FoodsInputError("Enter a food name.")
    if patch.given("brand"):
        brand = js_trim(patch.brand) if patch.brand and js_trim(patch.brand) else None
    else:
        brand = current.brand
    default_unit = (
        (js_trim(patch.default_unit) or "g")
        if patch.given("default_unit") and patch.default_unit is not None
        else current.default_unit
    )
    allergens = (
        _allergen_codes(patch.allergens)
        if patch.given("allergens") and patch.allergens is not None
        else current.allergens
    )
    archived = patch.archived if patch.given("archived") else _ABSENT
    archiving = archived is True and current.archived_at is None
    unarchiving = archived is False and current.archived_at is not None
    if archived is _ABSENT:
        archived_at = current.archived_at
    elif archived:
        archived_at = current.archived_at or iso_now()
    else:
        archived_at = None
    normalized = normalize_food_name(name)
    if archived_at is None:
        for row in await list_foods(store, household_id):
            if (
                row.id != food_id
                and row.kind == current.kind
                and row.normalized_name == normalized
                and (row.brand or "") == (brand or "")
            ):
                raise FoodsInputError("That food already exists.")
    if patch.given("aliases") and patch.aliases:
        for raw in patch.aliases:
            alias = normalize_food_name(raw)
            if not alias or alias == normalized:
                continue
            taken = await store.get_alias_food_id(household_id, alias)
            if taken and taken != food_id:
                raise FoodsInputError("That alias is already used.")
    usual = UsualPurchase(
        usual_store_id=patch.usual_store_id,
        usual_amount=None
        if patch.given("usual_amount") and patch.usual_amount is None
        else patch.usual_amount,
    )
    parsed = (
        await parse_usual_purchase(store, household_id, usual)
        if not usual.empty
        else UsualPurchase()
    )

    def pick(key: str, parse: Any) -> Any:
        return parse(getattr(patch, key)) if patch.given(key) else getattr(current, key)

    def nutrient(key: str) -> Any:
        if not typed:
            return parse_optional_nutrient
        return partial(parse_typed_nutrient, key, held=getattr(current, key))

    nxt = replace(
        current,
        name=name,
        normalized_name=normalized,
        brand=brand,
        default_unit=default_unit,
        grams_per_each=pick("grams_per_each", parse_positive_factor),
        grams_per_ml=pick("grams_per_ml", parse_positive_factor),
        **{
            k: _nutrient_or_held(
                pick(k, nutrient(k)),
                getattr(current, k),
            )
            for k in _PATCH_NUTRIENTS
        },
        nutrition_source=patch.nutrition_source
        if patch.given("nutrition_source")
        else current.nutrition_source,
        allergens=list(allergens),
        archived_at=archived_at,
        generic_food_id=None if archiving or unarchiving else current.generic_food_id,
        usual_product_id=None if archiving or unarchiving else current.usual_product_id,
        usual_store_id=parsed.usual_store_id
        if parsed.usual_store_id is not _ABSENT
        else current.usual_store_id,
        usual_amount=parsed.usual_amount
        if parsed.usual_amount is not _ABSENT
        else copy.deepcopy(current.usual_amount),
        updated_at=iso_now(),
    )
    if any(getattr(nxt, k) != getattr(current, k) for k in OFF_FILL_KEYS):
        nxt.nutrition_basis = None
    _typed_numbers_are_custom(current, nxt, patch)
    return nxt


def _typed_numbers_are_custom(current: Food, nxt: Food, patch: FoodPatch) -> None:
    """An edit that changes any of the eight nutrients is a person typing numbers: they
    are custom whatever the food was before and whatever source the caller sends with
    them. So an edit that would end ``openfoodfacts`` ends ``manual``: a food from OFF
    stops following it, and a food that was not OFF's no longer reads a stored
    fallback over the numbers just typed. Another source sent along (``estimate``,
    ``recipe``) stands. Clearing all four macros is the one edit that still trusts the
    caller's source: a food sent one keeps it, and one sent none ends ``manual`` if it
    was OFF's.

    A quick log's mark goes only when one of the four macros changes: someone typed its
    real numbers, per 100 g or 100 ml. Fiber, sugar, alcohol or caffeine alone (or its
    weight per piece) leave its numbers one serving's, so the mark stays."""
    if not any(getattr(nxt, k) != getattr(current, k) for k in _PATCH_NUTRIENTS):
        return
    typed_a_macro = any(getattr(nxt, k) != getattr(current, k) for k in MACRO_KEYS)
    if typed_a_macro:
        nxt.quick_logged = False
    if nxt.nutrition_source != "openfoodfacts":
        return
    had, has = (
        any(getattr(food, k) is not None for k in MACRO_KEYS) for food in (current, nxt)
    )
    if patch.given("nutrition_source") and had and not has:
        return
    nxt.nutrition_source = "manual"


async def archive_locks(
    store: FoodsStore, household_id: str, food_ids: Iterable[str]
) -> dict[str, FoodLock]:
    """Step 0 of the lock order for archiving these foods: each of them ``for
    update`` (a write filing a row under one waits, then finds it archived, as after
    a merge) and every food linked to them (their plain food, products and usual
    product) ``no key update``, since archiving rewrites those links. The links are
    read without a lock, to know what to lock; the caller reads again once it holds
    them all."""
    ids = list(dict.fromkeys(food_ids))
    modes: dict[str, FoodLock] = {}
    for food_id in ids:
        for linked in await store.linked_food_ids(household_id, food_id):
            modes[linked] = "no key update"
    for food_id in ids:
        modes[food_id] = "update"
    return modes


def concept_reads(food: Food) -> tuple[object, ...]:
    """Everything the automatic ingredient of a food is worked out from: its name and
    what ``concept_eligible`` reads (its kind, a quick log's mark, the food it is a
    product of, its brand and its Open Food Facts code)."""
    return (
        food.name,
        food.kind,
        food.quick_logged,
        food.generic_food_id,
        food.brand,
        food.off_source_id,
    )


def patch_rematches(patch: FoodPatch) -> bool:
    """Whether an edit can change what the match by name reads of a food (its name or
    its brand; the others, the quick log's mark, move with typed numbers, which
    ``patch_moves_fallback`` already names): ``update_food`` takes the plain food's
    locks for any edit that does, and each adapter reads the food first."""
    return patch.given("name") or patch.given("brand")


async def automatic_concept(store: FoodsStore, before: Food, after: Food) -> str | None:
    """The ingredient the match by name gives ``after``, the food as a write leaves it,
    which stood as ``before``. A person's choice (or clearing) is never touched; nor
    is the ingredient of a food that is archived, or one the write left reading the
    same things (``concept_reads``): ``before``'s own stands. Otherwise it is the match
    of the food as it now is, none for a food the match skips, so a brand it gains
    takes the ingredient away and a brand it loses lets the name match."""
    if (
        before.concept_source == "person"
        or after.archived_at is not None
        or concept_reads(after) == concept_reads(before)
    ):
        return before.concept
    return await assign_concept(store, after.name) if concept_eligible(after) else None


async def settle_concept(
    store: FoodsStore, household_id: str, before: Food, after: Food
) -> bool:
    """Writes the automatic ingredient of ``after`` (``automatic_concept``) when it is
    not ``before``'s, and lets go of the old one's pick (never the food's own Open
    Food Facts code, never a bought product): the caller chooses the fallback again
    in the same transaction. For the writes that change what the match reads without
    being an edit of the food (typed numbers that end a quick log's mark, a merge).
    Whether the ingredient changed."""
    wanted = await automatic_concept(store, before, after)
    if wanted == before.concept:
        return False
    await store.set_concept_by_name(household_id, after.id, wanted)
    await store.drop_concept_pick(household_id, after.id, own_off_key(before))
    return True


async def update_food(
    store: FoodsStore, household_id: str, food_id: str, patch: FoodPatch
) -> Food:
    archiving = patch.given("archived") and patch.archived is True
    moves = patch_moves_fallback(patch)
    # A name or a brand that turns out to differ is matched to an ingredient again,
    # which can move the fallback: that is known only once the food is read, so any
    # edit that names one takes the same locks as an edit that can move it.
    locking = moves or patch_rematches(patch)

    # Held already when the caller took them at step 0 (the PATCH route, a bulk
    # delete); otherwise taken here before the read the edit is built from, and a
    # food linked since is taken with them again in order (an archived food is held
    # ``for update``, so none can be linked to it after that). An edit that can move
    # a fallback takes the plain foods it refreshes with them, never after.
    async def plan() -> dict[str, FoodLock]:
        locks: dict[str, FoodLock] = {food_id: "no key update"}
        if archiving:
            locks = await archive_locks(store, household_id, [food_id])
        if locking:
            locks = await with_plain_foods(store, household_id, locks)
        return locks

    await lock_foods_until_stable(store, household_id, plan)
    current = await find_food_by_id(store, household_id, food_id)
    archiving = archiving and current.archived_at is None
    linked = await store.linked_food_ids(household_id, food_id) if moves else []
    nxt = await build_food_update(store, household_id, food_id, patch)
    # What the match reads (the name, the brand, a quick log's mark the typed numbers
    # end) worked out again for the food as it will stand, unless a person chose (or
    # cleared) its ingredient: one that no longer matches, or no longer qualifies,
    # clears it. An old ingredient's pick goes with it, below.
    rematched = await automatic_concept(store, current, nxt)
    re_conceived = rematched != current.concept
    # With ``strict-macros`` on: no edit leaves a food with fewer of the four macros
    # than it had, and what the edit takes away (its numbers cleared, or the last
    # product with numbers of the plain food an archived product leaves) is read
    # again once the refresh below has chosen the fallback, in this transaction.
    strict = (moves or re_conceived) and await strict_macros_on(household_id)
    was_cleared: dict[str, Standing] = {}
    was_product: dict[str, Standing] = {}
    keep_the_basis_of_numbers_it_fills(current, nxt)
    if strict:
        refuse_fewer_macros(current, nxt)
        if archiving:
            was_product = await standing_of(
                store, household_id, [current.generic_food_id]
            )
        else:
            # Whatever else the body holds: ``archived: false`` on a live food changes
            # nothing, so it is no way round the check of what the edit takes away.
            was_cleared = await standing_of(store, household_id, [food_id])
    if patch.given("usual_store_id"):
        await hold_usual_store(store, household_id, nxt.usual_store_id)
    if archiving:
        # Only the link is written, and only while it still names this food, so an
        # edit, re-filing or merge of the linked food made meanwhile is kept.
        stamp = iso_now()
        if current.generic_food_id:
            await store.clear_usual_product(
                household_id, current.generic_food_id, current.id, stamp
            )
        else:
            await store.unfile_products(household_id, current.id, stamp)
    # A rename (or unarchive) racing another write to the same name loses the name
    # key once that write commits: refused in the words the check above gives.
    with name_race_refused("That food already exists."):
        saved = await write_food(store, nxt)
    if saved is None:
        raise FoodsInputError("Unknown food.")
    saved = await let_go_of_a_pick_over_numbers(store, current, saved)
    if re_conceived:
        await store.set_concept_by_name(household_id, food_id, rematched)
        own_code = own_off_key(current)
        await store.drop_concept_pick(household_id, food_id, own_code)
    if patch.given("aliases") and patch.aliases is not None:
        for alias in await store.list_aliases(household_id, food_id):
            await store.delete_alias(household_id, alias)
        for raw in patch.aliases:
            alias = normalize_food_name(raw)
            if not alias or alias == saved.normalized_name:
                continue
            taken = await store.get_alias_food_id(household_id, alias)
            if taken and taken != food_id:
                raise FoodsInputError("That alias is already used.")
            await store.set_alias(household_id, alias, food_id)
    if moves or re_conceived:
        # The food, the plain food it is a product of, and (on archiving) every food
        # it was linked to, read before its links were cleared.
        refreshed = [food_id, current.generic_food_id]
        refreshed.extend(linked)
        changed = await refresh_for_event(store, household_id, refreshed)
        await refuse_lost_numbers(store, household_id, was_product, "product")
        await refuse_lost_numbers(store, household_id, was_cleared, "cleared")
        if archiving and current.generic_food_id is None:
            # The products it unfiled are plain foods again and read the fallback
            # they kept while filed (a product keeps its Open Food Facts pair, and
            # reads none): what the recipes using them make moves though nothing
            # stored changed.
            recipe_follow.note_fallbacks_changed(household_id, linked)
        # A change of ingredient lets go of the old one's pick before the refresh
        # reads the food, so the refresh finds nothing to change on a food left with
        # none: the row saved above still holds that pick, and is read again.
        return await fresh(
            store,
            household_id,
            saved,
            {*changed, food_id} if re_conceived else changed,
        )
    return saved


# ---------------------------------------------------------------------------
# Merging (``mergeFoods``)


def assert_mergeable(keep: Food, drop: Food, listed: Sequence[Food]) -> None:
    if keep.id == drop.id:
        raise FoodsInputError("Pick two different foods to merge.")
    if drop.archived_at:
        raise FoodsInputError("Unknown food.")
    if drop.kind != keep.kind:
        raise FoodsInputError("Foods must be the same kind to merge.")
    if family_of(keep) == family_of(drop):
        raise FoodsInputError("Those are already the same food. Use Set usual instead.")
    if keep.generic_food_id and drop.generic_food_id:
        raise FoodsInputError("Those belong to different foods. Unlink one first.")
    products = sum(1 for r in listed if r.generic_food_id in (drop.id, keep.id))
    generic = keep.generic_food_id or drop.generic_food_id
    usual = keep.usual_product_id or drop.usual_product_id
    if generic and (products > 0 or usual):
        raise FoodsInputError("Merging those would nest products two deep.")


def merge_survivor(
    keep: Food, drop: Food, listed: Sequence[Food], *, picked: bool = False
) -> Food:
    """The kept food as a merge of ``drop`` into it would write it, after the checks
    that refuse a merge before it writes anything (``assert_mergeable``,
    ``refuse_merge_that_files_a_quick_log``). Reads and writes nothing, takes no lock:
    ``merge_foods`` calls it under its locks, and the plan of automatic merges
    (``plan_concept_merges``) calls it to ask what a merge would do."""
    assert_mergeable(keep, drop, listed)
    merged = merged_food_fields(keep, drop, picked=picked)
    generic = keep.generic_food_id or drop.generic_food_id
    keep_next = replace(
        keep,
        **merged,
        generic_food_id=generic,
        usual_product_id=keep.usual_product_id or drop.usual_product_id,
        updated_at=iso_now(),
    )
    if generic:
        keep_next.usual_added_at = None
    refuse_merge_that_files_a_quick_log(keep_next, drop.id, listed)
    return keep_next


async def lock_merge(
    store: FoodsStore, household_id: str, keep_id: str, drop_id: str
) -> None:
    """Step 0 of the lock order for a merge, before any read the merge plans from:
    the kept and the dropped food ``for update``; every food the merge rewrites a
    link of (the dropped food's products, a food whose usual product it is) ``no
    key update``; and the foods the two name (plain food, usual product) ``key
    share``, as the kept row is written with them. All by id. Two merges sharing a
    food, crossed or not, then run one after the other, and so does an edit of any
    of those foods. A text that is not a uuid names no food: "Unknown food.", as a
    food that is gone."""
    if not is_pg_uuid(keep_id) or not is_pg_uuid(drop_id):
        raise FoodsInputError("Unknown food.")

    async def plan() -> dict[str, FoodLock]:
        modes = await store.merge_lock_plan(household_id, keep_id, drop_id)
        modes[keep_id] = modes[drop_id] = "update"
        return modes

    # Once the dropped food is held ``for update`` nothing can come to name it (the
    # foreign key key-shares it), and what named it meanwhile has committed; the
    # kept and dropped rows' own links cannot change either. So the plan read again
    # under the locks is the whole set, and one that grew is taken again in order.
    await lock_foods_until_stable(store, household_id, plan)


async def merge_foods(
    store: FoodsStore,
    household_id: str,
    keep_id: str,
    drop_id: str,
    *,
    picked: bool = False,
) -> Food:
    """Moves the dropped food's barcodes, aliases (its name too), references and
    products onto the kept one, fills the kept one's unknowns, and archives the
    dropped one. Deletes nothing. Both foods are locked first (``lock_merge``), so
    a second merge of either waits and then finds its food merged away, and a write
    filing a row under the dropped food waits and then finds it archived.

    Which numbers the kept food ends with is ``numbers_come_from_drop``'s rule; the
    pair merge passes ``picked`` because the person has chosen them (the weight for one
    piece too, which is then on the kept food already). The dropped food's
    stored Open Food Facts pair goes with its numbers when the kept food has none to
    stand on (``pair_that_goes_with_the_numbers``); a fallback chosen from the
    products and numbers the kept food ends with is the follow-up's, once this has
    committed.

    A merge that would leave a quick-logged food filed under a plain food, or the
    usual product of one, is refused with ``quick_logged_food`` before it writes
    anything (``refuse_merge_that_files_a_quick_log``)."""
    await lock_merge(store, household_id, keep_id, drop_id)
    keep = await find_food_by_id(store, household_id, keep_id)
    drop = await get_food(store, household_id, drop_id)
    if drop is None:
        raise FoodsInputError("Unknown food.")
    listed = await list_foods(store, household_id)
    keep_next = merge_survivor(keep, drop, listed, picked=picked)
    for barcode in await store.delete_barcodes_for_food(household_id, drop_id):
        if not await store.get_barcode_food_id(household_id, barcode):
            await store.set_barcode(household_id, barcode, keep_id)
    aliases = await store.delete_aliases_for_food(household_id, drop_id)
    extra = normalize_food_name(drop.name)
    if extra and extra != keep.normalized_name:
        aliases.append(extra)
    for alias in aliases:
        if not await store.get_alias_food_id(household_id, alias):
            await store.set_alias(household_id, alias, keep_id)
    await store.repoint_food_refs(household_id, drop_id, keep_id)
    await write_food(store, keep_next)
    # The merge ends a quick log's mark when the kept food takes the dropped one's
    # numbers: the match by name reads it. The fallback is chosen again once it commits.
    await settle_concept(store, household_id, keep, keep_next)
    await let_go_of_a_pick_over_numbers(store, keep, keep_next)
    pair = pair_that_goes_with_the_numbers(keep, drop, keep_next)
    if pair is not None:
        # With the row ``lock_merge`` holds ``for update``: no other lock is taken.
        await store.write_fallbacks(
            household_id, [(keep_id, None, pair.off_code, pair.off)]
        )
    # Only the link of each food naming the dropped one, so an edit of it made
    # meanwhile is kept.
    stamp = iso_now()
    await store.refile_products(household_id, drop_id, keep_id, stamp)
    await store.repoint_usual_products(household_id, drop_id, keep_id, stamp)
    await write_food(
        store,
        replace(
            drop,
            generic_food_id=None,
            usual_product_id=None,
            archived_at=iso_now(),
            updated_at=iso_now(),
        ),
    )
    saved = await get_food(store, household_id, keep_id)
    if saved is None:
        raise FoodsInputError("Unknown food.")
    return saved


# ---------------------------------------------------------------------------
# The plan of automatic merges (plain foods that share a concept)


@dataclass(frozen=True, slots=True)
class ConceptMerge:
    """One merge of the plan. ``keep`` is the survivor as it stands when this merge
    runs (after the merges of the group before it), ``drop`` the food that goes into
    it. ``numbers_from`` says whose numbers ``keep`` ends with (``numbers_come_from_drop``).
    ``reason`` is why ``merge_foods`` would refuse the pair, else ``None``: a pair with
    a reason is skipped and ``keep`` stays as it was for the next one."""

    concept: str
    keep: Food
    drop: Food
    numbers_from: Literal["keep", "drop"]
    reason: str | None = None


def _survivor_order(
    refs: Mapping[str, int], with_usual: set[str]
) -> Callable[[Food], Any]:
    """The sort key of the survivor: an ordinary food before a quick-logged one,
    whatever the counts say, then one with a usual product, then the one with more
    references. A stable sort over the foods in age order (then id) leaves the older
    first."""

    def key(food: Food) -> tuple[bool, bool, int]:
        return (food.quick_logged, food.id not in with_usual, -refs.get(food.id, 0))

    return key


def _after_merge(listed: Sequence[Food], keep_next: Food, drop: Food) -> list[Food]:
    """``listed`` once ``drop`` is merged into the food now ``keep_next``: what
    ``merge_foods`` leaves of the foods that named the dropped one."""
    out: list[Food] = []
    for food in listed:
        if food.id == drop.id:
            continue
        if food.id == keep_next.id:
            out.append(keep_next)
            continue
        if drop.id in (food.generic_food_id, food.usual_product_id):
            food = replace(
                food,
                generic_food_id=keep_next.id
                if food.generic_food_id == drop.id
                else food.generic_food_id,
                usual_product_id=keep_next.id
                if food.usual_product_id == drop.id
                else food.usual_product_id,
            )
        out.append(food)
    return out


async def plan_concept_merges(
    store: FoodsStore, household_id: str, concept: str | None = None
) -> list[ConceptMerge]:
    """What an automatic merge would do, read and never written or locked: one entry
    for each live plain food (no supply, product or archived food) that shares its
    stored concept with another, or only the ``concept`` group when one is given.

    The survivor of a group is the food with a usual product (its ``usual_product_id``
    names a live product filed under it; being on Usuals or having a product filed
    under it is not enough), else the one with more references (recipe lines, fridge
    items, grocery lines and meal items, each one), else the older, and an ordinary
    food is kept over a quick-logged one whatever the counts;
    the others merge into it oldest first, and each pair is judged on the survivor as
    the merges before it leave it (``merge_survivor``, so the plan refuses what
    ``merge_foods`` would). Both foods of a pair someone kept separate sit out every
    group, and each is listed last as a skipped entry (``_kept_separate_entries``). A
    tie ends by id. Reads in four statements, however many foods there are."""
    rows = await store.concept_merge_foods(household_id, concept)
    dismissed = await store.dismissed_duplicate_food_ids(household_id)
    groups: dict[str, list[Food]] = {}
    everyone: dict[str, list[Food]] = {}
    refs: dict[str, int] = {}
    with_usual: set[str] = set()
    for row in rows:
        food = food_from_row(row)
        if food.concept is None or food.kind != "food" or not is_plain_food_row(food):
            continue
        refs[food.id] = int(row["ref_count"])
        if row["has_usual_product"]:
            with_usual.add(food.id)
        everyone.setdefault(food.concept, []).append(food)
        if food.id not in dismissed:
            groups.setdefault(food.concept, []).append(food)
    members = [f.id for group in groups.values() if len(group) > 1 for f in group]
    related = (
        [
            food_from_row(r)
            for r in await store.concept_merge_neighbours(household_id, members)
        ]
        if members
        else []
    )
    order = _survivor_order(refs, with_usual)
    plan: list[ConceptMerge] = []
    for group_concept, group in groups.items():
        if len(group) < 2:
            continue
        ids = {f.id for f in group}
        listed = [
            *group,
            *(
                f
                for f in related
                if f.id not in ids
                and (f.generic_food_id in ids or f.usual_product_id in ids)
            ),
        ]
        # ``min`` takes the first of equals, and the read gave the foods oldest first.
        keep = min(group, key=order)
        for drop in (f for f in group if f.id != keep.id):
            drops_numbers = numbers_come_from_drop(keep, drop)
            numbers_from: Literal["keep", "drop"] = "drop" if drops_numbers else "keep"
            try:
                keep_next = merge_survivor(keep, drop, listed)
            except ApiError as refused:
                plan.append(
                    ConceptMerge(
                        group_concept, keep, drop, numbers_from, str(refused.detail)
                    )
                )
                continue
            plan.append(ConceptMerge(group_concept, keep, drop, numbers_from))
            listed = _after_merge(listed, keep_next, drop)
            keep = keep_next
    plan.extend(_kept_separate_entries(everyone, dismissed, order))
    return plan


def _kept_separate_entries(
    everyone: Mapping[str, Sequence[Food]],
    dismissed: set[str],
    order: Callable[[Food], Any],
) -> list[ConceptMerge]:
    """One skipped entry for each food someone kept separate that shares its stored
    concept with another live plain food, so the report says why it is not in the
    plan. ``keep`` is the survivor of the whole group (those foods too), ``drop`` the
    food sitting out; when that food is the survivor it is paired with the next one in
    order. A pair is listed once. These foods take no part in any merge."""
    out: list[ConceptMerge] = []
    seen: set[frozenset[str]] = set()
    for concept, group in everyone.items():
        if len(group) < 2:
            continue
        ranked = sorted(group, key=order)
        for food in ranked:
            if food.id not in dismissed:
                continue
            keep, drop = (
                (ranked[0], food) if food is not ranked[0] else (food, ranked[1])
            )
            pair = frozenset((keep.id, drop.id))
            if pair in seen:
                continue
            seen.add(pair)
            out.append(
                ConceptMerge(
                    concept,
                    keep,
                    drop,
                    "drop" if numbers_come_from_drop(keep, drop) else "keep",
                    f"Someone kept {food.name} separate.",
                )
            )
    return out


# ---------------------------------------------------------------------------
# Search (``searchFoodCatalog``)


async def payload_after_follow_up(
    actor: Actor, household_id: str, built: dict[str, Any]
) -> dict[str, Any]:
    """The record of the food a merge kept, as it stands once the follow-up that chose
    the fallbacks again has run (``refresh_after_commit``): the answer a merge builds
    inside its own transaction is read before that follow-up, so it can show the
    numbers the food had before it. Read again in a transaction of its own, so it is
    what ``get_food`` answers next. A follow-up that failed (it is logged and never
    reaches the caller) leaves the food as the merge committed it, and a read that
    fails answers with ``built``, the record the merge made: the merge is done either
    way."""
    try:
        async with run(actor) as tx:
            store = FoodsStore(tx)
            food = await get_food(store, household_id, str(built["id"]))
            if food is None or food.archived_at:
                return built
            return await food_payload_of(store, household_id, food)
    except Exception:
        logger.exception("the merged food %s was not read again", built.get("id"))
        return built


def shown_food(food: Food, effective: EffectiveFood) -> Food:
    """The food a reader that has always shown a food's own columns (search, the
    ``get_food`` record) shows its numbers from: the stored fallback's numbers when
    that is where the food's numbers come from, else the food itself, so a food with
    no stored fallback reads exactly as it did. The usual product's and the custom
    numbers reach those readers through ``effective``, as before. A quick-logged food
    whose own numbers are not in use (a usual product with numbers gives them) shows
    the numbers in use: its own are one serving's, and no reader labels them per
    100 g."""
    if effective.source == "fallback":
        return effective.food
    if food.quick_logged and not effective.food.quick_logged:
        return effective.food
    return food


PER_SERVING_LINE = "1 serving"


def search_hit(
    food: Food,
    barcode: str | None,
    names: Mapping[str, str],
    *,
    per_serving: bool = False,
) -> dict[str, Any]:
    """A household food as a search answers it. Pass ``shown_food``, so a food held
    by a stored fallback answers with the fallback's numbers. ``per_serving``: the
    numbers are one serving's (a quick-logged food whose own numbers are in use), so
    its ``serving`` reads "1 serving" where any other food's reads "100 g"."""
    return {
        "food_id": food.id,
        "name": food.name,
        "brand": food.brand,
        "barcode": barcode,
        "source": "household",
        "calories": food.calories,
        "protein_g": food.protein_g,
        "carbs_g": food.carbs_g,
        "fat_g": food.fat_g,
        "fiber_g": food.fiber_g,
        "sugar_g": food.sugar_g,
        "serving": PER_SERVING_LINE if per_serving else "100 g",
        "default_unit": food.default_unit,
        **_generic_fields(food, names),
    }


def _generic_fields(food: Food | None, names: Mapping[str, str]) -> dict[str, Any]:
    if food is None or not food.generic_food_id:
        return {"generic_food_id": None, "generic_food_name": None}
    return {
        "generic_food_id": food.generic_food_id,
        "generic_food_name": names.get(food.generic_food_id),
    }


async def search_food_catalog(
    store: FoodsStore,
    household_id: str,
    query: str,
    off_hits: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Household foods by words first, then Open Food Facts hits the household
    does not hold under their barcode."""
    listed = await list_foods(store, household_id)
    aliases = await store.list_all_aliases(household_id)
    household = match_foods_by_words(query, listed, aliases)
    names = {row.id: row.name for row in listed}
    by_id = {row.id: row for row in listed}
    resolved = effective_foods_from_listed(listed)
    barcodes_by_food = await store.list_barcodes_for_foods(
        household_id, [food.id for food in household]
    )
    held: set[str] = set()
    hits: list[dict[str, Any]] = []
    for food in household:
        barcodes = barcodes_by_food.get(food.id, [])
        held.update(barcodes)
        hits.append(
            search_hit(
                shown_food(food, resolved[food.id]),
                barcodes[0] if barcodes else None,
                names,
                per_serving=resolved[food.id].food.quick_logged,
            )
        )
    to_resolve = [hit for hit in off_hits if hit["barcode"] not in held]
    owners = await store.get_barcode_food_ids(
        household_id, [str(h["barcode"]) for h in to_resolve]
    )
    for hit in to_resolve:
        existing_id = owners.get(str(hit["barcode"]))
        existing = None
        if existing_id is not None:
            existing = by_id.get(existing_id) or await get_food(
                store, household_id, existing_id
            )
        hits.append(
            {
                "food_id": existing_id,
                "name": hit["name"],
                "brand": hit.get("brand"),
                "barcode": hit["barcode"],
                "source": hit["source"],
                "calories": hit.get("calories"),
                "protein_g": hit.get("protein_g"),
                "carbs_g": hit.get("carbs_g"),
                "fat_g": hit.get("fat_g"),
                "fiber_g": hit.get("fiber_g"),
                "sugar_g": hit.get("sugar_g"),
                "serving": hit.get("serving"),
                "default_unit": None,
                **_generic_fields(existing, names),
            }
        )
    return hits


# ---------------------------------------------------------------------------
# An Open Food Facts hit on a household food


def food_quality_from_hit(hit: Mapping[str, Any]) -> FoodQuality | None:
    q = hit.get("quality")
    if q is None:
        return None
    tags = q.get("additives_tags")
    return FoodQuality(
        nutriscore_grade=q.get("nutriscore_grade"),
        nova_group=q.get("nova_group"),
        ecoscore_grade=q.get("ecoscore_grade"),
        additives=None
        if tags is None
        else [Additive(t, additive_risk(t)) for t in tags],
        allergens_tags=_text_array(q.get("allergens_tags")),
        traces_tags=_text_array(q.get("traces_tags")),
        ingredients_analysis_tags=_text_array(q.get("ingredients_analysis_tags")),
        labels_tags=_text_array(q.get("labels_tags")),
        fetched_at=str(q.get("fetched_at")),
    )


def _ms(iso: str) -> float:
    return parse_date(iso)


def _hit_quality_newer(food: Food, hit: Mapping[str, Any]) -> bool:
    nxt = food_quality_from_hit(hit)
    if nxt is None:
        return False
    if food.off_quality is None:
        return True
    return _ms(nxt.fetched_at) > _ms(food.off_quality.fetched_at)


def _non_negative(value: float | None) -> float | None:
    return None if value is not None and value < 0 else value


def catalog_nutrition_from_off(hit: Mapping[str, Any]) -> dict[str, float | None]:
    per100 = hit.get("per_100")
    keys = {
        "calories": "calories",
        "protein_g": "protein_g",
        "carbs_g": "carbs_g",
        "fat_g": "fat_g",
        "fiber_g": "fiber_g",
        "sugar_g": "sugar_g",
        "saturated_fat_g": "saturated_fat_g",
        "alcohol_g": "alcohol_g",
    }
    if per100 is not None:
        return {k: _non_negative(per100.get(v)) for k, v in keys.items()}
    serving = JS_SPACE_RUN.sub("", js_trim(str(hit.get("serving") or "")).lower())
    if serving == "100g":
        out = {k: hit.get(v) for k, v in keys.items()}
        out["saturated_fat_g"] = _non_negative(hit.get("saturated_fat_g"))
        return out
    return dict.fromkeys(keys)


def serving_from_off(hit: Mapping[str, Any]) -> ServingLine | None:
    label = js_trim(str(hit.get("serving_size") or ""))
    if not label:
        return None
    amount = hit.get("serving_quantity")
    if amount is None or amount != amount or abs(amount) == float("inf") or amount <= 0:
        return None
    raw = js_trim(str(hit.get("serving_quantity_unit") or "")).lower()
    if raw in ("g", "gr", "gram", "grams"):
        return ServingLine(label, amount, "g")
    if raw == "ml":
        return ServingLine(label, amount, "ml")
    return None


def off_nutrition_patch_from_hit(
    food: Food, hit: Mapping[str, Any]
) -> dict[str, Any] | None:
    """What a hit adds to a food: the empty numbers it may fill, the serving and the
    nutrient levels. A quick log's numbers are one serving's, so none per 100 g joins
    them."""
    patch: dict[str, Any] = {}
    nutrition = catalog_nutrition_from_off(hit)
    hit_basis = hit.get("nutrition_basis") or "100g"
    adopt = (
        food.nutrition_basis is None
        and hit.get("per_100") is not None
        and basis_adoptable(food)
    )
    matches = (
        food.nutrition_basis == hit_basis
        if food.nutrition_basis is not None
        else adopt or hit_basis == "100g"
    )
    if adopt:
        patch["nutrition_basis"] = hit_basis
    if matches and not food.quick_logged:
        if food.saturated_fat_g is None and nutrition["saturated_fat_g"] is not None:
            patch["saturated_fat_g"] = nutrition["saturated_fat_g"]
        if hit.get("per_100") is not None and food.nutrition_source == "openfoodfacts":
            for key in OFF_FILL_KEYS:
                if getattr(food, key) is None and nutrition[key] is not None:
                    patch[key] = nutrition[key]
    serving = serving_from_off(hit)
    if food.serving is None and serving is not None:
        patch["serving"] = serving
    levels = filter_off_nutrient_levels(hit.get("nutrient_levels"))
    if levels is not None and (
        food.off_nutrient_levels is None or _hit_quality_newer(food, hit)
    ):
        patch["off_nutrient_levels"] = levels
    return patch or None


async def set_food_quality(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    quality: FoodQuality,
) -> Food | None:
    """The only way the OFF quality columns are written (``[]`` is OFF listing
    none, ``None`` OFF saying nothing)."""
    row = await store.set_food_quality(
        household_id,
        food_id,
        off_quality_row_fields(quality),
    )
    return None if row is None else food_from_row(row)


async def apply_hit_quality(
    store: FoodsStore,
    food: Food,
    hit: Mapping[str, Any],
    filled: list[str] | None = None,
) -> Food:
    """Fill what Open Food Facts adds to a food and stamp its quality. ``filled``,
    when given, collects the id of a food whose nutrition this wrote. Either way the
    write is noted (``recipe_follow.note_numbers_changed``): every caller tells the
    recipes (``recipe_follow.after_food_write``) once its write has committed, and
    that chooses the fallback of the plain food again too."""
    current = food
    patch = off_nutrition_patch_from_hit(current, hit)
    if patch:
        row = await store.set_food_off_nutrition(
            current.household_id, current.id, patch
        )
        if row is not None:
            current = await let_go_of_a_pick_over_numbers(
                store, current, food_from_row(row)
            )
            if filled is not None:
                filled.append(current.id)
            # A product that gained its numbers may now be its plain food's pick, or
            # the pick's figures moved: the caller may hold other foods, so the plain
            # food is chosen again once the write has committed (``after_food_write``).
            recipe_follow.note_numbers_changed(current.household_id, [current.id])
    if not _hit_quality_newer(current, hit):
        return current
    quality = food_quality_from_hit(hit)
    if quality is None:
        return current
    updated = await set_food_quality(store, current.household_id, current.id, quality)
    if updated is not None:
        return updated
    return await get_food(store, current.household_id, current.id) or current


async def refresh_food_quality_by_barcode(
    store: FoodsStore, household_id: str, barcode: str, hit: Mapping[str, Any]
) -> Food | None:
    food_id = await store.get_barcode_food_id(household_id, barcode)
    if not food_id:
        return None
    food = await get_food(store, household_id, food_id)
    if food is None or food.archived_at:
        return None
    return await apply_hit_quality(store, food, hit)


# ---------------------------------------------------------------------------
# A food from a barcode (``findOrCreateFoodByBarcode*``)

_OFF_ALLERGEN_MAP = {
    "peanut": "peanut",
    "peanuts": "peanut",
    "tree-nut": "tree_nut",
    "tree-nuts": "tree_nut",
    "nuts": "tree_nut",
    "nut": "tree_nut",
    "milk": "milk",
    "lactose": "milk",
    "egg": "egg",
    "eggs": "egg",
    "wheat": "wheat",
    "gluten": "wheat",
    "soy": "soy",
    "soya": "soy",
    "soybean": "soy",
    "soybeans": "soy",
    "fish": "fish",
    "shellfish": "shellfish",
    "crustaceans": "shellfish",
    "crustacean": "shellfish",
    "molluscs": "shellfish",
    "mollusks": "shellfish",
    "sesame": "sesame",
    "sesame-seeds": "sesame",
}
_OFF_COUNT_UNITS = frozenset(
    {
        "",
        "each",
        "unit",
        "units",
        "pcs",
        "pc",
        "piece",
        "pieces",
        "serving",
        "servings",
        "x",
        "count",
        "counts",
        "item",
        "items",
        "egg",
        "eggs",
    }
)
_COUNT_SERVING_WORD = re.compile(
    r"\b(egg|eggs|cookie|cookies|slice|slices|piece|pieces|each|unit|capsule"
    r"|tablet|bar|bars)\b",
    re.IGNORECASE | re.ASCII,
)
_LEADING_NUMBER = re.compile(r"^([0-9]+(?:\.[0-9]+)?)")
_GRAMS_IN_LABEL = re.compile(
    rf"([0-9]+(?:\.[0-9]+)?){JS_WS}*g\b", re.IGNORECASE | re.ASCII
)


def map_off_allergen_tags(tags: object) -> list[str]:
    """``mapOffAllergenTags``: OFF's allergen tags as the household's codes."""
    if not isinstance(tags, list):
        return []
    seen: dict[str, None] = {}
    for tag in cast(list[object], tags):
        if not isinstance(tag, str):
            continue
        slug = js_trim(tag).lower()
        slug = slug.removeprefix("en:").replace("_", "-")
        mapped = _OFF_ALLERGEN_MAP.get(slug)
        if mapped:
            seen[mapped] = None
    return list(seen)


def allergens_of_hit(hit: Mapping[str, Any]) -> list[str]:
    """The household's allergen codes for an Open Food Facts product: the list a hit
    states itself, else its OFF tags mapped. The one reading a scan of a barcode and
    a food's stored fallback share, so both give the same list."""
    allergens = hit.get("allergens")
    if isinstance(allergens, list):
        return [str(a) for a in cast("list[object]", allergens)]
    return map_off_allergen_tags(hit.get("allergens_tags"))


def _count_from_serving_label(serving: str | None) -> float | None:
    if not serving or not _COUNT_SERVING_WORD.search(serving):
        return None
    match = _LEADING_NUMBER.match(js_trim(serving))
    return float(match.group(1)) if match else 1.0


def _grams_from_serving_label(serving: str | None) -> float | None:
    if not serving:
        return None
    match = _GRAMS_IN_LABEL.search(serving)
    if not match:
        return None
    grams = float(match.group(1))
    return grams if grams > 0 else None


def grams_per_each_from_off(hit: Mapping[str, Any]) -> float | None:
    """``gramsPerEachFromOff``: a count serving's grams per piece, else None."""
    unit = js_trim(str(hit.get("serving_quantity_unit") or "")).lower()
    raw = hit.get("serving_quantity")
    qty = (
        float(raw)
        if isinstance(raw, int | float)
        and not isinstance(raw, bool)
        and raw == raw
        and abs(raw) != float("inf")
        else None
    )
    serving = hit.get("serving")
    count = _count_from_serving_label(serving if isinstance(serving, str) else None)
    if count is None or not count > 0:
        return None
    if unit in ("g", "gr", "gram", "grams") and qty is not None and qty > 0:
        return math_round((qty / count) * 10) / 10
    if unit in _OFF_COUNT_UNITS and qty is not None and qty > 0 and qty >= 5:
        return math_round((qty / count) * 10) / 10
    labeled = _grams_from_serving_label(serving if isinstance(serving, str) else None)
    if labeled is None:
        return None
    return math_round((labeled / count) * 10) / 10


type BarcodeLookup = Callable[[str], Awaitable[Mapping[str, Any] | None]]


async def barcode_landing(
    store: FoodsStore,
    household_id: str,
    normalized: str,
    hit: Mapping[str, Any] | None,
    *,
    name_match: bool = True,
) -> tuple[Food, bool] | None:
    """The household food a barcode lands on, read and never written: the food the
    barcode names, else the food whose Open Food Facts id it is, else (with ``hit``,
    which is what a name comes from) the food of that name and brand. ``None`` when
    there is none, so the barcode makes a food. The flag says whether the barcode
    still has to be filed under the food found. ``find_or_create_food_by_barcode_from_hit``
    fills what this finds, and a caller that must hold the food first
    (``file_scanned_product``) reads it here."""
    existing_id = await store.get_barcode_food_id(household_id, normalized)
    if existing_id:
        existing = await get_food(store, household_id, existing_id)
        if existing is not None and not existing.archived_at:
            return existing, False
    by_off_row = await store.get_by_off_source_id(household_id, normalized)
    if by_off_row is not None:
        return food_from_row(by_off_row), True
    if hit is None:
        return None
    name = str(hit.get("name") or "")
    brand = hit.get("brand")
    branded_own_row = name_match is False and normalize_brand(brand) is not None
    by_name = (
        await find_food_by_name_and_brand(store, household_id, "food", name, brand)
        if branded_own_row
        else await _existing_by_name_or_alias(
            store, household_id, "food", normalize_food_name(name)
        )
    )
    return None if by_name is None else (by_name, True)


async def find_or_create_food_by_barcode_from_hit(
    store: FoodsStore,
    household_id: str,
    normalized: str,
    hit: Mapping[str, Any],
    *,
    name_match: bool = True,
    filled: list[str] | None = None,
) -> tuple[Food, bool]:
    """``findOrCreateFoodByBarcodeFromHit``: the household's food for this barcode,
    its OFF id, or its name (and brand, for a branded product of its own), else a
    new food from the hit. Returns the food and whether it was created. ``filled``
    collects the id of a food it filled from the hit (``apply_hit_quality``)."""
    landed = await barcode_landing(
        store, household_id, normalized, hit, name_match=name_match
    )
    if landed is not None:
        found, to_file = landed
        if to_file:
            await file_barcode(store, household_id, normalized, found.id)
        return await apply_hit_quality(store, found, hit, filled), False
    name = str(hit.get("name") or "")
    brand = hit.get("brand")
    created = await insert_food(
        store,
        new_food(
            household_id,
            "food",
            name,
            brand=brand,
            **catalog_nutrition_from_off(hit),
            off_nutrient_levels=filter_off_nutrient_levels(hit.get("nutrient_levels")),
            grams_per_each=grams_per_each_from_off(hit),
            serving=serving_from_off(hit),
            nutrition_basis=hit.get("nutrition_basis")
            if hit.get("per_100") is not None
            else None,
            nutrition_source="openfoodfacts",
            allergens=allergens_of_hit(hit),
            off_source_id=normalized,
            off_quality=food_quality_from_hit(hit),
        ),
    )
    await store.set_barcode(household_id, normalized, created.id)
    return created, True


class BarcodeAnswer:
    """The one lookup a write that plans its locks from a barcode makes: the plan reads
    which food the barcode lands on (``landing``, read and never written), and the fill
    that follows reads the same answer (``asked``), so a barcode is looked up once.

    A barcode that lands on no food makes a row nobody else can hold, so the plan takes
    nothing for it. A lookup that fails while planning is left to the fill, which
    refuses it in its own words; that is harmless, as a read of the local copy of Open
    Food Facts waits for no lock."""

    def __init__(self, normalized: str, look: BarcodeLookup) -> None:
        self.normalized = normalized
        self._look = look
        self._looked: list[Mapping[str, Any] | None] = []

    async def asked(self, code: str) -> Mapping[str, Any] | None:
        return self._looked[0] if self._looked else await self._look(code)

    async def landing(self, store: FoodsStore, household_id: str) -> Food | None:
        landed = await barcode_landing(store, household_id, self.normalized, None)
        if landed is None:
            if not self._looked:
                # A lookup that fails is the fill's to refuse, in its own words.
                with suppress(Exception):
                    self._looked.append(await self._look(self.normalized))
            if self._looked and self._looked[0] is not None:
                landed = await barcode_landing(
                    store, household_id, self.normalized, self._looked[0]
                )
        return None if landed is None else landed[0]


def barcode_answer(barcode: str, lookup: BarcodeLookup | None) -> BarcodeAnswer | None:
    """The one lookup of a barcode (``BarcodeAnswer``), or ``None`` for text that is no
    barcode (the fill refuses it)."""

    async def default_lookup(code: str) -> Mapping[str, Any] | None:
        return await food_source.lookup_barcode(code)

    normalized = food_source.normalize_barcode(barcode)
    return BarcodeAnswer(normalized, lookup or default_lookup) if normalized else None


async def barcode_numbers_locks(
    store: FoodsStore, household_id: str, answer: BarcodeAnswer
) -> dict[str, FoodLock]:
    """Step 0 for a write that fills a food from a barcode and then checks its numbers:
    the food the barcode lands on, with what the check takes of it (``numbers_locks``),
    so the fill never writes a product before the check takes its plain food, which sorts
    above it. Nothing when the barcode lands on no food."""
    landed = await answer.landing(store, household_id)
    return (
        {} if landed is None else await numbers_locks(store, household_id, [landed.id])
    )


async def find_or_create_food_by_barcode(
    store: FoodsStore,
    household_id: str,
    barcode: str,
    lookup: BarcodeLookup | None = None,
    *,
    filled: list[str] | None = None,
    checking_numbers: bool = False,
) -> Food:
    """``findOrCreateFoodByBarcode``: a known barcode's food (filling its OFF
    quality once when it has none), else the food the OFF hit makes. ``filled``
    collects the id of a food whose nutrition Open Food Facts filled: the recipes
    that read it follow once the caller's write has committed.

    ``checking_numbers`` is for a write that then checks the food's numbers
    (``require_numbers``): every food the fill and the check take is locked first, in
    one step by id (``barcode_numbers_locks``), before the fill writes a row."""

    async def default_lookup(code: str) -> Mapping[str, Any] | None:
        return await food_source.lookup_barcode(code)

    look = lookup or default_lookup
    normalized = food_source.normalize_barcode(barcode)
    if not normalized:
        raise FoodsInputError("Enter a valid barcode.")
    if checking_numbers:
        answer = BarcodeAnswer(normalized, look)
        await lock_foods_until_stable(
            store,
            household_id,
            lambda: barcode_numbers_locks(store, household_id, answer),
        )
        look = answer.asked
    existing_id = await store.get_barcode_food_id(household_id, normalized)
    if existing_id:
        existing = await get_food(store, household_id, existing_id)
        if existing is not None and not existing.archived_at:
            return await _refresh_known_barcode(
                store, existing, normalized, look, filled
            )
    try:
        hit = await look(normalized)
    except Exception as err:
        raise FoodsInputError(food_source.lookup_failure_text(err)) from err
    if hit is None:
        raise FoodsInputError("Unknown barcode.")
    food, _created = await find_or_create_food_by_barcode_from_hit(
        store, household_id, normalized, hit, filled=filled
    )
    return food


async def file_scanned_product(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    barcode: str,
    notify: Notify | None = None,
    lookup: BarcodeLookup | None = None,
    macros: MacroFields | None = None,
) -> tuple[Food, bool, str | None]:
    """Files the product a barcode names under a plain food, filling it from Open Food
    Facts first (``find_or_create_food_by_barcode``, ``add_product``): returns the
    product, whether it became the food's usual, and the plain food it was filed under
    before.

    Every food the fill and the filing write is locked first, in one step by id and
    read again once held (``lock_foods_until_stable``), before the fill writes a row:
    the product the barcode lands on (``barcode_landing``), the plain food it is filed
    under, the food it goes under, and the plain foods whose fallback the filing
    refreshes with their products (``filing_locks``). A fill that wrote the product
    first and the filing then took its plain food would take a food with a lower id
    after one with a higher, and deadlock with an edit of that product, which takes
    them in order. A barcode that lands on no food makes a row nobody else can hold,
    so only the foods that exist are taken. Nothing is downloaded: the lookup reads the
    local copy of Open Food Facts (``BarcodeAnswer`` says what is looked up once)."""
    normalized = food_source.normalize_barcode(barcode)
    if not normalized:
        raise FoodsInputError("Enter a valid barcode.")

    async def default_lookup(code: str) -> Mapping[str, Any] | None:
        return await food_source.lookup_barcode(code)

    answer = BarcodeAnswer(normalized, lookup or default_lookup)

    async def plan() -> dict[str, FoodLock]:
        landed = await answer.landing(store, household_id)
        if landed is None:
            locks: dict[str, FoodLock] = {food_id: "no key update"}
            return await with_plain_foods(store, household_id, locks)
        return await filing_locks(
            store, household_id, landed.id, food_id, "no key update"
        )

    await lock_foods_until_stable(store, household_id, plan)
    picked = await find_or_create_food_by_barcode(
        store, household_id, barcode, answer.asked
    )
    product, made_usual = await add_product(
        store, household_id, food_id, picked.id, notify, macros
    )
    return product, made_usual, picked.generic_food_id


async def _refresh_known_barcode(
    store: FoodsStore,
    existing: Food,
    normalized: str,
    look: BarcodeLookup,
    filled: list[str] | None = None,
) -> Food:
    """A food made before the serving and basis columns asks OFF once."""
    needs_fill = (
        existing.off_nutrient_levels is None
        or existing.saturated_fat_g is None
        or (existing.nutrition_basis is None and basis_adoptable(existing))
    )
    if existing.off_quality is not None and not needs_fill:
        return existing
    try:
        hit = await look(normalized)
        if hit is not None:
            return await apply_hit_quality(store, existing, hit, filled)
        return existing
    except Exception:
        return await get_food(store, existing.household_id, existing.id) or existing


# ---------------------------------------------------------------------------
# Restock stamps (``markUsualRestocked``)

_CALENDAR_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\Z", re.ASCII)


def _calendar_day(raw: str) -> str | None:
    text = js_trim(raw)
    match = _CALENDAR_DAY.match(text) if text.isascii() else None
    if match is None:
        return None
    try:
        date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None
    return text


async def mark_usual_restocked(
    store: FoodsStore, household_id: str, food_id: str, on: str
) -> Food | None:
    """``markUsualRestocked``: stamps the plain food's last restock day, which
    only moves forward. None when the food is gone."""
    day = _calendar_day(on)
    if day is None:
        raise FoodsInputError("Enter the date as YYYY-MM-DD.")
    food = await get_food(store, household_id, food_id)
    if food is None or food.archived_at:
        return None
    plain_id = food.generic_food_id or food.id
    # The plain food, locked before it is read again (step 0 of the lock order):
    # the whole row written back is never one a merge or an edit changed meanwhile.
    await store.lock_foods(household_id, {plain_id: "no key update"})
    plain = await get_food(store, household_id, plain_id)
    if plain is None or plain.archived_at:
        return None
    if plain.last_restocked_on is not None and plain.last_restocked_on >= day:
        return plain
    return await save_food(store, replace(plain, last_restocked_on=day))


# ---------------------------------------------------------------------------
# Possible duplicates (``duplicatePairs``, ``possibleDuplicates``)


def duplicate_brand_key(brand: str | None) -> str | None:
    return js_trim(brand) if brand and js_trim(brand) else None


def ledger_default_unit(food: Food) -> str:
    return js_trim(food.default_unit) or "g"


_DUPLICATE_NUTRITION_LABELS = {
    "calories": "calories",
    "protein_g": "protein",
    "carbs_g": "carbs",
    "fat_g": "fat",
    "fiber_g": "fiber",
    "sugar_g": "sugar",
    "alcohol_g": "alcohol",
    "caffeine_mg": "caffeine",
}


def _nutrient_text(value: float | None) -> str:
    return "unknown" if value is None else number_to_string(value)


def _basis_words(food: Food) -> str:
    return "100 ml" if basis_of(food) == "100ml" else "100 g"


def nutrition_block_conflict(keep: Food, drop: Food) -> str | None:
    if not has_any_nutrient(keep) or not has_any_nutrient(drop):
        return None
    if basis_of(keep) != basis_of(drop):
        return (
            f"nutrition basis differs: per {_basis_words(keep)} vs per "
            f"{_basis_words(drop)}"
        )
    for key in NUTRITION_BLOCK_KEYS:
        a, b = getattr(keep, key), getattr(drop, key)
        if a != b:
            label = _DUPLICATE_NUTRITION_LABELS.get(key, key)
            return f"{label} differ: {_nutrient_text(a)} vs {_nutrient_text(b)}"
    return None


@dataclass(frozen=True, slots=True)
class DuplicateMerge:
    keep_id: str
    drop_id: str


def duplicate_group_sort_key(group: tuple[str, str, str, str | None]) -> Any:
    household, kind, loose, brand = group
    return (
        sort_key(household),
        sort_key(kind),
        sort_key(loose),
        0 if brand is None else 1,
        sort_key(brand or ""),
    )


def duplicate_survivor_order(
    rows: Iterable[Food], refs: Mapping[str, int]
) -> list[Food]:
    """The foods of one duplicate group, the one an automatic merge keeps first: an
    ordinary food before a quick-logged one whatever the references say (a quick log's
    numbers are per serving, so the other food must not lose its own to them), then
    the one with more references, the older, the lower id."""
    return sorted(
        rows,
        key=lambda r: (
            r.quick_logged,
            -refs.get(r.id, 0),
            sort_key(r.created_at),
            sort_key(r.id),
        ),
    )


def duplicate_merges(
    foods: Sequence[Food],
    ref_counts: Mapping[str, int],
    aliases: Mapping[str, Sequence[str]],
    *,
    plurals: bool = False,
) -> list[DuplicateMerge]:
    """The merges the duplicate job would make (``duplicatePairs(...).merges``)."""
    group_key = plural_free_food_key if plurals else loose_food_key
    alias_owner: dict[str, str] = {}
    for food_id, texts in aliases.items():
        for raw in texts:
            norm = normalize_food_name(raw)
            if norm:
                alias_owner[norm] = food_id
    planned: dict[str, str] = {}
    live = [row for row in foods if row.archived_at is None]
    live_plain = [row for row in live if row.generic_food_id is None]

    def has_products(food_id: str) -> bool:
        return any(row.generic_food_id == food_id for row in live)

    by_key: dict[tuple[str, str, str, str | None], list[Food]] = {}
    for row in live_plain:
        loose = group_key(row.name)
        if not loose:
            continue
        key = (row.household_id, row.kind, loose, duplicate_brand_key(row.brand))
        by_key.setdefault(key, []).append(row)
    groups = sorted(
        ((k, rows) for k, rows in by_key.items() if len(rows) >= 2),
        key=lambda item: duplicate_group_sort_key(item[0]),
    )
    merges: list[DuplicateMerge] = []
    for _, rows in groups:
        ordered = duplicate_survivor_order(rows, ref_counts)
        keep_original = ordered[0]
        state = copy_food(keep_original)
        accepted: list[str] = []
        for drop in ordered[1:]:
            if state.id == drop.id or family_of(state) == family_of(drop):
                continue
            if state.kind != drop.kind:
                continue
            if any(has_products(i) for i in [state.id, *accepted]) and has_products(
                drop.id
            ):
                continue
            if state.usual_product_id is not None and drop.usual_product_id is not None:
                continue
            drop_norm = normalize_food_name(drop.name)
            owner = alias_owner.get(drop_norm)
            if owner is None:
                owner = planned.get(f"{drop.household_id}\0{drop_norm}")
            if owner is not None and owner not in {
                keep_original.id,
                drop.id,
                *accepted,
            }:
                continue
            if (
                state.grams_per_each is not None
                and drop.grams_per_each is not None
                and state.grams_per_each != drop.grams_per_each
            ):
                continue
            if (
                state.grams_per_ml is not None
                and drop.grams_per_ml is not None
                and state.grams_per_ml != drop.grams_per_ml
            ):
                continue
            if ledger_default_unit(state) != ledger_default_unit(drop):
                continue
            if nutrition_block_conflict(state, drop):
                continue
            fields = merged_food_fields(state, drop)
            generic = state.generic_food_id or drop.generic_food_id
            state = replace(
                state,
                **fields,
                usual_product_id=state.usual_product_id or drop.usual_product_id,
                generic_food_id=generic,
            )
            if generic:
                state.usual_added_at = None
            merges.append(DuplicateMerge(keep_original.id, drop.id))
            accepted.append(drop.id)
            if (
                drop_norm
                and drop_norm != keep_original.normalized_name
                and drop_norm not in alias_owner
            ):
                planned.setdefault(
                    f"{drop.household_id}\0{drop_norm}", keep_original.id
                )
    return merges


def duplicates_need_ref_counts(foods: Sequence[Food]) -> bool:
    sizes: dict[tuple[str, str, str, str | None], int] = {}
    for row in foods:
        if row.archived_at is not None or row.generic_food_id is not None:
            continue
        loose = loose_food_key(row.name)
        if not loose:
            continue
        key = (row.household_id, row.kind, loose, duplicate_brand_key(row.brand))
        sizes[key] = sizes.get(key, 0) + 1
        if sizes[key] >= 2:
            return True
    return False


def _pair_key(a: str, b: str) -> str:
    return f"{a}\0{b}" if a < b else f"{b}\0{a}"


def _job_merged_pair_keys(
    foods: Sequence[Food],
    ref_counts: Mapping[str, int],
    aliases: Mapping[str, Sequence[str]],
) -> set[str]:
    merges = duplicate_merges(foods, ref_counts, aliases)
    parent: dict[str, str] = {}

    def find(i: str) -> str:
        p = parent.get(i, i)
        if p != i:
            p = find(p)
            parent[i] = p
        return p

    for m in merges:
        ra, rb = find(m.keep_id), find(m.drop_id)
        if ra != rb:
            parent[rb] = ra
    clusters: dict[str, list[str]] = {}
    for m in merges:
        for i in (m.keep_id, m.drop_id):
            ids = clusters.setdefault(find(i), [])
            if i not in ids:
                ids.append(i)
    keys: set[str] = set()
    for ids in clusters.values():
        for i, a in enumerate(ids):
            for b in ids[i + 1 :]:
                keys.add(_pair_key(a, b))
    return keys


PossibleDuplicateRule = Literal["same_words", "contains_words"]


@dataclass(frozen=True, slots=True)
class PossibleDuplicate:
    subject: Food
    related: Food
    rule: PossibleDuplicateRule


def _pair_rule(a: Food, b: Food, set_a: set[str], set_b: set[str]) -> str | None:
    if len(set_a) == len(set_b) and set_a:
        return "same_words" if set_a == set_b else None
    large_food = a if len(set_a) > len(set_b) else b
    small, large = (set_a, set_b) if len(set_a) < len(set_b) else (set_b, set_a)
    if not (len(small) < len(large) and small <= large):
        return None
    if duplicate_brand_key(large_food.brand) is not None:
        return None
    return "contains_words"


def possible_duplicates(
    foods: Sequence[Food],
    aliases: Mapping[str, Sequence[str]],
    barcoded_ids: set[str],
    dismissed: set[str],
    ref_counts: Mapping[str, int] | None = None,
) -> list[PossibleDuplicate]:
    job_merged = _job_merged_pair_keys(foods, ref_counts or {}, aliases)
    ordered_tokens = {
        row.id: dict.fromkeys(food_name_tokens(row.name))
        for row in foods
        if row.archived_at is None
    }
    tokens = {food_id: set(words) for food_id, words in ordered_tokens.items()}
    candidates = [
        row
        for row in foods
        if row.archived_at is None
        and row.generic_food_id is None
        and row.id not in barcoded_ids
        and not row.off_source_id
        # A quick log is one serving, not a thing the household keeps twice: it is in
        # no pair, whichever rule makes the pairs, and is back in them when its mark
        # goes.
        and not row.quick_logged
        and tokens.get(row.id)
    ]
    buckets: dict[tuple[str, str, str], list[Food]] = {}
    for food in candidates:
        for token in tokens[food.id]:
            buckets.setdefault((food.household_id, food.kind, token), []).append(food)
    seen: set[str] = set()
    pairs: list[PossibleDuplicate] = []
    for b in candidates:
        b_tokens = tokens[b.id]
        rarest: str | None = None
        rarest_size = float("inf")
        # A Set iterates in insertion order: the name's token order.
        for token in ordered_tokens[b.id]:
            size = len(buckets.get((b.household_id, b.kind, token), []))
            if size < rarest_size:
                rarest_size, rarest = size, token
        if rarest is None:
            continue
        for a in buckets.get((b.household_id, b.kind, rarest), []):
            if a.id == b.id or a.kind != b.kind or a.household_id != b.household_id:
                continue
            a_tokens = tokens[a.id]
            if not b_tokens <= a_tokens:
                continue
            rule = _pair_rule(a, b, a_tokens, b_tokens)
            if rule is None:
                continue
            ba, bb = duplicate_brand_key(a.brand), duplicate_brand_key(b.brand)
            if ba is not None and bb is not None and ba != bb:
                continue
            subject, related = (a, b) if a.id < b.id else (b, a)
            key = _pair_key(subject.id, related.id)
            if key in seen or key in job_merged:
                continue
            dkey = lookup_dismissal_key(
                "food.possible_duplicate", "food", subject.id, related.id, pair=True
            )
            if key_string(dkey) in dismissed:
                continue
            seen.add(key)
            pairs.append(PossibleDuplicate(subject, related, rule))  # type: ignore[arg-type]

    def order(p: PossibleDuplicate, q: PossibleDuplicate) -> int:
        for x, y in (
            (p.subject.name, q.subject.name),
            (p.related.name, q.related.name),
            (p.subject.id, q.subject.id),
            (p.related.id, q.related.id),
        ):
            c = locale_compare(x, y)
            if c:
                return c
        return 0

    return sorted(pairs, key=cmp_to_key(order))


def possible_duplicate_wire(pair: PossibleDuplicate) -> dict[str, Any]:
    """``noticeToWire`` of a ``food.possible_duplicate`` notice."""
    name = food_display_name(pair.subject)
    related = food_display_name(pair.related)
    return {
        "code": "food.possible_duplicate",
        "severity": "info",
        "subject": {"kind": "food", "id": pair.subject.id, "recipe_id": None},
        "related": [{"kind": "food", "id": pair.related.id, "name": related}],
        "message": f"{name} may be the same as {related}",
        "action": {"label": "Review"},
        "title": name,
        "detail": f"may be the same as {related}",
        "group_key": "household",
        "group_label": "Household",
        "dot_tone": "dim",
        "detail_tone": None,
        "can_dismiss": True,
        "dismiss_label": "Keep separate",
        "dismiss": {
            "code": "food.possible_duplicate",
            "subject_kind": "food",
            "subject_id": pair.subject.id,
            "related_id": pair.related.id,
        },
    }


def notice_id_tags(notice: Mapping[str, Any]) -> str:
    """``noticeIdTags`` for a food notice."""
    seen: set[str] = set()
    tags: list[str] = []

    def add(value: str, label: str) -> None:
        if value in seen:
            return
        seen.add(value)
        tags.append(id_tag(value, label))

    dismiss = notice.get("dismiss")
    if dismiss:
        tags.append(
            f" [code: {dismiss['code']}] [subject_kind: {dismiss['subject_kind']}]"
        )
        add(dismiss["subject_id"], "subject_id")
        if dismiss.get("related_id"):
            add(dismiss["related_id"], "related_id")
    else:
        add(notice["subject"]["id"], _KIND_INPUT.get(notice["subject"]["kind"], "id"))
    if notice["subject"].get("recipe_id"):
        add(notice["subject"]["recipe_id"], "recipe_id")
    for rel in notice["related"]:
        add(rel["id"], _KIND_INPUT.get(rel["kind"], "id"))
    return "".join(tags)


_KIND_INPUT = {
    "food": "food_id",
    "recipe": "recipe_id",
    "recipe_ingredient": "ingredient_id",
    "fridge_item": "id",
    "grocery_line": "id",
    "member": "user_id",
}


def id_tag(value: str, param: str = "id") -> str:
    return f" [{param}: {value}]"


async def food_duplicate_notices(
    store: FoodsStore, household_id: str, food_id: str, dismissed: set[str]
) -> list[dict[str, Any]]:
    """The open ``food.possible_duplicate`` notices with the food on either side."""
    listed = await list_foods(store, household_id)
    aliases = await store.list_all_aliases(household_id)
    barcoded = await store.list_barcoded_food_ids(household_id)
    refs = (
        await store.count_food_refs(household_id)
        if duplicates_need_ref_counts(listed)
        else {}
    )
    return [
        possible_duplicate_wire(p)
        for p in possible_duplicates(listed, aliases, barcoded, dismissed, refs)
        if food_id in (p.subject.id, p.related.id)
    ]


async def open_possible_duplicates(
    store: FoodsStore, household_id: str
) -> list[PossibleDuplicate]:
    """Every possible-duplicate pair of the catalog, dismissed ones included
    (``noticesFor`` with ``includeDismissed``); found once per read-only scope."""
    memo = _duplicates.get()
    if memo is not None and household_id in memo:
        return list(memo[household_id])
    listed = await list_foods(store, household_id)
    aliases = await store.list_all_aliases(household_id)
    barcoded = await store.list_barcoded_food_ids(household_id)
    refs = (
        await store.count_food_refs(household_id)
        if duplicates_need_ref_counts(listed)
        else {}
    )
    found = possible_duplicates(listed, aliases, barcoded, set(), refs)
    if memo is not None:
        memo[household_id] = found
        return list(found)
    return found


# ---------------------------------------------------------------------------
# What the tools and routes send


def n(value: float | int | None) -> float | int | None:
    """A number as JSON.stringify writes it: a whole double has no ``.0``."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 2**53:
        return int(value)
    return value


def food_payload(
    food: Food,
    aliases: Sequence[str],
    barcodes: Sequence[str],
    numbers: Food | None = None,
) -> dict[str, Any]:
    """A food's record. The nutrition fields (the eight nutrients and their source)
    are those of ``numbers`` when it is given (``shown_food``), the food's own
    otherwise. The rest is the food's."""
    nutrition = numbers or food
    return {
        "id": food.id,
        "kind": food.kind,
        "name": food.name,
        "brand": food.brand,
        "default_unit": food.default_unit,
        "grams_per_each": n(food.grams_per_each),
        "grams_per_ml": n(food.grams_per_ml),
        "calories": n(nutrition.calories),
        "protein_g": n(nutrition.protein_g),
        "carbs_g": n(nutrition.carbs_g),
        "fat_g": n(nutrition.fat_g),
        "fiber_g": n(nutrition.fiber_g),
        "sugar_g": n(nutrition.sugar_g),
        "alcohol_g": n(nutrition.alcohol_g),
        "caffeine_mg": n(nutrition.caffeine_mg),
        "nutrition_source": nutrition.nutrition_source,
        "allergens": list(food.allergens),
        "aliases": list(aliases),
        "barcodes": list(barcodes),
        "archived": food.archived_at is not None,
        "generic_food_id": food.generic_food_id,
        "usual_product_id": food.usual_product_id,
        "usual_store_id": food.usual_store_id,
        "usual_amount": n(food.usual_amount.amount) if food.usual_amount else None,
        "usual_unit": food.usual_amount.unit if food.usual_amount else None,
    }


async def effective_of(
    store: FoodsStore, household_id: str, food: Food
) -> EffectiveFood:
    """One food's effective food as it stands, read with only the rows it links to
    (its usual product and its fallback product), never the whole catalog."""
    linked = {
        i
        for i in (food.usual_product_id, food.fallback_product_id)
        if i and i != food.id
    }
    catalog = {food.id: food, **(await foods_by_ids(store, household_id, linked))}
    return effective_food(food, catalog)


async def food_payload_of(
    store: FoodsStore, household_id: str, food: Food
) -> dict[str, Any]:
    """A food's record with its resolved numbers (``food_payload``)."""
    aliases = await store.list_aliases(household_id, food.id)
    barcodes = await store.list_barcodes(household_id, food.id)
    resolved = await effective_of(store, household_id, food)
    return food_payload(food, aliases, barcodes, shown_food(food, resolved))


def food_reference_tags(payload: Mapping[str, Any]) -> str:
    out = ""
    if payload["generic_food_id"]:
        out += id_tag(payload["generic_food_id"], "generic_food_id")
    if payload["usual_store_id"]:
        out += id_tag(payload["usual_store_id"], "store_id")
    if payload["usual_product_id"]:
        out += f"\nUsual product{id_tag(payload['usual_product_id'], 'food_id')}"
    return out


def quality_payload(q: FoodQuality | None) -> dict[str, Any] | None:
    if q is None:
        return None
    return {
        "nutriscore_grade": q.nutriscore_grade,
        "nova_group": q.nova_group,
        "ecoscore_grade": q.ecoscore_grade,
        "additives": None
        if q.additives is None
        else [{"tag": a.tag, "risk": a.risk} for a in q.additives],
        "allergens_tags": q.allergens_tags,
        "traces_tags": q.traces_tags,
        "ingredients_analysis_tags": q.ingredients_analysis_tags,
        "labels_tags": q.labels_tags,
        "fetched_at": q.fetched_at,
    }


def effective_payload(eff: EffectiveFood) -> dict[str, Any]:
    f = eff.food
    return {
        "calories": n(f.calories),
        "protein_g": n(f.protein_g),
        "carbs_g": n(f.carbs_g),
        "fat_g": n(f.fat_g),
        "fiber_g": n(f.fiber_g),
        "sugar_g": n(f.sugar_g),
        "alcohol_g": n(f.alcohol_g),
        "caffeine_mg": n(f.caffeine_mg),
        "nutrition_source": f.nutrition_source,
        "grams_per_each": n(f.grams_per_each),
        "grams_per_ml": n(f.grams_per_ml),
        "allergens": list(f.allergens),
        "product": None
        if eff.product is None
        else {
            "id": eff.product.id,
            "name": eff.product.name,
            "brand": eff.product.brand,
        },
        "usual_store_id": f.usual_store_id,
        "usual_amount": n(f.usual_amount.amount) if f.usual_amount else None,
        "usual_unit": f.usual_amount.unit if f.usual_amount else None,
    }


def family_products(food: Food, catalog: Sequence[Food]) -> list[dict[str, Any]]:
    family = family_of(food)
    plain = food
    if food.generic_food_id:
        plain = next((r for r in catalog if r.id == food.generic_food_id), food)
    usual_id = plain.usual_product_id
    return [
        {"id": r.id, "name": r.name, "brand": r.brand, "usual": r.id == usual_id}
        for r in catalog
        if not r.archived_at and r.generic_food_id == family
    ]


PER_SERVING_TEXT = "Its numbers are per serving, not per 100 g."


def get_food_text(payload: Mapping[str, Any], *, per_serving: bool = False) -> str:
    """The ``get_food`` text; ``per_serving`` adds the line that says the numbers are one
    serving's (a quick-logged food whose own numbers are in use)."""
    stores = list(
        dict.fromkeys(
            i
            for i in (payload["usual_store_id"], payload["effective"]["usual_store_id"])
            if i is not None
        )
    )
    head = f"{payload['name']}{id_tag(payload['id'], 'food_id')}"
    if payload["generic_food_id"]:
        head += id_tag(payload["generic_food_id"], "generic_food_id")
    head += "".join(id_tag(i, "store_id") for i in stores)
    lines = [head]
    if per_serving:
        lines.append(PER_SERVING_TEXT)
    if payload["products"]:
        lines.append(
            "Products: "
            + ", ".join(
                f"{p['name']}{' (usual)' if p['usual'] else ''}{id_tag(p['id'], 'food_id')}"
                for p in payload["products"]
            )
        )
    lines.extend(f"{x['message']}{notice_id_tags(x)}" for x in payload["notices"])
    return "\n".join(lines)


async def get_food_payload(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    dismissed: set[str],
    weights: Mapping[str, float],
) -> dict[str, Any]:
    """``get_food``'s answer; ``score`` and ``score_label`` are the food's badge for
    ``weights`` (``food_badge``)."""
    payload, _ = await get_food_read(store, household_id, food_id, dismissed, weights)
    return payload


async def get_food_read(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    dismissed: set[str],
    weights: Mapping[str, float],
) -> tuple[dict[str, Any], bool]:
    """``get_food_payload`` and whether the food's numbers are per serving (a
    quick-logged food whose own numbers are in use), which only the text says."""
    food = await find_food_by_id(store, household_id, food_id)
    aliases = await store.list_aliases(household_id, food.id)
    barcodes = await store.list_barcodes(household_id, food.id)
    listed = await list_foods(store, household_id)
    effective = await effective_foods_by_ids(store, household_id, [food.id])
    catalog = {row.id: row for row in listed}
    eff = effective.get(food.id) or effective_food(food, catalog)
    notices = await food_duplicate_notices(store, household_id, food.id, dismissed)
    score, score_label = food_badge(food, catalog, weights)
    payload = {
        **food_payload(food, aliases, barcodes, shown_food(food, eff)),
        "products": family_products(food, listed),
        "effective": effective_payload(eff),
        "quality": quality_payload(food.off_quality),
        "notices": notices,
        "score": score,
        "score_label": score_label,
    }
    return payload, eff.food.quick_logged


def format_search_hit(hit: Mapping[str, Any]) -> str:
    bits = [str(hit["name"])]
    if hit.get("brand"):
        bits.append(str(hit["brand"]))
    if hit.get("barcode"):
        bits.append(str(hit["barcode"]))
    if hit.get("calories") is not None:
        per_serving = (
            hit.get("source") == "household" and hit.get("serving") == PER_SERVING_LINE
        )
        bits.append(
            f"{js(hit['calories'])} kcal{' per serving' if per_serving else ''}"
        )
    if hit.get("generic_food_name"):
        tag = (
            id_tag(hit["generic_food_id"], "food_id")
            if hit.get("generic_food_id")
            else ""
        )
        bits.append(f"product of {hit['generic_food_name']}{tag}")
    bits.append(str(hit["source"]))
    return " · ".join(bits) + (
        id_tag(hit["food_id"], "food_id") if hit.get("food_id") else ""
    )


def similar_foods_wire(entries: Sequence[SimilarEntry]) -> list[dict[str, Any]]:
    return [
        {
            "name": e.name,
            "candidates": [
                {
                    "food_id": c.food.id,
                    "name": c.food.name,
                    "brand": c.food.brand,
                    "why": c.why,
                }
                for c in e.candidates
            ],
        }
        for e in entries
    ]


def similar_foods_text(entries: Sequence[SimilarEntry]) -> str:
    parts = [
        f'"{e.name}" → '
        + ", ".join(
            f"{c.food.name}{id_tag(c.food.id, 'food_id')}" for c in e.candidates
        )
        for e in entries
    ]
    return (
        f"Nothing saved. Did you mean: {'; '.join(parts)}? Ask the person, then call "
        "again with that food_id, or with new_food: true if it is a new food."
    )


UPSERT_SIMILAR_PAYLOAD_KEYS = (
    "id",
    "kind",
    "name",
    "brand",
    "default_unit",
    "grams_per_each",
    "grams_per_ml",
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
    "nutrition_source",
    "allergens",
    "aliases",
    "barcodes",
    "archived",
    "generic_food_id",
    "usual_product_id",
    "usual_store_id",
    "usual_amount",
    "usual_unit",
)


# ---------------------------------------------------------------------------
# convert_quantity


async def _conversion_factors(
    store: FoodsStore, household_id: str, food_id: str
) -> tuple[str, ResolvedFactors]:
    """The food's name and the factors it converts with: a product with its plain
    food's (but not the weight per piece of one read by the serving), a plain food as
    ``effective_food`` reads them (the fallback its numbers come from first, so a
    conversion and a logged meal agree), under the food's own id and name."""
    food = await find_food_by_id(store, household_id, food_id)
    catalog = {row.id: row for row in await list_foods(store, household_id)}
    if food.generic_food_id:
        plain = catalog.get(food.generic_food_id)
        if plain is None:
            return food.name, conversion_factors(food, None)
        if effective_food(plain, catalog).food.quick_logged:
            # A piece of the plain food is one serving, of no known weight, so only the
            # product's own weight per piece counts, and the product is what lacks one.
            return food.name, conversion_factors(
                replace(plain, grams_per_each=None), food
            )
        return plain.name, conversion_factors(plain, food)
    nf = resolve_product(food, catalog)
    factors = resolved_factors(food, nf)
    if numbers_are_per_serving(food, nf.source):
        # One serving's numbers: nothing converts between "each" and a weight, whatever
        # weight per piece the food holds, and the refusal says why.
        factors = replace(factors, per_serving=True)
    return food.name, factors


async def convert_quantity_payload(
    store: FoodsStore,
    household_id: str,
    amount: float,
    unit: str,
    to_unit: str,
    food_id: str | None,
) -> dict[str, Any]:
    source = {"amount": n(amount), "unit": js_trim(unit)}
    base: dict[str, Any] = {"from": source, "food_id": food_id, "factors_used": []}
    if amount != amount or abs(amount) == float("inf"):
        raise FoodsInputError("amount must be a number.")
    factors = ResolvedFactors()
    food_name = "This food"
    if food_id:
        food_name, factors = await _conversion_factors(store, household_id, food_id)
    from_unit = resolve_quantity_unit(unit)
    to = resolve_quantity_unit(to_unit)
    if (
        not food_id
        and from_unit is not None
        and to is not None
        and dimension_of(from_unit) != dimension_of(to)
    ):
        return {
            **base,
            "ok": False,
            "amount": None,
            "unit": None,
            "reason": "needs_food",
            "message": f"Converting {from_unit} to {to} depends on the food: pass food_id.",
        }
    result = convert_amount(amount, unit, to_unit, factors, food_name)
    if isinstance(result, Refused):
        return {
            **base,
            "ok": False,
            "amount": None,
            "unit": None,
            "reason": result.reason,
            "message": result.message,
        }
    used: dict[str, dict[str, Any]] = {}
    for step in result.steps:
        if step.kind == "table" or step.factor is None:
            continue
        used[step.kind] = {
            "factor": step.kind,
            "value": n(step.factor.value),
            "source": step.factor.source,
            "from_food_id": step.factor.food_id,
            "from_food_name": step.factor.food_name,
            "serving_label": step.factor.serving_label,
        }

    def describe(f: Mapping[str, Any]) -> str:
        what = (
            f"{js(f['value'])} g per ml"
            if f["factor"] == "grams_per_ml"
            else f"{js(f['value'])} g per item"
        )
        where = (
            f'{f["from_food_name"]}\'s serving "{f["serving_label"]}"'
            if f["serving_label"]
            else f["from_food_name"]
        )
        return f"{what} from {where}{id_tag(f['from_food_id'], 'food_id')}"

    factor_text = "; ".join(describe(f) for f in used.values())
    from_text = (
        f"{js(amount)} {resolve_quantity_unit(str(source['unit'])) or source['unit']}"
    )
    suffix = f" ({factor_text})" if factor_text else ""
    return {
        **base,
        "factors_used": list(used.values()),
        "ok": True,
        "amount": n(result.amount),
        "unit": result.unit,
        "reason": None,
        "message": f"{from_text} = {js(result.amount)} {result.unit}{suffix}.",
    }


# ---------------------------------------------------------------------------
# lookup_barcode's household answer


def _catalog_macro(value: float | None, unit: str) -> str:
    return "unknown" if value is None else f"{js(value)} {unit}"


def format_household_barcode_hit(
    food: Food, barcode: str, alcohol_line: str | None
) -> str:
    title = f"{food.name} ({food.brand})" if food.brand else food.name
    lines = [
        title,
        f"Serving: {PER_SERVING_LINE if food.quick_logged else '100 g'}",
        f"Calories: {_catalog_macro(food.calories, 'kcal')} · Protein: "
        f"{_catalog_macro(food.protein_g, 'g')} · Carbs: "
        f"{_catalog_macro(food.carbs_g, 'g')} · Fat: {_catalog_macro(food.fat_g, 'g')}",
        f"Fiber: {_catalog_macro(food.fiber_g, 'g')} · Sugar (total): "
        f"{_catalog_macro(food.sugar_g, 'g')}",
    ]
    if alcohol_line is not None and food.alcohol_g is not None:
        lines.append(f"Alcohol: {alcohol_line}")
    lines.append(f"Source: household catalog (barcode {barcode})")
    return "\n".join(lines)


async def household_barcode_hit(
    store: FoodsStore, household_id: str, barcode: str
) -> tuple[Food, str] | None:
    """The household food filed under a barcode, as it reads (its usual product's
    nutrition), with its id. lookup_barcode uses it while the copy is not ready."""
    food_id = await store.get_barcode_food_id(household_id, barcode)
    if not food_id:
        return None
    listed = await list_foods(store, household_id)
    catalog = {row.id: row for row in listed}
    row = await find_food_by_id(store, household_id, food_id)
    return effective_food(row, catalog).food, food_id


# ---------------------------------------------------------------------------
# Taking a food off the Usuals list (``removeUsual``)

_NO_USUAL_SCHEDULE: dict[str, Any] = {
    "restock_schedule": None,
    "restock_every_weeks": None,
    "restock_paused": False,
    "restock_when_low": False,
    "restock_low_level": None,
    "last_restocked_on": None,
}


class UsualChangedError(FoodsInputError):
    pass


def live_product_ids(listed: Sequence[Food], food_id: str) -> list[str]:
    return [r.id for r in listed if r.generic_food_id == food_id and not r.archived_at]


async def remove_usual(
    store: FoodsStore,
    household_id: str,
    food_id: str,
    expected_products: Sequence[str] | None = None,
) -> Food:
    """Every product comes off the food's list (which clears the usual product),
    the added-by-hand stamp goes, and the schedule resets. Safe to repeat.
    ``expected_products`` refuses the call when the products listed now differ.
    The food and every food linked to it are locked first (step 0 of the lock
    order), as its products' and usual links are rewritten."""

    async def plan() -> dict[str, FoodLock]:
        locks: dict[str, FoodLock] = dict.fromkeys(
            await store.linked_food_ids(household_id, food_id), "no key update"
        )
        locks[food_id] = "no key update"
        return locks

    await lock_foods_until_stable(store, household_id, plan)
    food = await require_live_food(store, household_id, food_id)
    listed = await list_foods(store, household_id)
    products = live_product_ids(listed, food.id)
    if expected_products is not None and sorted(products) != sorted(expected_products):
        raise UsualChangedError(
            f"{food.name} changed while it was being removed from Usuals: a product "
            "was filed under it or taken off it. Nothing was changed. Try again."
        )
    for product_id in products:
        product = await require_live_food(store, household_id, product_id)
        if product.generic_food_id != food.id:
            raise FoodsInputError("That product is not on this food's list.")
        await link_product(store, household_id, product_id, None)
    current = await require_live_food(store, household_id, food_id)
    if current.usual_added_at is not None:
        current = await save_food(store, replace(current, usual_added_at=None))
    current = await require_live_food(store, household_id, food_id)
    if current.generic_food_id:
        raise FoodsInputError("That food is a product of another food.")
    if all(getattr(current, k) == v for k, v in _NO_USUAL_SCHEDULE.items()):
        return current
    return await save_food(store, replace(current, **_NO_USUAL_SCHEDULE))


def same_but_updated_at(a: Food, b: Food) -> bool:
    return replace(a, updated_at="") == replace(b, updated_at="")


# ---------------------------------------------------------------------------
# The Usuals list with what is due (``usualsList``, ``restock.ts``)

WEEKDAY_NAMES = (
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
)
TICKED_COVERS_LOW_DAYS = 7


@dataclass(frozen=True, slots=True)
class StockRow:
    """A fridge item as the restock rules read it."""

    kind: str
    food_id: str | None
    amount: float
    unit: str


@dataclass(frozen=True, slots=True)
class ListLine:
    food_id: str | None
    checked: bool


def _parse_day(iso: str) -> int | None:
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", iso, re.ASCII)
    if not m:
        return None
    try:
        return date(int(m[1]), int(m[2]), int(m[3])).toordinal()
    except ValueError:
        # Date.UTC rolls an out-of-range day over; the stored days are valid ones.
        return None


def _days_between(start: str, end: str) -> int | None:
    a, b = _parse_day(start), _parse_day(end)
    return None if a is None or b is None else b - a


def _add_calendar_month(iso: str) -> str | None:
    day = _parse_day(iso)
    if day is None:
        return None
    d = date.fromordinal(day)
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return date(year, month, min(d.day, monthrange(year, month)[1])).isoformat()


def is_restock_day_on(today: str, weekday: int) -> bool:
    day = _parse_day(today)
    # toordinal 1 is a Monday; JS getUTCDay counts from Sunday.
    return day is not None and day % 7 == weekday


def _schedule_reason(label: str, since: int | None) -> str:
    if since is None:
        return f"{label}, not bought yet"
    return f"{label}, last bought {since} day{'' if since == 1 else 's'} ago"


def _schedule_due_reason(food: Food, today: str) -> str | None:
    last = food.last_restocked_on
    since = None if last is None else _days_between(last, today)
    if last is not None and since is None:
        return None
    schedule = food.restock_schedule
    if schedule == "weekly":
        return (
            _schedule_reason("weekly", since) if since is None or since >= 7 else None
        )
    if schedule == "every_n_weeks":
        weeks = food.restock_every_weeks
        if weeks is None or weeks < 1:
            return None
        label = f"every {weeks} week{'' if weeks == 1 else 's'}"
        return (
            _schedule_reason(label, since)
            if since is None or since >= 7 * weeks
            else None
        )
    if schedule == "monthly":
        if last is None:
            return _schedule_reason("monthly", None)
        nxt = _add_calendar_month(last)
        return (
            _schedule_reason("monthly", since)
            if nxt is not None and today >= nxt
            else None
        )
    return None


def _format_amount(amount: float) -> str:
    return number_to_string(math_round(amount * 100) / 100)


def convert_stock_amount(
    amount: float, from_unit: str, to_unit: str, factors: Factors
) -> float | None:
    """``convertStockAmount``: same unit, same dimension, then through grams."""
    if amount != amount or abs(amount) == float("inf"):
        return None
    source, to = js_trim(from_unit), js_trim(to_unit)
    if not source or not to:
        return None
    if source == to or source.lower() == to.lower():
        return math_round(amount * 10) / 10
    if not is_quantity_unit(source) or not is_quantity_unit(to):
        return None
    if dimension_of(source) == dimension_of(to):
        return convert_quantity(amount, source, to)
    grams = to_grams(amount, source, factors)
    return None if grams is None else from_grams(grams, to, factors)


def _low_reason(
    food: Food, stock: Sequence[StockRow], foods_by_id: Mapping[str, EffectiveFood]
) -> str | None:
    level = usual_low_level(food)
    if level is None:
        return None
    unit = food.usual_amount.unit if food.usual_amount else food.default_unit
    if not unit:
        return None
    total = 0.0
    plain = foods_by_id.get(food.id)
    per_serving = plain.food.quick_logged if plain is not None else food.quick_logged
    for item in stock:
        if item.kind not in ("food", "supply") or not item.food_id:
            continue
        row = foods_by_id.get(item.food_id)
        family = family_of(row.food) if row else item.food_id
        if family != food.id:
            continue
        r = row.food if row else None
        factors = Factors(
            grams_per_each=r.grams_per_each
            if r is not None and r.grams_per_each is not None
            else food.grams_per_each,
            grams_per_ml=r.grams_per_ml
            if r is not None and r.grams_per_ml is not None
            else food.grams_per_ml,
            per_serving=per_serving,
        )
        converted = convert_stock_amount(item.amount, item.unit, unit, factors)
        if converted is None:
            return None
        total += converted
    total = math_round(total * 1000) / 1000
    if not total < level:
        return None
    return f"{_format_amount(total)} left, below {_format_amount(level)}"


def _running_low_dismissed(food: Food, dismissed: set[str]) -> bool:
    key = DismissalKey(
        "grocery.running_low", "food", food.id, food.last_restocked_on or ""
    )
    return key_string(key) in dismissed


def usuals_list(
    listed: Sequence[Food],
    stock: Sequence[StockRow],
    stores: Mapping[str, str],
    lines: Sequence[ListLine],
    dismissed: set[str],
    today: str,
    restock_day: int,
) -> list[dict[str, Any]]:
    """Every usual with its products, schedule and low settings and whether it is
    due today and why; due ones first, then by name."""
    foods_by_id = effective_foods_from_listed(listed)
    family_by_id = {i: family_of(e.food) for i, e in foods_by_id.items()}
    open_families: set[str] = set()
    ticked: set[str] = set()
    for line in lines:
        if not line.food_id:
            continue
        family = family_by_id.get(line.food_id, line.food_id)
        (ticked if line.checked else open_families).add(family)
    product_rows = {r.food.id: r for r in usual_product_rows(listed)[0]}
    usuals = [
        foods_by_id[f.id]
        for f in listed
        if (
            (not f.generic_food_id and not f.archived_at)
            and (f.restock_schedule is not None or f.restock_when_low)
        )
        or f.id in product_rows
    ]
    restock_day_today = is_restock_day_on(today, restock_day)
    rows: list[dict[str, Any]] = []
    for eff in usuals:
        food = eff.food
        due: dict[str, str] | None = None
        if _parse_day(today) is not None and not (
            food.restock_paused or food.archived_at or food.generic_food_id
        ):
            reason = _schedule_due_reason(food, today) if restock_day_today else None
            if reason is not None:
                due = {"reason": reason, "trigger": "schedule"}
            elif food.restock_when_low:
                low = _low_reason(food, stock, foods_by_id)
                if low is not None:
                    due = {"reason": low, "trigger": "low"}
        trigger = due["trigger"] if due else "schedule"
        family = family_of(food)
        recent = food.last_restocked_on is None or (
            (since := _days_between(food.last_restocked_on, today)) is not None
            and since < TICKED_COVERS_LOW_DAYS
        )
        on_list = family in open_families or (
            trigger == "low" and family in ticked and recent
        )
        product_row = product_rows.get(food.id)
        rows.append(
            {
                "food_id": food.id,
                "name": food.name,
                "kind": "supply" if food.kind == "supply" else "food",
                "product_name": food_display_name_of(eff.product)
                if eff.product
                else None,
                "products": [
                    {
                        "food_id": p.id,
                        "name": food_display_name(p),
                        "is_usual": p.id == food.usual_product_id,
                    }
                    for p in (product_row.products if product_row else [])
                ],
                "store_id": food.usual_store_id,
                "store_name": stores.get(food.usual_store_id)
                if food.usual_store_id is not None
                else None,
                "amount": n(food.usual_amount.amount) if food.usual_amount else None,
                "unit": food.usual_amount.unit
                if food.usual_amount
                else food.default_unit,
                "schedule": food.restock_schedule,
                "every_weeks": food.restock_every_weeks,
                "last_restocked_on": food.last_restocked_on,
                "restock_when_low": food.restock_when_low,
                "low_level": n(usual_low_level(food))
                if food.restock_when_low
                else None,
                "paused": food.restock_paused,
                "due": due,
                "on_list": on_list,
                "dismissed": due is not None
                and due["trigger"] == "low"
                and _running_low_dismissed(food, dismissed),
            }
        )

    def order(a: dict[str, Any], b: dict[str, Any]) -> int:
        by_due = int(b["due"] is not None) - int(a["due"] is not None)
        return by_due or locale_compare(a["name"], b["name"])

    return sorted(rows, key=cmp_to_key(order))


@dataclass(frozen=True, slots=True)
class DueUsual:
    """A usual due for the list (``DueUsual``): why, in words, and what made it due."""

    food: EffectiveFood
    reason: str
    trigger: Literal["schedule", "low"]


def is_restock_usual(food: Food) -> bool:
    """``isUsualFood``: a plain, live food with a schedule or added when low."""
    return (
        not food.generic_food_id
        and not food.archived_at
        and (food.restock_schedule is not None or food.restock_when_low)
    )


def usuals_due(
    usuals: Sequence[EffectiveFood],
    stock: Sequence[StockRow],
    today: str,
    restock_day: int,
    foods_by_id: Mapping[str, EffectiveFood],
) -> list[DueUsual]:
    """``usualsDue``: by schedule on the restock day, or any day because stock is low
    (only for a usual added when low). Paused usuals are never due; a schedule wins
    over low. The rules ``usuals_list`` reads too."""
    if _parse_day(today) is None:
        return []
    restock_day_today = is_restock_day_on(today, restock_day)
    out: list[DueUsual] = []
    for eff in usuals:
        food = eff.food
        if food.restock_paused or food.archived_at or food.generic_food_id:
            continue
        if restock_day_today:
            reason = _schedule_due_reason(food, today)
            if reason is not None:
                out.append(DueUsual(eff, reason, "schedule"))
                continue
        if food.restock_when_low:
            low = _low_reason(food, stock, foods_by_id)
            if low is not None:
                out.append(DueUsual(eff, low, "low"))
    return out


def running_low_dismissed(food: Food, dismissed: set[str]) -> bool:
    """Whether the usual's running-low notice is dismissed (until its next restock)."""
    return _running_low_dismissed(food, dismissed)


def days_between(start: str, end: str) -> int | None:
    """Whole calendar days from ``start`` to ``end`` (``daysBetween``)."""
    return _days_between(start, end)


def food_display_name_of(product: ProductRef) -> str:
    brand = js_trim(product.brand) if product.brand else ""
    return f"{product.name} ({brand})" if brand else product.name


def usual_line(row: Mapping[str, Any]) -> str:
    how: list[str] = []
    if row["schedule"] is not None:
        if row["schedule"] == "every_n_weeks":
            how.append(
                "every few weeks (not set)"
                if row["every_weeks"] is None
                else f"every {row['every_weeks']} weeks"
            )
        else:
            how.append(str(row["schedule"]))
    if row["restock_when_low"]:
        how.append(
            "add when low (no level set)"
            if row["low_level"] is None
            else f"add when below {js(row['low_level'])} {row['unit']}"
        )
    if row["paused"]:
        how.append("paused")
    what = f"{row['name']}{id_tag(row['food_id'], 'food_id')}"
    if row["product_name"]:
        what += f" → {row['product_name']}"
    if row["due"]:
        extra = (
            ", already on the list"
            if row["on_list"]
            else (", dismissed" if row["dismissed"] else "")
        )
        status = f"DUE ({row['due']['reason']}){extra}"
    else:
        status = "not due"
    settings = ", ".join(how) if how else "no restock schedule"
    products = ""
    if row["products"]:
        products = "; products: " + ", ".join(
            f"{p['name'] + ' (usual)' if p['is_usual'] else p['name']}"
            f"{id_tag(p['food_id'], 'food_id')}"
            for p in row["products"]
        )
    store = id_tag(row["store_id"], "store_id") if row["store_id"] else ""
    return f"- {what}: {settings}; {status}{store}{products}"


# ---------------------------------------------------------------------------
# rate_product (``mcp/tools/product-score.ts``)


class BadgeRow(Resolvable, Protocol):
    """What a food keeps of where its badge is read from: a stored food or a row
    of the catalog."""

    @property
    def off_quality(self) -> ps.QualityRead | None: ...


def _badge_read[F: BadgeRow](
    food: F, by_id: Mapping[str, F]
) -> tuple[F | None, Mapping[str, Any] | None]:
    """The row a food's badge reads, or the OFF fallback whose kept quality it reads
    instead (the row is then the food itself). ``resolve_product`` decides, the one
    rule the numbers follow: when they come from a stored fallback, so does the badge
    (a live product filed under the food, or the OFF product it keeps), and the usual
    product is not read, whatever it holds. Otherwise a plain food's live usual
    product, even one with no nutrients (too little quality data gives no score), else
    its own row, as any other food. A supply reads none."""
    if food.kind == "supply":
        return None, None
    nf = resolve_product(food, by_id)
    if nf.source == "fallback":
        if nf.fallback is not None:
            return nf.fallback, None
        return food, nf.fallback_off
    return (food if nf.usual is None else nf.usual), None


def badge_source[F: BadgeRow](food: F, by_id: Mapping[str, F]) -> F | None:
    """The row whose quality a food's badge reads, by the rule the numbers follow
    (``resolve_product``): the fallback product's when the food's numbers come from a
    stored fallback (the food itself when they come from an OFF fallback, whose kept
    quality ``badge_quality`` reads), else a plain food's live usual product, else its
    own row; a supply has none. ``by_id`` holds the rows to look products up in; one
    that is not there, is archived or is not filed under the food leaves the food its
    own."""
    return _badge_read(food, by_id)[0]


def badge_quality[F: BadgeRow](
    food: F, by_id: Mapping[str, F]
) -> ps.QualityRead | None:
    """The quality a food's badge reads (``badge_source``), or the quality an OFF
    fallback keeps when the food's numbers come from one."""
    source, off = _badge_read(food, by_id)
    if source is None:
        return None
    if off is not None:
        return food_quality_from_hit(off)
    return source.off_quality


def food_badge[F: BadgeRow](
    food: F, by_id: Mapping[str, F], weights: Mapping[str, float]
) -> tuple[int | None, str]:
    """A food's ``(score, label)`` for the viewer's weights; a supply, a food with no
    quality data and one with too little of it answer ``(None, "not_enough_data")``."""
    return ps.badge_of(ps.score_quality_from(badge_quality(food, by_id)), weights)


def effective_row(eff: EffectiveFood) -> EffectiveFoodRow:
    """What ``FoodRow.effective`` carries of an effective food."""
    f = eff.food
    return EffectiveFoodRow(
        calories=f.calories,
        protein_g=f.protein_g,
        carbs_g=f.carbs_g,
        fat_g=f.fat_g,
        fiber_g=f.fiber_g,
        sugar_g=f.sugar_g,
        saturated_fat_g=f.saturated_fat_g,
        alcohol_g=f.alcohol_g,
        caffeine_mg=f.caffeine_mg,
        nutrition_source=f.nutrition_source,
        nutrition_basis=f.nutrition_basis,
        grams_per_each=f.grams_per_each,
        grams_per_ml=f.grams_per_ml,
        allergens=list(f.allergens),
        usual_store_id=f.usual_store_id,
        usual_amount=None
        if f.usual_amount is None
        else UsualAmountRow(amount=f.usual_amount.amount, unit=f.usual_amount.unit),
        product=None
        if eff.product is None
        else ProductRefRow(
            id=eff.product.id, name=eff.product.name, brand=eff.product.brand
        ),
    )


def food_row(
    food: Food,
    effective: EffectiveFood | None = None,
    *,
    shows_ai: bool = False,
    concept_names: Mapping[str, str | None] | None = None,
) -> FoodRow:
    """A catalog food as ``FoodRow`` carries it, with its effective numbers,
    ``needs_macros`` and ``per_serving`` when ``effective`` is given. ``ai_icon`` is true for a food an
    agent made when the viewer shows AI. The caller reads the viewer's switch
    (``profile.shows_ai``) and passes it, so no row reads it. ``concept_names`` is the
    English name of each ingredient the caller read (``concept_names_of``): with it
    the row names the food's ingredient, by its slug where the taxonomy has no entry
    or no English name for it; without it the row carries none."""
    row = FoodRow.model_validate(food, from_attributes=True)
    row = row.model_copy(update={"ai_icon": food.ai_made and shows_ai})
    if food.concept is not None and concept_names is not None:
        row = row.model_copy(
            update={
                "concept": ConceptRef(
                    id=food.concept,
                    name=concept_name(food.concept, concept_names.get(food.concept)),
                )
            }
        )
    if effective is None:
        # Without its numbers, a marked food reads its own only while no usual product
        # is filed to give it others.
        return row.model_copy(
            update={"per_serving": food.quick_logged and food.usual_product_id is None}
        )
    return row.model_copy(
        update={
            "effective": effective_row(effective),
            "needs_macros": food.kind == "food" and not has_all_macros(effective.food),
            "per_serving": effective.food.quick_logged,
        }
    )


def catalog_row(
    food: Food,
    catalog: Mapping[str, Food],
    concept_names: Mapping[str, str | None],
    *,
    shows_ai: bool = False,
) -> FoodRow:
    """A food as the catalog sends it: the one way the Saved foods list, the food-rows
    catalog and the answer of a write to a food's ingredient build the row, so each
    carries the numbers the food reads (``effective``) and ``needs_macros`` alike.
    ``catalog`` holds the food and the usual and fallback products it reads."""
    return food_row(
        food,
        effective_food(food, catalog),
        shows_ai=shows_ai,
        concept_names=concept_names,
    )


async def catalog_rows_of(
    store: FoodsStore,
    household_id: str,
    foods: Sequence[Food],
    *,
    shows_ai: bool = False,
) -> list[FoodRow]:
    """``catalog_row`` of each of these foods, as they stand in this transaction."""
    catalog = await with_linked_products(store, household_id, {f.id: f for f in foods})
    names = await concept_names_of(store, foods)
    return [catalog_row(f, catalog, names, shows_ai=shows_ai) for f in foods]


async def concept_names_of(
    store: FoodsStore, foods: Iterable[Food]
) -> dict[str, str | None]:
    """The English name of each ingredient these foods are matched to, in one
    statement (an ingredient the taxonomy does not have is left out)."""
    return await store.concept_names([f.concept for f in foods if f.concept])


async def food_row_by_id(
    tx: Tx, household_id: str, food_id: str, *, shows_ai: bool = False
) -> FoodRow | None:
    """One food as a ``FoodRow``, archived or not; ``None`` when there is none."""
    food = await get_food(FoodsStore(tx), household_id, food_id)
    return None if food is None else food_row(food, shows_ai=shows_ai)


async def row_with_numbers(
    store: FoodsStore, household_id: str, food: Food, *, shows_ai: bool = False
) -> FoodRow:
    """A food as ``FoodRow`` carries it with the numbers and factors it reads
    (``effective``), ``needs_macros`` and ``per_serving``: the product page's food and
    the plain food it is filed under, as the catalog's rows are. Names no ingredient."""
    catalog = await with_linked_products(store, household_id, {food.id: food})
    return food_row(food, effective_food(food, catalog), shows_ai=shows_ai)


def scored_foods(
    rows: Sequence[FoodRow],
    by_id: Mapping[str, FoodRow],
    weights: Mapping[str, float],
) -> list[FoodRow]:
    """The rows with their ``score`` and ``score_label`` for the viewer's ``weights``
    (``food_badge``): each reads the row ``badge_source`` names in ``by_id``, a supply
    and a food with no quality data have no score."""
    out: list[FoodRow] = []
    for row in rows:
        score, label = food_badge(row, by_id, weights)
        out.append(row.model_copy(update={"score": score, "score_label": label}))
    return out


async def scored_product_rows(
    tx: Tx,
    household_id: str,
    food: Food,
    plain: Food | None,
    weights: Mapping[str, float],
    *,
    shows_ai: bool = False,
) -> tuple[FoodRow, FoodRow | None]:
    """A product page's food and the plain food it is filed under, each with the
    numbers it reads (``row_with_numbers``), scored for the viewer. A plain food reads
    the row ``badge_source`` names, its usual product or its fallback product: the row
    the page already read when it is there, else one read here."""
    store = FoodsStore(tx)
    own = await row_with_numbers(store, household_id, food, shows_ai=shows_ai)
    plain_row = (
        None
        if plain is None
        else await row_with_numbers(store, household_id, plain, shows_ai=shows_ai)
    )
    rows = [own] if plain_row is None else [own, plain_row]
    by_id = {row.id: row for row in rows}
    asked = {
        row.usual_product_id
        for row in rows
        if row.usual_product_id and not row.generic_food_id
    }
    asked |= {
        row.fallback_product_id
        for row in rows
        if row.fallback_product_id and not row.generic_food_id
    }
    asked -= by_id.keys()
    for food_id in sorted(asked):
        usual = await food_row_by_id(tx, household_id, food_id, shows_ai=shows_ai)
        if usual is not None:
            by_id[usual.id] = usual
    scored = scored_foods(rows, by_id, weights)
    return scored[0], scored[1] if plain is not None else None


def scored_catalog(catalog: FoodCatalog, weights: Mapping[str, float]) -> FoodCatalog:
    """A catalog's foods and the archived ones a page still names, each scored for
    the viewer; the usual product of either is looked up in both."""
    by_id = {row.id: row for row in [*catalog.foods, *catalog.extra]}
    return catalog.model_copy(
        update={
            "foods": scored_foods(catalog.foods, by_id, weights),
            "extra": scored_foods(catalog.extra, by_id, weights),
        }
    )


def hit_badge(
    hit: Mapping[str, Any], weights: Mapping[str, float]
) -> tuple[int | None, str]:
    """An Open Food Facts hit's ``(score, label)`` from the quality it carries. Each
    grade and group is cleaned with the same ``food_source.normalize_*`` functions
    that ``food_source.quality_from_off`` uses, so a value that is no grade or group
    counts as unknown and never fails the page."""
    quality = hit.get("quality")
    if not isinstance(quality, Mapping):
        return ps.badge_of(None, weights)
    q = cast("Mapping[str, Any]", quality)
    tags = _text_array(q.get("additives_tags"))
    return ps.badge_of(
        ps.ScoreQuality(
            nutriscore_grade=food_source.normalize_nutriscore(
                q.get("nutriscore_grade")
            ),
            nova_group=food_source.normalize_nova(q.get("nova_group")),
            ecoscore_grade=food_source.normalize_ecoscore(q.get("ecoscore_grade")),
            additives=None
            if tags is None
            else [ps.ScoreAdditive(t, additive_risk(t)) for t in tags],
        ),
        weights,
    )


async def score_choices(
    tx: Tx, household_id: str, user_id: str | None
) -> tuple[ps.MemberScoreSettings | None, ps.ScoreChoice | None]:
    """What a person's score settings are read from: their own row (``None`` for no
    row, or for a household token, which has none) and the household's default."""
    row = (
        await repo.member_score_settings(tx, household_id, user_id)
        if user_id is not None
        else None
    )
    default = ps.parse_score_choice(
        await repo.household_score_default(tx, household_id)
    )
    return (ps.member_score_settings_from_row(row) if row else None), default


async def resolved_score_settings(
    tx: Tx, household_id: str, user_id: str | None
) -> ps.ViewerScoreSettings:
    """The settings a person's scores use: their own choice, else the household's
    default, else Balanced. Read once for a request; ``None`` takes the household's."""
    stored, default = await score_choices(tx, household_id, user_id)
    return ps.viewer_score_settings(stored, default)


def allergen_tags_for_food(food: Food) -> list[str] | None:
    """OFF's allergen tags plus the food's own named allergens; a wheat allergen
    that OFF only calls gluten stays a possible-wheat warning."""
    off_tags = (food.off_quality.allergens_tags if food.off_quality else None) or []
    tags = list(dict.fromkeys(off_tags))
    wheat_from_gluten = "en:gluten" in off_tags and "en:wheat" not in off_tags
    for code in food.allergens:
        if code == "other" or (code == "wheat" and wheat_from_gluten):
            continue
        tag = ps.OFF_TAG_FOR_NAMED.get(code)
        if tag and tag not in tags:
            tags.append(tag)
    return tags or None


def _own_columns(food: Food) -> dict[str, float | None]:
    return {k: getattr(food, k) for k in ps.SERVING_NUTRIENTS}


def product_check_from_food(food: Food) -> ps.ProductCheckInput:
    """The check of a household food's own row. A quick log's columns are one
    serving's, not per 100 g: its goal line is that serving, whatever weight it holds
    or none, and no figure of it is read by a weight."""
    q = food.off_quality
    if food.quick_logged:
        return ps.ProductCheckInput(
            id=food.id,
            name=food.name,
            allergens_tags=allergen_tags_for_food(food),
            traces_tags=q.traces_tags if q else None,
            serving_nutrition=_own_columns(food),
        )
    return ps.ProductCheckInput(
        id=food.id,
        name=food.name,
        allergens_tags=allergen_tags_for_food(food),
        traces_tags=q.traces_tags if q else None,
        per_100g=_own_columns(food),
        serving_grams=food.grams_per_each,
    )


def _per_100g_sugars_of(food: Food) -> tuple[float | None, float | None]:
    """The sugar and saturated fat the product card reads per 100 g. A quick log's
    are one serving's, which is no figure per 100 g and has no level on that scale."""
    if food.quick_logged:
        return None, None
    return food.sugar_g, food.saturated_fat_g


def _serving_grams_from_hit(hit: Mapping[str, Any]) -> float | None:
    unit = js_trim(str(hit.get("serving_quantity_unit") or "")).lower()
    qty = hit.get("serving_quantity")
    if not isinstance(qty, int | float) or isinstance(qty, bool):
        return None
    if qty != qty or qty in (float("inf"), float("-inf")) or qty <= 0:
        return None
    return float(qty) if unit in ("g", "gram", "grams") else None


def _off_hit_is_per_100g(hit: Mapping[str, Any]) -> bool:
    serving = JS_SPACE_RUN.sub("", js_trim(str(hit.get("serving") or "")).lower())
    return serving == "100g"


def product_check_from_hit(
    hit: Mapping[str, Any], check_id: str
) -> ps.ProductCheckInput:
    q = cast("Mapping[str, Any]", hit.get("quality") or {})
    per100 = catalog_nutrition_from_off(hit)
    per100["caffeine_mg"] = None
    serving: dict[str, float | None] | None = None
    if not _off_hit_is_per_100g(hit):
        # A hit that is not per 100 g carries every value per serving.
        serving = {
            "calories": hit.get("calories"),
            "protein_g": hit.get("protein_g"),
            "carbs_g": hit.get("carbs_g"),
            "fat_g": hit.get("fat_g"),
            "fiber_g": hit.get("fiber_g"),
            "sugar_g": hit.get("sugar_g"),
            "alcohol_g": hit.get("alcohol_g"),
            "caffeine_mg": None,
        }
    return ps.ProductCheckInput(
        id=check_id,
        name=str(hit.get("name")),
        allergens_tags=q.get("allergens_tags"),
        traces_tags=q.get("traces_tags"),
        per_100g={k: per100.get(k) for k in ps.SERVING_NUTRIENTS},
        serving_nutrition=serving,
        serving_grams=_serving_grams_from_hit(hit),
    )


def lacks_serving_nutrition(check: ps.ProductCheckInput) -> bool:
    """``catalogFoodLacksServingNutrition``: no per-serving value at all."""
    if check.serving_nutrition is not None:
        return all(v is None for v in check.serving_nutrition.values())
    if (
        check.per_100g is not None
        and check.serving_grams is not None
        and check.serving_grams > 0
    ):
        scaled = ps.scaled_serving(check.per_100g, check.serving_grams)
        return all(v is None for v in scaled.values())
    return True


def with_hit_serving(
    base: ps.ProductCheckInput, hit: Mapping[str, Any]
) -> ps.ProductCheckInput:
    from_hit = product_check_from_hit(hit, base.id)
    return replace(
        base,
        serving_nutrition=from_hit.serving_nutrition,
        serving_grams=base.serving_grams
        if base.serving_grams is not None
        else from_hit.serving_grams,
    )


_GOAL_REMAINING = (
    ("calories", "daily_calories"),
    ("protein_g", "daily_protein_g"),
    ("carbs_g", "daily_carbs_g"),
    ("fat_g", "daily_fat_g"),
    ("fiber_g", "daily_fiber_g"),
    ("sugar_g", "daily_sugar_g"),
    ("alcohol_g", "daily_alcohol_g"),
    ("caffeine_mg", "daily_caffeine_mg"),
)


def todays_remaining(
    goals: Mapping[str, float | None] | None,
    totals: Mapping[str, float],
    show_alcohol: bool,
) -> dict[str, float]:
    """What each daily goal leaves today, never below zero; alcohol only when shown."""
    if goals is None:
        return {}
    out: dict[str, float] = {}
    for nutrient, goal in _GOAL_REMAINING:
        if nutrient == "alcohol_g" and not show_alcohol:
            continue
        target = goals.get(goal)
        if target is None:
            continue
        out[nutrient] = max(0.0, target - totals[nutrient])
    return out


def _empty_breakdown() -> list[dict[str, Any]]:
    return [
        {
            "part": part,
            "value": None,
            "weight": 0,
            "known": False,
            "source": None,
            "label": ps.SCORE_PART_LABELS[part],
            "display": None,
            "status": None,
        }
        for part in ps.SCORE_PARTS
    ]


def rate_product_not_found(product: dict[str, Any], preset: str) -> dict[str, Any]:
    return {
        "found": False,
        "product": product,
        "score": None,
        "label": ps.NOT_ENOUGH_DATA,
        "preset": preset,
        "preset_label": ps.SCORE_PRESET_LABELS[preset],
        "breakdown": _empty_breakdown(),
        "parts_used": 0,
        "parts_total": len(ps.SCORE_PARTS),
        "missing": list(ps.SCORE_PARTS),
        "info_rows": [],
        "checks": [],
    }


@dataclass(frozen=True, slots=True)
class RatedProduct:
    product: dict[str, Any]
    quality: ps.ScoreQuality | None
    sugar_g: float | None
    saturated_fat_g: float | None
    off_levels: Mapping[str, str] | None
    check: ps.ProductCheckInput


def rate_product_output(
    rated: RatedProduct,
    members: Sequence[tuple[ps.ProductCheckMember, Mapping[str, float]]],
    preset: str,
    weights: Mapping[str, float],
) -> dict[str, Any]:
    """``buildOutputAsync``: the score, its breakdown and each member's check."""
    quality = rated.quality
    scored = ps.score_product(quality, weights) if quality is not None else None
    if scored is not None and quality is not None:
        breakdown: list[dict[str, Any]] = []
        for row in scored.breakdown:
            shown = ps.breakdown_value(row.part, quality, scored)
            breakdown.append(
                {
                    "part": row.part,
                    "value": n(row.value),
                    "weight": n(row.weight),
                    "known": row.known,
                    "source": row.source,
                    "label": ps.SCORE_PART_LABELS[row.part],
                    "display": shown[0] if shown else None,
                    "status": shown[1] if shown else None,
                }
            )
    else:
        breakdown = _empty_breakdown()
    info_rows = [
        {
            "kind": kind,
            "per_100g": n(per),
            "level": level,
            "status": ps.level_status(level),
        }
        for kind, per, level in ps.product_info_rows(
            rated.sugar_g, rated.saturated_fat_g, rated.off_levels
        )
    ]
    checks: list[dict[str, Any]] = []
    for member, remaining in members:
        notices = ps.check_product_for_member(rated.check, member, remaining)
        checks.append(
            {
                "user_id": member.id,
                "name": member.name,
                "notices": [ps.notice_wire(x) for x in notices],
                "verdict": ps.member_product_verdict(notices),
                "reason": ps.member_reason_line(notices),
            }
        )
    return {
        "found": True,
        "product": rated.product,
        "score": scored.score if scored else None,
        "label": scored.label if scored else ps.NOT_ENOUGH_DATA,
        "preset": preset,
        "preset_label": ps.SCORE_PRESET_LABELS[preset],
        "breakdown": breakdown,
        "parts_used": scored.parts_used if scored else 0,
        "parts_total": scored.parts_total if scored else len(ps.SCORE_PARTS),
        "missing": list(scored.missing) if scored else list(ps.SCORE_PARTS),
        "info_rows": info_rows,
        "checks": checks,
    }


def rate_product_text(out: Mapping[str, Any], asked_by_food: bool) -> str:
    """``formatContent``: the food's id is named only for a barcode lookup."""
    food_id = out["product"]["food_id"]
    tag = id_tag(food_id, "food_id") if food_id and not asked_by_food else ""
    if not out["found"]:
        barcode = out["product"]["barcode"]
        what = f"barcode {barcode}" if barcode is not None else "product"
        return f"No product found for {what}.{tag}"
    scored = (
        f"Score {out['score']}/100 ({out['label']})"
        if out["score"] is not None
        else f"Not enough data to score ({out['label']})"
    )
    parts = f"scored on {out['parts_used']} of {out['parts_total']}"
    blocks = " ".join(
        notice["message"]
        for row in out["checks"]
        for notice in row["notices"]
        if notice["severity"] == "block"
    )
    checked = (
        " Checked: "
        + ", ".join(
            f"{row['name']} ({row['verdict']}){id_tag(row['user_id'], 'user_id')}"
            for row in out["checks"]
        )
        + "."
        if out["checks"]
        else ""
    )
    if blocks:
        return f"{scored}, {parts}. {blocks}{checked}{tag}"
    return f"{scored}, {parts}.{checked}{tag}"


async def _rate_members(
    tx: Tx, household_id: str, only_member: str | None
) -> list[ps.ProductCheckMember]:
    rows = await household_repo.list_members(tx, household_id)
    if only_member is not None:
        rows = [r for r in rows if str(r["user_id"]) == only_member]
    members: list[ps.ProductCheckMember] = []
    for row in rows:
        member_id = str(row["user_id"])
        allergens = await rules_repo.list_allergens(tx, household_id, member_id)
        dislikes = await rules_repo.list_dislikes(tx, household_id, member_id)
        switches = await repo.member_score_settings(tx, household_id, member_id)
        members.append(
            ps.ProductCheckMember(
                id=member_id,
                name=str(row["display_name"]),
                allergens=[str(a["allergen"]) for a in allergens],
                dislikes=[str(d["display_name"]) for d in dislikes],
                warn_traces=switches is None or switches["warn_traces"] is not False,
                compare_goals=switches is None
                or switches["compare_goals"] is not False,
            )
        )
    return members


async def _member_remaining(
    actor: Actor, member_id: str, caller_shows_alcohol: bool
) -> dict[str, float]:
    """What the member's goals leave today, in their own timezone."""
    found = await profile.get_profile(actor, member_id)
    tz = profile.timezone_of(found) or "UTC"
    day = profile.today_in_tz(tz)
    totals = await nutrition.day_totals(actor, member_id, day, tz)
    goals = await goals_service.goals_for_date(actor, member_id, day)
    show_alcohol = caller_shows_alcohol and profile.alcohol_enabled_of(found)
    return todays_remaining(goals, totals, show_alcohol)


async def _food_rating(
    household_id: str, food: Food, barcode: str | None
) -> RatedProduct:
    """``productCheckForHouseholdFood``: the catalog row, with the serving read
    from Open Food Facts only when the row has none."""
    check = product_check_from_food(food)
    normalized = food_source.normalize_barcode(barcode) if barcode else None
    if lacks_serving_nutrition(check) and normalized:
        try:
            hit = await food_source.lookup_barcode(normalized)
        except Exception:
            hit = None
        if hit is not None:
            check = with_hit_serving(check, hit)
    sugar_g, saturated_fat_g = _per_100g_sugars_of(food)
    return RatedProduct(
        product={
            "food_id": food.id,
            "barcode": barcode,
            "name": food.name,
            "brand": food.brand,
        },
        quality=ps.score_quality_from(food.off_quality),
        sugar_g=sugar_g,
        saturated_fat_g=saturated_fat_g,
        off_levels=food.off_nutrient_levels,
        check=check,
    )


async def _live_food(store: FoodsStore, household_id: str, food_id: str) -> Food | None:
    food = await get_food(store, household_id, food_id)
    return None if food is None or food.archived_at else food


async def rate_product(
    actor: Actor,
    household_id: str,
    *,
    food_id: str | None,
    barcode: str | None,
    score_for: str | None,
    only_member: str | None,
    shows_alcohol: bool,
) -> dict[str, Any]:
    """The ``rate_product`` payload: a household food by id, or a barcode (the
    household food filed under it, else a read-only Open Food Facts lookup).
    ``score_for`` picks the weights; ``None`` is the household default."""
    async with run(actor) as tx:
        members = await _rate_members(tx, household_id, only_member)
        settings = await resolved_score_settings(tx, household_id, score_for)

    async def output(rated: RatedProduct) -> dict[str, Any]:
        checked = [
            (m, await _member_remaining(actor, m.id, shows_alcohol)) for m in members
        ]
        return rate_product_output(rated, checked, settings.preset, settings.weights)

    if food_id is not None:
        async with run(actor) as tx:
            store = FoodsStore(tx)
            food = await _live_food(store, household_id, food_id)
            barcodes = await store.list_barcodes(household_id, food.id) if food else []
        if food is None:
            return rate_product_not_found(
                {"food_id": food_id, "barcode": None, "name": "", "brand": None},
                settings.preset,
            )
        return await output(
            await _food_rating(household_id, food, barcodes[0] if barcodes else None)
        )

    raw = str(barcode)
    normalized = food_source.normalize_barcode(raw)
    if not normalized:
        raise FoodsInputError(
            f'"{raw}" is not a valid barcode (expected 8\u201314 digits).'
        )
    async with run(actor) as tx:
        store = FoodsStore(tx)
        linked = await store.get_barcode_food_id(household_id, normalized)
        food = await _live_food(store, household_id, linked) if linked else None
    if food is not None:
        return await output(await _food_rating(household_id, food, normalized))
    hit = await food_source.lookup_barcode(normalized)
    if hit is None:
        return rate_product_not_found(
            {"food_id": None, "barcode": normalized, "name": "", "brand": None},
            settings.preset,
        )
    catalog = catalog_nutrition_from_off(hit)
    return await output(
        RatedProduct(
            product={
                "food_id": None,
                "barcode": normalized,
                "name": hit["name"],
                "brand": hit.get("brand"),
            },
            quality=ps.score_quality_from(food_quality_from_hit(hit)),
            sugar_g=catalog["sugar_g"],
            saturated_fat_g=catalog["saturated_fat_g"],
            off_levels=filter_off_nutrient_levels(hit.get("nutrient_levels")),
            check=product_check_from_hit(hit, f"off:{normalized}"),
        )
    )


# Kitchen > Usuals > Add a usual (``domain/usual-add.ts``): a scanned barcode
# resolved to a product, a product made a usual under the plain food it is, and a
# usual typed by hand with its four macros.
#
# Each write runs inside the caller's transaction, so a refusal leaves nothing
# behind (TS archived the food it had made; here it is never committed).


# ``add_usual_from_product`` takes a ``new_food`` flag.
_new_food_row = new_food


class UsualInputError(FoodsInputError):
    """A refusal the Add a usual sheet shows under one input (``field``: ``name``,
    ``calories``, ``protein_g``, ``carbs_g``, ``fat_g``, ``basis``,
    ``serving_amount``, ``serving_unit``, ``barcode``, ``food``), or under the whole
    entry (``None``)."""

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.ext = {"field": field}
        self.field = field


def _under_food_field(err: Exception) -> Exception:
    """A refusal from the shared food rules, shown under the food input."""
    if isinstance(err, FoodsInputError) and not isinstance(err, UsualInputError):
        return UsualInputError(str(err.detail), "food")
    return err


def _reraise_under_food(err: FoodsInputError) -> NoReturn:
    mapped = _under_food_field(err)
    if mapped is err:
        raise err
    raise mapped from err


def collapse_spaces(text: str) -> str:
    return js_trim(JS_SPACE_RUN.sub(" ", text))


def is_plain_food_row(food: Food) -> bool:
    """Not filed under another food, not branded, not scanned from Open Food Facts:
    only such a row can be a usual as it is."""
    return not food.generic_food_id and food.brand is None and not food.off_source_id


async def _found_food(store: FoodsStore, household_id: str, food_id: str) -> Food:
    return await find_food_by_id(store, household_id, food_id)


async def find_plain_food_by_name(
    store: FoodsStore,
    household_id: str,
    kind: FoodKind,
    name: str,
    catalog: list[Food] | None = None,
) -> Food | None:
    """The live plain food that goes by this name (or alias), or ``None``."""
    by_name = await find_food_by_name_and_brand(
        store, household_id, kind, name, None, catalog
    )
    if by_name is not None and not by_name.archived_at:
        return by_name
    alias_id = await store.get_alias_food_id(household_id, normalize_food_name(name))
    if not alias_id:
        return None
    aliased = await get_food(store, household_id, alias_id)
    if aliased is None or aliased.archived_at or aliased.kind != kind:
        return None
    return aliased


# ---- a scanned barcode


@dataclass(frozen=True, slots=True)
class Scan:
    """What a scanned code is: ``invalid``; a ``miss`` (``lookup_failed`` when the
    product database could not be read); or ``found``, the product row the
    household now has for it."""

    kind: Literal["invalid", "miss", "found"]
    code: str
    product_id: str | None = None
    lookup_failed: bool = False


async def resolve_scan(
    store: FoodsStore,
    household_id: str,
    raw: str,
    macros: MacroFields | None = None,
) -> Scan:
    """A product the household already has (checked first), else Open Food Facts,
    whose hit becomes a product row of its own (never folded into a food that only
    goes by its name). With ``strict-macros`` on a product that lacks macros is
    refused, naming it (``needs_macros``), unless ``macros`` came with the scan, which
    are saved on it first (``require_numbers``); nothing is written then. The product
    the scan lands on is locked before the fill writes it, so the check takes no lock
    late."""
    code = food_source.normalize_barcode(raw)
    if not code:
        return Scan("invalid", raw)
    check = await checks_numbers(household_id, macros)
    known_id = await store.get_barcode_food_id(household_id, code)
    known = await get_food(store, household_id, known_id) if known_id else None
    live = known is not None and not known.archived_at
    hit: Mapping[str, Any] | None = None
    if not live:
        try:
            hit = await food_source.lookup_barcode(code)
        except Exception:
            return Scan("miss", code, lookup_failed=True)
        if hit is None:
            return Scan("miss", code)
    if check:

        async def plan() -> dict[str, FoodLock]:
            if known is not None and live:
                return await numbers_locks(store, household_id, [known.id])
            landed = await barcode_landing(
                store, household_id, code, hit, name_match=False
            )
            return (
                {}
                if landed is None
                else await numbers_locks(store, household_id, [landed[0].id])
            )

        await lock_foods_until_stable(store, household_id, plan)
    if known is not None and live:
        if check:
            await require_numbers(store, household_id, known, macros)
        return Scan("found", code, product_id=known.id)
    food, _created = await find_or_create_food_by_barcode_from_hit(
        store, household_id, code, cast("Mapping[str, Any]", hit), name_match=False
    )
    if check:
        await require_numbers(store, household_id, food, macros)
    return Scan("found", code, product_id=food.id)


# ---- a product made a usual


async def add_usual_from_product(
    store: FoodsStore,
    household_id: str,
    *,
    product_id: str,
    food_id: str | None,
    new_food_name: str | None,
    new_food: bool,
    purchase: UsualPurchase | None,
    created_by: str | None,
    notify: Notify | None,
    macros: MacroFields | None = None,
) -> Food:
    """``addUsualFromProduct``: the product is filed under the plain food it is and
    becomes its usual product; a plain product with no food named is the usual as
    it is (stamped). Returns the plain food. With ``strict-macros`` on the product
    needs all four macros (``macros`` of the request saves them on it first), and a
    plain product that is the usual as it is, its own."""
    product = await _found_food(store, household_id, product_id)
    if purchase is not None:
        await parse_usual_purchase(store, household_id, purchase)
    wanted = js_trim(food_id or "") or None
    new_name = collapse_spaces(new_food_name or "") or None
    try:
        if wanted:
            target = await _found_food(store, household_id, wanted)
        elif new_food and not new_name:
            raise UsualInputError("Name the new food.", "food")
        elif new_name:
            existing = await find_plain_food_by_name(
                store, household_id, product.kind, new_name
            )
            target = existing or await insert_food(
                store,
                _new_food_row(
                    household_id, product.kind, new_name, created_by=created_by
                ),
            )
        elif product.generic_food_id:
            target = await _found_food(store, household_id, product.generic_food_id)
        elif is_plain_food_row(product):
            target = product
        else:
            raise UsualInputError(
                "Pick the food this product is, or type a name for it.", "food"
            )
    except FoodsInputError as err:
        _reraise_under_food(err)
    is_self = target.id == product.id
    check = await checks_numbers(household_id, macros)
    if is_self and check:
        # The food this stamps, the usual product it has and what a refresh of it
        # takes, at step 0, with the check of its numbers.
        await lock_foods_until_stable(
            store, household_id, lambda: numbers_locks(store, household_id, [target.id])
        )
    elif is_self:
        # The food this stamps (and gives its usual store), before it is read again.
        await store.lock_foods(household_id, {target.id: "no key update"})
    try:
        if is_self:
            if target.generic_food_id:
                raise FoodsInputError("That food is a product of another food.")
            # A scanned branded product is never a usual by itself.
            if target.off_source_id and target.brand is not None:
                raise UsualInputError(
                    "Pick the food this product is, or type a name for it.", "food"
                )
            if check:
                await require_numbers(store, household_id, target, macros)
            if purchase is not None:
                await set_usual_purchase(store, household_id, target.id, purchase)
        else:
            # Every food this rewrites, at step 0, before filing (which would take
            # the target key share only) and making it the usual.
            async def plan() -> dict[str, FoodLock]:
                locks = await filing_locks(
                    store, household_id, product.id, target.id, "no key update"
                )
                if check:
                    locks = repo.widen_locks(
                        locks, await numbers_locks(store, household_id, [product.id])
                    )
                return locks

            await lock_foods_until_stable(store, household_id, plan)
            if check:
                # Before the filing, which would lose the numbers a plain product
                # reads from its fallback: it is judged as the row it will be.
                await require_numbers(
                    store,
                    household_id,
                    await _found_food(store, household_id, product.id),
                    macros,
                    filing=True,
                )
            await link_product(store, household_id, product.id, target.id)
            await set_usual_product(
                store, household_id, target.id, product.id, purchase, notify, macros
            )
    except FoodsInputError as err:
        _reraise_under_food(err)
    refreshed = await _found_food(store, household_id, target.id)
    # A product made the usual told the household (``set_usual_product``); only
    # the added-by-hand stamp is left to tell: one Add a usual never sends two.
    if not is_self:
        return refreshed
    try:
        is_new = notify is not None and not await is_usual_food(
            store, household_id, refreshed
        )
    except Exception:
        is_new = False
    saved = await write_food(
        store,
        replace(
            refreshed,
            usual_added_at=iso_now(),
            updated_at=iso_now(),
        ),
    )
    if saved is None:
        raise FoodsInputError("Unknown food.")
    if is_new:
        await announce_new_usual(notify, saved, None)
    return saved


# ---- a usual typed by hand

type Basis = Literal["per_100g", "per_100ml", "per_serving"]

_MACROS: tuple[tuple[str, str, str], ...] = (
    ("calories", "calories", "calories"),
    ("protein_g", "protein_g", "protein"),
    ("carbs_g", "carbs_g", "carbs"),
    ("fat_g", "fat_g", "fat"),
)


def _macro_blank(raw: str | float | None) -> bool:
    return raw is None or (isinstance(raw, str) and js_trim(raw) == "")


def _macro_number(raw: str | float) -> float:
    return to_number(js_trim(raw)) if isinstance(raw, str) else float(raw)


def _finite(n: float) -> bool:
    return n == n and abs(n) != float("inf")


def parse_macro(raw: str | float | None, field: str, label: str) -> float:
    if raw is None or _macro_blank(raw):
        raise UsualInputError(f"Enter the {label}.", field)
    n = _macro_number(raw)
    if not _finite(n) or n < 0:
        raise UsualInputError(f"The {label} must be a number, zero or more.", field)
    return n


def parse_serving(
    amount: str | float | None, unit: str | None, required: bool
) -> ServingLine | None:
    unit_raw = js_trim(unit or "").lower()
    if _macro_blank(amount) and unit_raw == "" and not required:
        return None
    if amount is None or _macro_blank(amount):
        raise UsualInputError(
            "Enter the serving size, more than zero.", "serving_amount"
        )
    n = _macro_number(amount)
    if not _finite(n) or n <= 0:
        raise UsualInputError(
            "The serving size must be more than zero.", "serving_amount"
        )
    if unit_raw == "":
        raise UsualInputError("Pick the serving unit.", "serving_unit")
    if unit_raw not in ("g", "ml"):
        raise UsualInputError(
            "Enter the serving in g or ml. Anything else (each, cup) needs a weight "
            "or volume Foodable would have to guess, so use per 100 g or per 100 ml "
            "instead.",
            "serving_unit",
        )
    return ServingLine(f"{number_to_string(n)} {unit_raw}", n, unit_raw)  # type: ignore[arg-type]


def _round4(n: float) -> float:
    return math_round(n * 10_000) / 10_000


def _same_macro(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.01, 0.005 * max(abs(a), abs(b)))


class MacroFields(Protocol):
    """What ``parse_macro_input`` reads: the basis, the serving a per-serving basis
    needs, and the four macros as typed (text, a number or nothing). A request body
    that sends ``macros`` has this shape (``MacrosIn``)."""

    @property
    def basis(self) -> str: ...
    @property
    def serving_amount(self) -> str | float | None: ...
    @property
    def serving_unit(self) -> str | None: ...
    @property
    def calories(self) -> str | float | None: ...
    @property
    def protein_g(self) -> str | float | None: ...
    @property
    def carbs_g(self) -> str | float | None: ...
    @property
    def fat_g(self) -> str | float | None: ...


@dataclass(frozen=True, slots=True)
class MacroInput:
    """The four macros a write sends for a food that lacks them, in the shape Add a
    usual types them: a basis (100 g, 100 ml or a serving in g or ml) and the values
    as typed."""

    basis: str
    calories: str | float | None = None
    protein_g: str | float | None = None
    carbs_g: str | float | None = None
    fat_g: str | float | None = None
    serving_amount: str | float | None = None
    serving_unit: str | None = None


@dataclass(frozen=True, slots=True)
class TypedMacros:
    """Typed macros as a food stores them: per 100 g or per 100 ml, whatever they
    were typed per."""

    per100: dict[str, float]
    basis: Literal["100g", "100ml"]
    serving: ServingLine | None


def parse_macro_input(entry: MacroFields) -> TypedMacros:
    """The basis, serving and four macros as typed, per 100 g or per 100 ml. A
    refusal is a ``UsualInputError`` naming the input it is about, and nothing has
    been written."""
    if entry.basis not in ("per_100g", "per_100ml", "per_serving"):
        raise UsualInputError(
            "Pick what the macros are per: 100 g, 100 ml or a serving.", "basis"
        )
    entered = {
        key: parse_macro(getattr(entry, key), field, label)
        for key, field, label in _MACROS
    }
    serving = parse_serving(
        entry.serving_amount, entry.serving_unit, entry.basis == "per_serving"
    )
    scale = 1.0
    if entry.basis == "per_serving" and serving is not None:
        # parse_serving requires a serving for this basis.
        basis: Literal["100g", "100ml"] = "100ml" if serving.unit == "ml" else "100g"
        scale = 100 / serving.amount
    else:
        basis = "100ml" if entry.basis == "per_100ml" else "100g"
        if serving is not None and serving.unit != ("ml" if basis == "100ml" else "g"):
            raise UsualInputError(
                f"The serving must be in {'ml' if basis == '100ml' else 'g'} to match "
                "the macros.",
                "serving_unit",
            )
    per100 = {key: _round4(value * scale) for key, value in entered.items()}
    return TypedMacros(per100, basis, serving)


# ---------------------------------------------------------------------------
# The four macros a write that names a food needs (``strict-macros``)

STRICT_MACROS = "strict-macros"

_MACRO_WORDS = {
    "calories": "calories",
    "protein_g": "protein",
    "carbs_g": "carbs",
    "fat_g": "fat",
}


def _macro_limit(key: str) -> int:
    """The most a macro may be: read when asked, because the nutrition domain imports
    this one."""
    return nutrition.MAX_CALORIES if key == "calories" else nutrition.MAX_MACRO_G


def _word_list(words: Sequence[str]) -> str:
    if len(words) < 2:
        return "".join(words)
    return f"{', '.join(words[:-1])} and {words[-1]}"


@dataclass(frozen=True, slots=True)
class ShortFood:
    """A food (or the usual product that stands in for it) that lacks macros:
    ``food_id`` is the row that is short, ``None`` for a food that is not made yet,
    and ``of`` the plain food a short usual product belongs to."""

    name: str
    missing: tuple[str, ...]
    food_id: str | None = None
    of: str | None = None

    @property
    def label(self) -> str:
        """The row's name, and the plain food it is the usual of when it is one."""
        return self.name if self.of is None else f"{self.name} (the usual of {self.of})"

    @property
    def words(self) -> str:
        """The macros it lacks, in words: ``calories, protein and fat``."""
        return _word_list([_MACRO_WORDS[k] for k in self.missing])


def short_food_of(eff: EffectiveFood) -> ShortFood | None:
    """What a food's numbers lack, as ``needs_macros`` names it: the row to fill is
    the usual product when its numbers are the ones read (typing on the plain food
    changes nothing then), else the food itself, and ``missing`` is what that row
    does not read. ``None`` when all four macros are there."""
    missing = tuple(k for k in MACRO_KEYS if getattr(eff.food, k) is None)
    if not missing:
        return None
    if eff.source == "usual" and eff.product is not None:
        return ShortFood(eff.product.name, missing, eff.product.id, eff.food.name)
    return ShortFood(eff.food.name, missing, eff.food.id)


def needs_macros_error(
    short: Sequence[ShortFood],
    *,
    next_step: str | None = None,
    detail: str | None = None,
) -> ApiError:
    """``400 needs_macros`` naming every food that is short, each with the macros it
    lacks (``missing``) and the id of the row to fill (``food_id``). The first food's
    own are also at the top of the body. ``next_step`` is what an agent does about it,
    when that is not to save the food (the body does not carry it). ``detail`` is the
    sentence when what is short is not a food but a log, which has the numbers and the
    food is only its name: every other field is the same."""
    first = short[0]
    sentences: list[str] = []
    for one in short:
        if one.food_id is None and len(one.missing) == len(MACRO_KEYS):
            sentences.append(
                f"{one.label} is new to your household, so it needs calories, "
                "protein, carbs and fat."
            )
            continue
        sentences.append(f"{one.label} needs its {one.words} before it can be used.")
    return ApiError(
        Code.needs_macros,
        " ".join(sentences) if detail is None else detail,
        next_step=next_step,
        missing=list(first.missing),
        food_id=first.food_id,
        name=first.name,
        foods=[
            {"food_id": one.food_id, "name": one.name, "missing": list(one.missing)}
            for one in short
        ],
    )


def assert_has_macros(
    values: Mapping[str, float | None],
    *,
    name: str | None = None,
    food_id: str | None = None,
) -> None:
    """Each macro that is there is a number from 0 to its limit (calories to
    ``MAX_CALORIES``, the others to ``MAX_MACRO_G``) and all four are there: a
    missing one is ``needs_macros`` naming them, a wrong one the usual refusal under
    its input."""
    for key, label in _MACRO_WORDS.items():
        value = values.get(key)
        if value is None:
            continue
        if not _finite(value) or value < 0 or value > _macro_limit(key):
            raise UsualInputError(
                f"The {label} must be a number from 0 to {_macro_limit(key)}.", key
            )
    missing = tuple(key for key in MACRO_KEYS if values.get(key) is None)
    if missing:
        raise needs_macros_error([ShortFood(name or "This food", missing, food_id)])


def require_food_edit_for_macros(
    user_id: str, role: str | None, macros: object | None
) -> None:
    """A request that sends ``macros`` saves numbers on a food, so it needs
    ``food.edit`` beside the write's own permission: refused with ``forbidden``
    before anything is read or written."""
    if macros is None:
        return
    verdict = can(user_id, role, "food.edit")
    if isinstance(verdict, Denied):
        raise ApiError(Code.forbidden, verdict.reason)


async def strict_macros_on(household_id: str) -> bool:
    """Whether ``strict-macros`` is on for this household: read where the write is,
    for the viewer's household, as every flag is."""
    return await feature_flags.is_enabled(STRICT_MACROS, household_id)


async def numbers_locks(
    store: FoodsStore, household_id: str, food_ids: Iterable[str | None]
) -> dict[str, FoodLock]:
    """Step 0 of the lock order for a write that checks these foods' numbers: each
    food and its usual product ``no key update`` (either can be the row the typed
    macros go on), and what a refresh of their plain foods takes
    (``with_plain_foods``). Supplies need no numbers and take no lock. The plan is
    read without a lock, as every plan is."""
    loaded = await foods_by_ids(store, household_id, food_ids)
    locks: dict[str, FoodLock] = {}
    for food in loaded.values():
        if food.kind == "supply" or food.archived_at:
            continue
        locks[food.id] = "no key update"
        if food.usual_product_id:
            locks.setdefault(food.usual_product_id, "no key update")
    return await with_plain_foods(store, household_id, locks)


_BASIS_BOUND = ("fiber_g", "sugar_g", "saturated_fat_g", "alcohol_g", "caffeine_mg")


async def _save_typed_macros(
    store: FoodsStore, household_id: str, target: Food, typed: TypedMacros
) -> Food:
    """The four typed values as ``target``'s custom numbers, where they replace the
    one to three it had: a typed number ends the food ``manual`` (and a quick log's
    mark), as an edit of numbers does. Its other nutrients are per the basis it had:
    typed on the other basis (100 g or 100 ml), they would mean the wrong amount, so
    they become unknown; on the same basis they stay."""
    changes: dict[str, Any] = {
        **{key: value + 0.0 for key, value in typed.per100.items()},
        "nutrition_basis": typed.basis,
        "nutrition_source": "manual",
        "quick_logged": False,
        "updated_at": iso_now(),
    }
    if (target.nutrition_basis or "100g") != typed.basis:
        changes.update(dict.fromkeys(_BASIS_BOUND))
    if typed.serving is not None and target.serving is None:
        changes["serving"] = typed.serving
    saved = await write_food(store, replace(target, **changes))
    if saved is None:
        raise FoodsInputError("Unknown food.")
    # The quick log's mark was one of the things the match by name reads.
    await settle_concept(store, household_id, target, saved)
    return saved


def _without_unsaved_ids(tx: Tx, short: Sequence[ShortFood]) -> list[ShortFood]:
    """``short`` with no id on a food this write made: the refusal rolls it back, so an
    id for it would name nothing (``made_in``)."""
    made = made_in(tx)
    return [replace(one, food_id=None) if one.food_id in made else one for one in short]


async def require_numbers_all(
    store: FoodsStore,
    household_id: str,
    wanted: Sequence[tuple[Food, MacroFields | None]],
    *,
    filing: bool = False,
) -> list[Food]:
    """Every food a write names has all four macros, or the write is refused. The
    foods are locked together first (``numbers_locks``) and read again, so a food that
    got numbers meanwhile passes and the typed ones are ignored; one that is short and
    came with ``macros`` takes them as custom numbers (on its usual product when that
    is the row that is short), refreshes what depends on it and follows through the
    recipes after the commit. Each food is judged once every ``macros`` sent has been
    saved, so the same short food named twice with ``macros`` on one of them passes,
    and when several come for one food the first win. A food still short with none to
    save is refused with ``needs_macros`` naming every short food, only while
    ``strict-macros`` is on. Supplies need no numbers. Returns each food as it stands
    now.

    ``filing`` is for a write that files these foods as products: a product reads no
    fallback, so a plain food that is short on its own row takes the ``macros`` sent
    there, even when a fallback makes what it reads complete (with none sent, the
    filing itself refuses to lose them: ``refuse_lost_numbers``).

    The write that calls it must hold one transaction for the foods it resolves, this
    check and the rows it files under them, so a refusal changes nothing, and call
    ``recipe_follow.after_food_write`` once it has committed."""
    strict = await strict_macros_on(household_id)
    if not strict and all(macros is None for _, macros in wanted):
        return [food for food, _ in wanted]
    typed: dict[int, TypedMacros] = {}
    for index, (_, macros) in enumerate(wanted):
        if macros is not None:
            typed[index] = parse_macro_input(macros)
            assert_has_macros(typed[index].per100)
    ids = [food.id for food, _ in wanted if food.kind != "supply"]
    if ids:
        await lock_foods_until_stable(
            store, household_id, lambda: numbers_locks(store, household_id, ids)
        )
    changed: list[str] = []
    made = made_in(store.tx)
    for index, (food, _) in enumerate(wanted):
        if food.kind == "supply" or index not in typed:
            continue
        current, eff = await _resolved_numbers(store, household_id, food.id)
        target = current
        if filing and current.generic_food_id is None:
            if has_all_macros(current):
                continue
        else:
            # A food this write made is new to the household, so it is judged by
            # its own columns: the numbers its ingredient gave it do not stand in
            # for the ones it asks for.
            judged = current if current.id in made else eff.food
            if has_all_macros(judged):
                continue
            if eff.source == "usual" and eff.product is not None:
                target = await find_food_by_id(store, household_id, eff.product.id)
        await _save_typed_macros(store, household_id, target, typed[index])
        changed.append(target.id)
    if changed:
        await refresh_for_event(store, household_id, changed)
        recipe_follow.note_fallbacks_changed(household_id, changed)
    out: list[Food] = []
    short: dict[str, ShortFood] = {}
    for food, _ in wanted:
        if food.kind == "supply":
            out.append(food)
            continue
        current, eff = await _resolved_numbers(store, household_id, food.id)
        out.append(current)
        shown = (
            replace(eff, food=current, source="own", product=None)
            if current.id in made
            else eff
        )
        lacking = short_food_of(shown)
        if strict and lacking is not None and lacking.food_id is not None:
            short.setdefault(lacking.food_id, lacking)
    if short:
        raise needs_macros_error(_without_unsaved_ids(store.tx, list(short.values())))
    return out


async def _resolved_numbers(
    store: FoodsStore, household_id: str, food_id: str
) -> tuple[Food, EffectiveFood]:
    """A food as it stands now, and the numbers it resolves to."""
    current = await find_food_by_id(store, household_id, food_id)
    return current, (await effective_foods_by_ids(store, household_id, [food_id]))[
        food_id
    ]


async def require_numbers(
    store: FoodsStore,
    household_id: str,
    food: Food,
    macros: MacroFields | None = None,
    *,
    filing: bool = False,
) -> Food:
    """``require_numbers_all`` for one food."""
    return (
        await require_numbers_all(store, household_id, [(food, macros)], filing=filing)
    )[0]


async def foods_without_numbers(store: FoodsStore, household_id: str) -> list[Food]:
    """The live foods whose numbers resolve to fewer than the four macros, each by
    the row that is short and once, by name as the Saved list sorts it: the foods
    ``require_numbers`` would refuse with ``strict-macros`` on. A plain food short
    only because its usual product is short is listed as that product; a product
    with no usual standing is listed on its own; supplies and archived foods are
    not. Read in one statement, with no lock, whatever the household's size."""
    listed = await list_foods(store, household_id)
    catalog = {food.id: food for food in listed}
    short: dict[str, Food] = {}
    for food in listed:
        if food.kind == "supply":
            continue
        eff = effective_food(food, catalog)
        if has_all_macros(eff.food):
            continue
        row = food
        if eff.source == "usual" and eff.product is not None:
            row = catalog[eff.product.id]
        short.setdefault(row.id, row)
    return by_name_locale(sorted(short.values(), key=lambda f: f.id))


async def require_new_food_numbers(household_id: str, food: Food) -> None:
    """With ``strict-macros`` on, a food a write has just made has all four macros
    (a supply needs none): refused naming what it lacks, with no id for it, as the
    refusal rolls it back."""
    if food.kind == "supply":
        return
    if not await strict_macros_on(household_id):
        return
    lacking = tuple(k for k in MACRO_KEYS if getattr(food, k) is None)
    if lacking:
        raise needs_macros_error([ShortFood(food.name, lacking)])


async def checks_numbers(household_id: str, macros: object | None) -> bool:
    """Whether a write that names a product checks its numbers: ``strict-macros`` is
    on, or the request sent ``macros`` to save. With neither the write runs as it
    always did, and takes no lock the check needs."""
    return macros is not None or await strict_macros_on(household_id)


@dataclass(frozen=True, slots=True)
class Standing:
    """What a food's resolved numbers are: ``complete`` has all four macros, ``some``
    has at least one."""

    name: str
    complete: bool
    some: bool


async def standing_of(
    store: FoodsStore, household_id: str, food_ids: Iterable[str | None]
) -> dict[str, Standing]:
    """The resolved numbers (``effective_foods_by_ids``) of each live food of these
    ids that needs any; a supply, an archived food and an id that names none are
    left out."""
    wanted = [i for i in dict.fromkeys(food_ids) if i]
    if not wanted:
        return {}
    out: dict[str, Standing] = {}
    for food_id, eff in (
        await effective_foods_by_ids(store, household_id, wanted)
    ).items():
        food = eff.food
        if food.kind == "supply" or food.archived_at:
            continue
        out[food_id] = Standing(
            food.name,
            has_all_macros(food),
            any(getattr(food, key) is not None for key in MACRO_KEYS),
        )
    return out


type LostNumbers = Literal["product", "filing", "cleared"]


def _lost(kind: LostNumbers, was: Standing, now: Standing) -> bool:
    if kind == "cleared":
        return was.some and not now.some
    return was.complete and not now.complete


async def refuse_lost_numbers(
    store: FoodsStore,
    household_id: str,
    before: Mapping[str, Standing],
    kind: LostNumbers,
) -> None:
    """Refuses a write that took a food's numbers away, read after the write and its
    refresh in the same transaction: ``product`` is the last product with numbers
    taken off a food (``409 last_product_numbers``), ``filing`` a plain food filed as a
    product whose numbers came only from its fallback, and ``cleared`` an edit that
    cleared the last numbers a food had (both ``409 last_numbers``). The food's
    numbers were all four before and are not now (``cleared``: it had some and has
    none). The caller's transaction rolls the write back."""
    if not before:
        return
    after = await standing_of(store, household_id, before)
    for food_id, was in before.items():
        now = after.get(food_id)
        if now is None or not _lost(kind, was, now):
            continue
        if kind == "product":
            raise ApiError(
                Code.last_product_numbers,
                f"This is the last product with numbers for {now.name}.",
                food_id=food_id,
                name=now.name,
            )
        raise ApiError(
            Code.last_numbers,
            f"These are the last numbers for {now.name}.",
            food_id=food_id,
            name=now.name,
        )


def refuse_fewer_macros(current: Food, nxt: Food) -> None:
    """An edit that leaves a food with fewer of the four macros than it had is refused
    (``needs_macros`` naming the ones it would lack); the caller reads the flag.
    Clearing all four on a plain food is the one edit let through: ``refuse_lost_numbers``
    decides it once its fallback is chosen again."""
    if current.kind == "supply":
        return
    had = [k for k in MACRO_KEYS if getattr(current, k) is not None]
    left = [k for k in MACRO_KEYS if getattr(nxt, k) is not None]
    if len(left) >= len(had) or (not left and current.generic_food_id is None):
        return
    lacking = tuple(k for k in MACRO_KEYS if getattr(nxt, k) is None)
    raise needs_macros_error([ShortFood(nxt.name, lacking, current.id)])


def keep_the_basis_of_numbers_it_fills(current: Food, nxt: Food) -> None:
    """An edit that only fills nutrients the food does not have, and changes none it
    has, keeps the basis they are on, so milk per 100 ml stays per 100 ml when its
    missing macros are added: the numbers an agent types have no other basis to name
    (the tool has no field for it), and a food with no number held has none to keep.
    Any other change to a number resets it, as it always did. It holds on every path
    that edits a food, with ``strict-macros`` on or off."""
    if nxt.nutrition_basis is not None or current.nutrition_basis is None:
        return
    held = [key for key in _PATCH_NUTRIENTS if getattr(current, key) is not None]
    if held and all(getattr(nxt, key) == getattr(current, key) for key in held):
        nxt.nutrition_basis = current.nutrition_basis


@dataclass(frozen=True, slots=True)
class ByHand:
    name: str
    basis: str
    serving_amount: str | float | None
    serving_unit: str | None
    calories: str | float | None
    protein_g: str | float | None
    carbs_g: str | float | None
    fat_g: str | float | None
    barcode: str | None
    purchase: UsualPurchase | None
    created_by: str | None
    kind: FoodKind = "food"


async def add_usual_by_hand(
    store: FoodsStore, household_id: str, entry: ByHand, notify: Notify | None
) -> Food:
    """``addUsualByHand``: a name, its four macros and the basis they are per. A
    plain food of that name is reused (missing macros filled, equal ones kept,
    different ones refuse; the macros it fills are typed numbers, so an
    ``openfoodfacts`` or unsourced food ends ``manual`` and a quick log's mark goes);
    an optional barcode is attached. Returns the food."""
    name = collapse_spaces(entry.name or "")
    if not name:
        raise UsualInputError("Enter a food name.", "name")
    typed = parse_macro_input(entry)
    assert_has_macros(typed.per100)
    per100, basis, serving = typed.per100, typed.basis, typed.serving
    purchase = (
        await parse_usual_purchase(store, household_id, entry.purchase)
        if entry.purchase is not None
        else UsualPurchase()
    )
    barcode: str | None = None
    if entry.barcode is not None and js_trim(entry.barcode) != "":
        barcode = food_source.normalize_barcode(entry.barcode)
        if not barcode:
            raise UsualInputError(
                "That is not a barcode. Barcodes are 8 to 14 digits.", "barcode"
            )
    catalog = await list_foods(store, household_id)
    existing = await find_plain_food_by_name(
        store, household_id, entry.kind, name, catalog
    )
    if existing is not None:
        # The food this rewrites, at step 0 before the store below, then read again:
        # a store delete clearing its usual store meanwhile is not written back.
        locked = existing.id

        async def plan() -> dict[str, FoodLock]:
            # With its products (``key share``): any of them can be the pick.
            locks: dict[str, FoodLock] = {locked: "no key update"}
            locks = await with_plain_foods(store, household_id, locks)
            return locks

        await lock_foods_until_stable(store, household_id, plan)
        existing = await get_food(store, household_id, existing.id)
        if existing is None or existing.archived_at:
            raise FoodsInputError("Unknown food.")
    if existing is not None and existing.generic_food_id:
        raise UsualInputError(
            f"{existing.name} is a product of another food. Pick a different name.",
            "name",
        )
    if barcode:
        try:
            await assert_barcode_free(
                store, household_id, barcode, existing.id if existing else None
            )
        except UsualInputError:
            raise
        except FoodsInputError as err:
            raise UsualInputError(str(err.detail), "barcode") from err
    stamp = iso_now()
    is_new = notify is not None and (
        existing is None or not await is_usual_food(store, household_id, existing)
    )
    store_given = purchase.usual_store_id is not ABSENT
    amount_given = purchase.usual_amount is not ABSENT
    if store_given:
        await hold_usual_store(store, household_id, purchase.usual_store_id)
    if existing is None:
        food = await insert_food(
            store,
            new_food(
                household_id,
                entry.kind,
                name,
                nutrition_basis=basis,
                **per100,
                serving=serving,
                nutrition_source="manual",
                usual_store_id=purchase.usual_store_id if store_given else None,
                usual_amount=purchase.usual_amount if amount_given else None,
                usual_added_at=stamp,
                created_by=entry.created_by,
            ),
        )
    else:
        stored = [key for key, _f, _l in _MACROS if getattr(existing, key) is not None]
        if stored:
            stored_basis = existing.nutrition_basis or "100g"
            same = stored_basis == basis and all(
                _same_macro(float(getattr(existing, key)), per100[key])
                for key in stored
            )
            if not same:
                raise UsualInputError(
                    f"{existing.name} is already in your foods with different "
                    "nutrition. Use that food, or change its nutrition in Items "
                    "first.",
                    None,
                )
        changes: dict[str, Any] = {"usual_added_at": stamp, "updated_at": stamp}
        if len(stored) < len(_MACROS):
            for key, _f, _l in _MACROS:
                if getattr(existing, key) is None:
                    changes[key] = per100[key]
            changes["nutrition_basis"] = basis
            # Typed numbers are a person's, as an edit of numbers is: a food from Open
            # Food Facts that takes them stops following it, and a quick log's mark
            # goes (what it takes is per 100, not per serving).
            changes["quick_logged"] = False
            if existing.nutrition_source in (None, "openfoodfacts"):
                changes["nutrition_source"] = "manual"
        if serving is not None and existing.serving is None:
            changes["serving"] = serving
        if store_given:
            changes["usual_store_id"] = purchase.usual_store_id
        if amount_given:
            changes["usual_amount"] = purchase.usual_amount
        saved = await write_food(store, replace(existing, **changes))
        if saved is None:
            raise FoodsInputError("Unknown food.")
        # A quick log's mark that goes with the numbers it is given is read by the
        # match by name.
        await settle_concept(store, household_id, existing, saved)
        food = saved
        if len(stored) < len(_MACROS):
            # Typed numbers end the food's use of a stored fallback; held already,
            # at step 0 above.
            await refresh_for_event(store, household_id, [food.id])
    if barcode:
        await file_barcode(store, household_id, barcode, food.id)
    if is_new:
        await announce_new_usual(notify, food, None)
    return food


def scan_out(scan: Scan) -> Mapping[str, Any]:
    return {
        "kind": scan.kind,
        "code": scan.code,
        "product_id": scan.product_id,
        "lookup_failed": scan.lookup_failed,
    }


# ---------------------------------------------------------------------------
# The web's product page, barcode pages, Possible duplicates and Saved bulk
# delete: ``loadProductScoreSection``, the ``/foods/by-barcode/:code``
# routes, ``mergeFoodPair`` and the foods half of ``deleteSavedItems``.


async def product_page_score(
    actor: Actor,
    household_id: str,
    food: Food,
    viewer_id: str,
    settings: ps.ViewerScoreSettings,
    shows_alcohol: bool,
) -> dict[str, Any] | None:
    """``loadProductScoreSection``: the viewer's weights (``settings``, which the page
    has read), and each member's check from the catalog row alone (no Open Food Facts
    read), with only the viewer's day held against their goals. ``None`` when the
    food has too little to score."""
    async with run(actor) as tx:
        quality = ps.score_quality_from(food.off_quality)
        if quality is None:
            return None
        if ps.score_product(quality, settings.weights).label == ps.NOT_ENOUGH_DATA:
            return None
        members = await _rate_members(tx, household_id, None)
    remaining = await _member_remaining(actor, viewer_id, shows_alcohol)
    sugar_g, saturated_fat_g = _per_100g_sugars_of(food)
    rated = RatedProduct(
        product={
            "food_id": food.id,
            "barcode": None,
            "name": food.name,
            "brand": food.brand,
        },
        quality=quality,
        sugar_g=sugar_g,
        saturated_fat_g=saturated_fat_g,
        off_levels=food.off_nutrient_levels,
        check=product_check_from_food(food),
    )
    checked = [(m, remaining if m.id == viewer_id else {}) for m in members]
    out = rate_product_output(rated, checked, settings.preset, settings.weights)
    for row, (member, left) in zip(out["checks"], checked, strict=True):
        notices = ps.check_product_for_member(rated.check, member, left)
        row["short_reason"] = ps.member_reason_short(notices)
    return out


class BarcodeInputError(FoodsInputError):
    """A barcode that is not 8 to 14 digits (``field``: ``barcode``): the web draws
    its Invalid barcode page."""

    def __init__(self) -> None:
        super().__init__("Enter 8\u201314 digits.")
        self.ext = {"field": "barcode"}


def _barcode_or_refuse(raw: str) -> str:
    normalized = food_source.normalize_barcode(raw)
    if not normalized:
        raise BarcodeInputError
    return normalized


def barcode_lock_key(household_id: str, barcode: str) -> str:
    """One household's opens and adds of one barcode wait for each other, so two
    tabs (or a double tap) make one food, not two."""
    return f"barcode:{household_id}:{barcode}"


@dataclass(frozen=True, slots=True)
class BarcodeOpened:
    """What a scanned barcode opens: a food (found or made from Open Food Facts),
    ``unknown``, or ``lookup_failed`` with the failure's words."""

    outcome: Literal["food", "unknown", "lookup_failed"]
    barcode: str
    food_id: str | None = None
    error: str | None = None


async def open_barcode(actor: Actor, household_id: str, raw: str) -> BarcodeOpened:
    """``GET /foods/by-barcode/:code``: the local copy first; a hit opens the
    household's food for the barcode, made from the hit when there is none."""
    normalized = _barcode_or_refuse(raw)
    try:
        hit = await food_source.lookup_barcode(normalized)
    except Exception as err:
        return BarcodeOpened(
            "lookup_failed",
            normalized,
            error=food_source.lookup_failure_text(err),
        )
    if hit is None:
        return BarcodeOpened("unknown", normalized)
    filled: list[str] = []
    async with run(actor) as tx:
        await advisory_xact_lock(tx, barcode_lock_key(household_id, normalized))
        food = await find_or_create_food_by_barcode(
            FoodsStore(tx), household_id, normalized, filled=filled
        )
    # A food Open Food Facts filled (its nutrition) moves the recipes that read it.
    await recipe_follow.after_food_write(actor, household_id, filled)
    return BarcodeOpened("food", normalized, food_id=food.id)


async def add_barcode_food(
    store: FoodsStore, household_id: str, raw: str, name: str
) -> tuple[str, str]:
    """``POST /foods/by-barcode/:code``: the food the barcode already names, else the
    food by that name (made when new) with the barcode filed under it. Returns the
    food's id and the barcode."""
    normalized = _barcode_or_refuse(raw)
    await advisory_xact_lock(store.tx, barcode_lock_key(household_id, normalized))
    existing = await store.get_barcode_food_id(household_id, normalized)
    if existing:
        return existing, normalized
    food = await find_or_create_manual_food(store, household_id, "food", name)
    await file_barcode(store, household_id, normalized, food.id)
    return food.id, normalized


async def duplicate_pairs(
    store: FoodsStore, household_id: str, dismissed: set[str]
) -> tuple[list[PossibleDuplicate], dict[str, int]]:
    """The Possible duplicates pages: the pairs nobody has kept separate, and how
    many rows use each food (``loadDuplicatesData``)."""
    named = [food_from_row(row) for row in await store.list_food_names(household_id)]
    full = await foods_by_ids(store, household_id, _duplicate_group_ids(named))
    listed = [full.get(food.id, food) for food in named]
    aliases = await store.list_all_aliases(household_id)
    barcoded = await store.list_barcoded_food_ids(household_id)
    refs = await store.count_food_refs(household_id)
    pairs = possible_duplicates(listed, aliases, barcoded, dismissed, refs)
    paired = {food.id for p in pairs for food in (p.subject, p.related)}
    full |= await foods_by_ids(store, household_id, paired - full.keys())
    return [
        PossibleDuplicate(
            full.get(p.subject.id, p.subject), full.get(p.related.id, p.related), p.rule
        )
        for p in pairs
    ], refs


def _duplicate_group_ids(foods: Sequence[Food]) -> list[str]:
    """The foods ``duplicate_merges`` compares field by field: the live plain
    foods sharing a loose name (and brand) with another. Every other food needs
    only what ``list_food_names`` reads."""
    groups: dict[tuple[str, str, str, str | None], list[str]] = {}
    for row in foods:
        if row.archived_at is not None or row.generic_food_id is not None:
            continue
        loose = loose_food_key(row.name)
        if loose:
            key = (row.household_id, row.kind, loose, duplicate_brand_key(row.brand))
            groups.setdefault(key, []).append(row.id)
    return [i for ids in groups.values() if len(ids) >= 2 for i in ids]


MERGE_PAIR_PICK_FIELDS = (
    "calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g",
    "alcohol_g", "caffeine_mg", "grams_per_each", "grams_per_ml", "default_unit",
)  # fmt: skip
_MERGE_PICK_NUTRITION = frozenset(_PATCH_NUTRIENTS)


def _merge_pick_value(food: Food, wire: str) -> Any:
    if wire == "default_unit":
        return ledger_default_unit(food)
    return getattr(food, wire)


def merge_pick_conflicts(a: Food, b: Food) -> list[str]:
    """``mergePickFieldsConflict``: the fields the two foods disagree on, which the
    compare page asks about. Nutrition counts only when both have some."""
    both = has_any_nutrient(a) and has_any_nutrient(b)
    out: list[str] = []
    for wire in MERGE_PAIR_PICK_FIELDS:
        if wire == "default_unit":
            if ledger_default_unit(a) != ledger_default_unit(b):
                out.append(wire)
            continue
        va, vb = getattr(a, wire), getattr(b, wire)
        if wire in _MERGE_PICK_NUTRITION:
            if both and va != vb:
                out.append(wire)
            continue
        if va is not None and vb is not None and va != vb:
            out.append(wire)
    return out


def _merge_pair_patch(keep: Food, drop: Food, picks: Mapping[str, str]) -> FoodPatch:
    """``buildMergePairPatch``: each disagreeing field from the food picked for it
    (the kept one when none is); a pick naming neither food is refused."""
    patch = FoodPatch()
    conflicts = merge_pick_conflicts(keep, drop)
    both = has_any_nutrient(keep) and has_any_nutrient(drop)
    nutrition = [w for w in conflicts if w in _MERGE_PICK_NUTRITION]
    for wire in conflicts:
        pick = picks.get(wire)
        if pick is not None and pick not in (keep.id, drop.id):
            raise FoodsInputError("Invalid field pick.")
        source = drop if pick == drop.id else keep
        value = _merge_pick_value(source, wire)
        setattr(patch, wire, str(value) if wire == "default_unit" else value)
    if both and nutrition and all(picks.get(w) == drop.id for w in nutrition):
        patch.nutrition_source = drop.nutrition_source
    return patch


def _basis_after_picks(
    keep: Food, drop: Food, picks: Mapping[str, str]
) -> NutritionBasis | None:
    """``basisAfterPicks``: values picked from two foods per different amounts would
    be per neither, so they are refused."""
    if basis_of(keep) == basis_of(drop):
        return keep.nutrition_basis
    conflicts = [
        w for w in merge_pick_conflicts(keep, drop) if w in _MERGE_PICK_NUTRITION
    ]
    if not conflicts:
        return keep.nutrition_basis
    from_drop = [w for w in conflicts if picks.get(w) == drop.id]
    if not from_drop:
        return keep.nutrition_basis
    if len(from_drop) == len(conflicts):
        return drop.nutrition_basis
    raise FoodsInputError(
        "Pick the nutrition from one food: the two are per different amounts."
    )


def _same_off_numbers(a: Food, b: Food, keys: Sequence[str] = OFF_FILL_KEYS) -> bool:
    """Whether the numbers named (the seven OFF fills unless told otherwise) and the
    amount they are per are the same."""
    if basis_of(a) != basis_of(b):
        return False
    return all(getattr(a, key) == getattr(b, key) for key in keys)


def _source_after_pair_picks(
    keep: Food, drop: Food, picked: Food, patch: FoodPatch
) -> str | None:
    """The source of the kept food once the picks are in (``picked`` is the kept food
    with them).

    Its numbers left as they were: it keeps its source, whatever it is, as an edit of
    anything but those numbers does. Its numbers now those of the dropped food, an
    ``openfoodfacts`` one on the kept food's own product: ``openfoodfacts``, so it
    follows (a merge keeps the kept food's ``off_source_id`` and never takes the
    dropped one's). Any other pick changed the numbers, which makes an
    ``openfoodfacts`` food ``manual``, as an edit of them does. Any other food takes
    the dropped one's source (``manual`` for ``openfoodfacts``) when every number that
    differed was picked from it, and keeps its own otherwise.

    On an ``openfoodfacts`` food the caffeine, which OFF never gives, counts among
    those numbers: a pick of it is a typed number, as an edit of it is.

    Numbers a merge fills in later, for a food with none (``merged_food_fields``),
    are no pick and change nothing here."""
    keys = _PATCH_NUTRIENTS
    if keep.nutrition_source != "openfoodfacts":
        keys = OFF_FILL_KEYS
    if _same_off_numbers(picked, keep, keys):
        return keep.nutrition_source
    if (
        drop.nutrition_source == "openfoodfacts"
        and keep.off_source_id is not None
        and drop.off_source_id == keep.off_source_id
        and _same_off_numbers(picked, drop, keys)
    ):
        return "openfoodfacts"
    source = (
        patch.nutrition_source
        if patch.given("nutrition_source")
        else keep.nutrition_source
    )
    return "manual" if source == "openfoodfacts" else source


async def merge_food_pair(
    store: FoodsStore,
    household_id: str,
    keep_id: str,
    drop_id: str,
    picks: Mapping[str, str],
) -> Food:
    """``mergeFoodPair``: the kept food takes the picked values, then ``merge_foods``
    moves everything of the dropped one onto it. Both rows are locked first, so a
    second submit of the same merge waits and then finds the dropped food gone."""
    if keep_id == drop_id:
        raise FoodsInputError("Pick two different foods to merge.")
    await lock_merge(store, household_id, keep_id, drop_id)
    keep = await find_food_by_id(store, household_id, keep_id)
    drop = await get_food(store, household_id, drop_id)
    if drop is None or drop.archived_at:
        raise FoodsInputError("Unknown food.")
    assert_mergeable(keep, drop, await list_foods(store, household_id))
    patch = _merge_pair_patch(keep, drop, picks)
    nxt = await build_food_update(store, household_id, keep.id, patch, typed=False)
    nxt.nutrition_basis = _basis_after_picks(keep, drop, picks)
    nxt.nutrition_source = _source_after_pair_picks(keep, drop, nxt, patch)
    if basis_of(nxt) != basis_of(keep):
        nxt.saturated_fat_g = drop.saturated_fat_g
    nxt.quick_logged = _mark_after_pair_picks(keep, drop, picks)
    await write_food(store, nxt)
    await settle_concept(store, household_id, keep, nxt)
    return await merge_foods(store, household_id, keep.id, drop.id, picked=True)


def _mark_after_pair_picks(keep: Food, drop: Food, picks: Mapping[str, str]) -> bool:
    """The mark of the kept food once the picks are in. A quick log's numbers are per
    serving, so the mark follows the four macros: a pick of any of them from the other
    food gives the kept food that food's mark (none when it is an ordinary food). A
    pick of only fiber, sugar, alcohol or caffeine leaves the mark as it was, whichever
    food is kept. The weight for one piece does not follow the numbers: the kept
    food's own stays unless the other's is picked (``merge_foods`` fills an empty
    one)."""
    conflicts = merge_pick_conflicts(keep, drop)
    if any(w in MACRO_KEYS and picks.get(w) == drop.id for w in conflicts):
        return drop.quick_logged
    return keep.quick_logged


BULK_MAX_IDS = 200
BULK_STALE = "Some of those are no longer there. Reload the page and select again."


def bulk_lock_key(household_id: str, action: str) -> str:
    """``bulkLockKey``: the web's TS batches take the same lock, so a mixed batch
    still on TS and a foods batch here wait for each other."""
    return f"bulk:{household_id}:{action}"


_UUID_SHAPE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def parse_bulk_ids(raw: Sequence[str]) -> list[str]:
    """``parseBulkIds``: each id once, in order; anything that is not a uuid fails
    the whole batch."""
    ids: list[str] = []
    for value in raw:
        trimmed = js_trim(value)
        if not _UUID_SHAPE.fullmatch(trimmed):
            raise FoodsInputError("That selection is not valid.")
        if trimmed not in ids:
            ids.append(trimmed)
    if not ids:
        raise FoodsInputError("Select at least one item.")
    if len(ids) > BULK_MAX_IDS:
        raise FoodsInputError(f"Select {BULK_MAX_IDS} items or fewer at a time.")
    return ids


def archived_family(rows: Iterable[Food]) -> list[str]:
    """Each food a batch archives and the plain food it is filed under, read before
    the archive unfiles it: the recipes that read a plain food through its usual
    product are found by the plain food once the product has left it."""
    out: list[str] = []
    for row in rows:
        out.append(row.id)
        if row.generic_food_id:
            out.append(row.generic_food_id)
    return list(dict.fromkeys(out))


async def archive_order(
    household_id: str, food_ids: Sequence[str], rows: Mapping[str, Food]
) -> list[str]:
    """The order a batch archives its foods in: as picked, but with ``strict-macros``
    on a plain food goes before the products filed under it (the Saved bulk delete,
    with or without recipes). With it archived, taking its products out leaves nothing
    to refuse, as archiving it alone; a product first would be refused as the last one
    with numbers."""
    if not await strict_macros_on(household_id):
        return list(food_ids)
    return sorted(
        food_ids, key=lambda food_id: rows[food_id].generic_food_id is not None
    )


async def archive_saved_foods(
    store: FoodsStore, household_id: str, raw_ids: Sequence[str]
) -> tuple[Literal["applied", "already"], int, list[str]]:
    """The foods half of ``deleteSavedItems``: each food archived as its row's Delete
    does. A food already archived counts as done, so a repeat answers ``already``;
    a batch that mixes work with foods that are gone is refused whole. The third
    answer names the foods the archive touched and the plain foods they were filed
    under (``archived_family``), for the caller to tell the recipes once it commits."""
    food_ids = parse_bulk_ids(raw_ids)
    await advisory_xact_lock(store.tx, bulk_lock_key(household_id, "saved-delete"))

    # The batch and the foods linked to it, all at step 0 before the read the plan
    # comes from: a food merged away meanwhile then reads as archived (done).
    # The plain foods each archive refreshes the fallback of are in it too (an
    # archived product's plain food), so no ``update_food`` below takes one late.
    async def plan() -> dict[str, FoodLock]:
        locks = await archive_locks(store, household_id, food_ids)
        locks = await with_plain_foods(store, household_id, locks)
        return locks

    await lock_foods_until_stable(store, household_id, plan)
    rows = await foods_by_ids(store, household_id, list(food_ids))
    todo: list[str] = []
    unknown = 0
    for food_id in food_ids:
        food = rows.get(food_id)
        if food is None:
            unknown += 1
        elif food.archived_at is None:
            todo.append(food_id)
    if not todo:
        return "already", 0, []
    if unknown:
        raise FoodsInputError(BULK_STALE)
    touched = archived_family(rows[food_id] for food_id in todo)
    for food_id in await archive_order(household_id, todo, rows):
        await update_food(store, household_id, food_id, FoodPatch(archived=True))
    return "applied", len(todo), touched


__all__ = [
    "ByHand",
    "Scan",
    "UsualInputError",
    "add_usual_by_hand",
    "add_usual_from_product",
    "collapse_spaces",
    "find_plain_food_by_name",
    "is_plain_food_row",
    "resolve_scan",
    "scan_out",
]


async def barcode_food_ids(
    tx: Tx, household_id: str, barcodes: Sequence[str]
) -> dict[str, str]:
    """Which live food each of these barcodes is filed under."""
    return await FoodsStore(tx).get_barcode_food_ids(household_id, barcodes)


# The foods the follow-up of a merge or an undo chooses a fallback for (the recipes
# domain installs its own, the same way).
recipe_follow.register_fallbacks(refresh_after_commit)
