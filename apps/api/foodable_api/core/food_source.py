"""Open Food Facts from the local copy (``off_products``).

A barcode lookup or a name search reads that copy. Until a full import has
finished, both raise ``OffCopyNotReadyError``; a read that fails (a timeout, a
database error) raises ``OffReadError``. A miss is ``None``. The kitchen and
nutrition domains look barcodes up too, so this lives in ``core``.
"""

import json
import logging
import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import psycopg

from foodable_api.core import clock
from foodable_api.core.actor import SystemActor
from foodable_api.core.db import Tx, run
from foodable_api.core.js_date import iso_string
from foodable_api.core.js_number import math_round, number_to_string, to_js_string
from foodable_api.core.js_text import JS_WHITESPACE, js_trim

type FoodResult = dict[str, Any]

log = logging.getLogger("foodable.food_source")
MIN_OFF_QUERY_CHARS = 3
MAX_OFF_QUERY_CHARS = 100
LOOKUP_TIMEOUT_MS = 2000
STILL_LOADING = (
    "The product database is still loading. Try again later, or add the food by name."
)
READ_FAILED = (
    "The product database could not be read just now. Try again in a moment, or "
    "add the food by name."
)
_NUTRIENT_IDS = (
    "energy-kcal",
    "proteins",
    "carbohydrates",
    "fat",
    "saturated-fat",
    "fiber",
    "sugars",
    "alcohol",
)
_CANNED_FILE = re.compile(r"product-([0-9]+)\.json\Z")
PARITY_OFF_DIR_ENV = "FOODABLE_PARITY_OFF_DIR"
SOURCE_OFF = "openfoodfacts"


def now_iso() -> str:
    """``new Date().toISOString()`` on the api's clock."""
    return iso_string(clock.now_ms())


# ---------------------------------------------------------------------------
# Reading an OFF product (``normalizeOFFProduct``)


def normalize_barcode(raw: str | None) -> str | None:
    """The digits of a barcode, when there are 8 to 14 of them."""
    digits = "".join(ch for ch in (raw or "") if "0" <= ch <= "9")
    return digits if 8 <= len(digits) <= 14 else None


def off_key(barcode: str) -> str:
    """OFF's stored code for a household barcode of digits (``normalize_code_zeroes``)."""
    stripped = barcode.lstrip("0")
    if not stripped:
        return "00000000"
    if len(stripped) < 13:
        stripped = stripped.zfill(13)
    if len(stripped) == 13 and stripped.startswith("00000"):
        return stripped[-8:]
    return stripped


_FLOAT_PREFIX = re.compile(
    f"[{re.escape(JS_WHITESPACE)}]*"
    r"([+-]?(?:Infinity|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?))"
)


def _parse_float(text: str) -> float:
    """``parseFloat``: the longest leading decimal literal, NaN when none."""
    found = _FLOAT_PREFIX.match(text)
    if not found:
        return math.nan
    body = found.group(1)
    if body.endswith("Infinity"):
        return -math.inf if body.startswith("-") else math.inf
    return float(body)


def num(value: object) -> float | None:
    """An OFF nutriment as a finite number to one decimal, or ``None``."""
    if isinstance(value, str):
        n = _parse_float(value)
    elif isinstance(value, bool) or not isinstance(value, int | float):
        return None
    else:
        n = float(value)
    if not math.isfinite(n):
        return None
    return math_round(n * 10) / 10


def _text(value: object) -> str:
    """``String(value ?? "")`` (a list joins its items, an object is
    ``[object Object]``)."""
    return "" if value is None else to_js_string(value)


def normalize_nutriscore(value: object) -> str | None:
    grade = js_trim(_text(value)).lower()
    return grade if grade in ("a", "b", "c", "d", "e") else None


def normalize_nova(value: object) -> int | None:
    group = _parse_float(value) if isinstance(value, str) else value
    if isinstance(group, bool) or not isinstance(group, int | float):
        return None
    return int(group) if group in (1, 2, 3, 4) else None


def normalize_ecoscore(value: object, alt: object = None) -> str | None:
    if value is not None and js_trim(_text(value)) != "":
        raw = value
    elif alt is not None and js_trim(_text(alt)) != "":
        raw = alt
    else:
        return None
    grade = js_trim(_text(raw)).lower()
    if grade == "a+":
        grade = "a-plus"
    return grade if grade in ("a-plus", "a", "b", "c", "d", "e", "f") else None


def _tag_array(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    out: list[str] = []
    for item in value:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, str):
            continue
        tag = js_trim(item).lower()
        if tag and tag not in out:
            out.append(tag)
    return out


def quality_from_off(product: Mapping[str, Any], fetched_at: str) -> dict[str, Any]:
    return {
        "nutriscore_grade": normalize_nutriscore(product.get("nutriscore_grade")),
        "nova_group": normalize_nova(product.get("nova_group")),
        "ecoscore_grade": normalize_ecoscore(
            product.get("ecoscore_grade"), product.get("environmental_score_grade")
        ),
        "additives_tags": _tag_array(product.get("additives_tags")),
        "allergens_tags": _tag_array(product.get("allergens_tags")),
        "traces_tags": _tag_array(product.get("traces_tags")),
        "ingredients_analysis_tags": _tag_array(
            product.get("ingredients_analysis_tags")
        ),
        "labels_tags": _tag_array(product.get("labels_tags")),
        "fetched_at": fetched_at,
    }


def nutrient_levels(raw: object) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, str] = {}
    for key, value in raw.items():  # pyright: ignore[reportUnknownVariableType]
        if isinstance(value, str) and js_trim(value).lower() in (
            "low",
            "moderate",
            "high",
        ):
            out[str(key)] = js_trim(value).lower()  # pyright: ignore[reportUnknownArgumentType]
    return out or None


def _serving_volume_ml(product: Mapping[str, Any]) -> float | None:
    if js_trim(_text(product.get("serving_quantity_unit"))).lower() != "ml":
        return None
    ml = num(product.get("serving_quantity"))
    return ml if ml is not None and ml > 0 else None


ETHANOL_DENSITY_G_PER_ML = 0.789


def _alcohol_grams(
    product: Mapping[str, Any], n: Mapping[str, Any], has_serving: bool
) -> float | None:
    if not has_serving:
        return None
    unit = n.get("alcohol_unit")
    if not isinstance(unit, str) or js_trim(unit).lower() != "% vol":
        return None
    raw = n.get("alcohol_serving")
    if raw is None:
        raw = n.get("alcohol_100g")
    if raw is None:
        raw = n.get("alcohol")
    abv = num(raw)
    if abv is None or abv < 0 or abv > 100:
        return None
    ml = _serving_volume_ml(product)
    if ml is None:
        return None
    grams = math_round(ml * (abv / 100) * ETHANOL_DENSITY_G_PER_ML * 100) / 100
    return num(grams)


def _basis(product: Mapping[str, Any]) -> str:
    per = js_trim(_text(product.get("nutrition_data_per"))).lower()
    if per in ("100ml", "100g"):
        return per
    return "100ml" if _serving_volume_ml(product) is not None else "100g"


def normalize_off_product(
    product: Mapping[str, Any], barcode: str, fetched_at: str
) -> FoodResult:
    n_raw = product.get("nutriments")
    n: Mapping[str, Any] = (
        cast("Mapping[str, Any]", n_raw) if isinstance(n_raw, dict) else {}
    )
    serving_size = product.get("serving_size")
    has_serving = _js_truthy(serving_size) and n.get("energy-kcal_serving") is not None

    def pick(serving_key: str, hundred_key: str) -> float | None:
        return num(n.get(serving_key) if has_serving else n.get(hundred_key))

    name = product.get("product_name")
    brands = product.get("brands")
    brand = js_trim(brands.split(",")[0]) if isinstance(brands, str) else ""
    unit = product.get("serving_quantity_unit")
    return {
        "name": (js_trim(name) if isinstance(name, str) else "")
        or f"Product {barcode}",
        "brand": brand or None,
        "serving": js_trim(_text(serving_size)) if has_serving else "100 g",
        "serving_size": (js_trim(serving_size) if isinstance(serving_size, str) else "")
        or None,
        "serving_quantity": num(product.get("serving_quantity")),
        "serving_quantity_unit": _text(unit) if _js_truthy(unit) else None,
        "calories": pick("energy-kcal_serving", "energy-kcal_100g"),
        "protein_g": pick("proteins_serving", "proteins_100g"),
        "carbs_g": pick("carbohydrates_serving", "carbohydrates_100g"),
        "fat_g": pick("fat_serving", "fat_100g"),
        "fiber_g": pick("fiber_serving", "fiber_100g"),
        "sugar_g": pick("sugars_serving", "sugars_100g"),
        "saturated_fat_g": pick("saturated-fat_serving", "saturated-fat_100g"),
        "per_100": {
            "calories": num(n.get("energy-kcal_100g")),
            "protein_g": num(n.get("proteins_100g")),
            "carbs_g": num(n.get("carbohydrates_100g")),
            "fat_g": num(n.get("fat_100g")),
            "fiber_g": num(n.get("fiber_100g")),
            "sugar_g": num(n.get("sugars_100g")),
            "saturated_fat_g": num(n.get("saturated-fat_100g")),
            "alcohol_g": None,
        },
        "nutrition_basis": _basis(product),
        "nutrient_levels": nutrient_levels(product.get("nutrient_levels")),
        "alcohol_g": _alcohol_grams(product, n, has_serving),
        "nutriscore_grade": normalize_nutriscore(product.get("nutriscore_grade")),
        "nova_group": normalize_nova(product.get("nova_group")),
        "quality": quality_from_off(product, fetched_at),
        "source": f"off:{barcode}",
        "source_name": SOURCE_OFF,
        "barcode": barcode,
        **(
            {"allergens_tags": product["allergens_tags"]}
            if "allergens_tags" in product
            else {}
        ),
    }


def usable_food(food: FoodResult) -> FoodResult | None:
    """A stub product with none of the four core macros is a miss."""
    if all(food.get(k) is None for k in ("calories", "protein_g", "carbs_g", "fat_g")):
        return None
    return food


class OffLookupError(RuntimeError):
    """A lookup in the local copy could not answer. Its message is the words a
    caller shows; a route answers it as ``lookup_failed``."""


class OffCopyNotReadyError(OffLookupError):
    """The local copy has not finished a full import for the configured region."""

    def __init__(self) -> None:
        super().__init__(STILL_LOADING)


class OffReadError(OffLookupError):
    """Reading the copy failed (a timeout, a database error) after it was ready."""

    def __init__(self) -> None:
        super().__init__(READ_FAILED)


def lookup_failure_text(err: BaseException) -> str:
    """What a caller shows for a failed lookup: the copy's own words, else
    ``READ_FAILED``."""
    return str(err) if isinstance(err, OffLookupError) else READ_FAILED


def _serving_unit_matches(per: str, unit: object) -> bool:
    text = js_trim(_text(unit)).lower()
    if per == "100g":
        return text in ("", "g")
    if per == "100ml":
        return text == "ml"
    return False


def _mapping(value: object) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return cast("dict[str, Any]", value)
    return None


def _adapt_off_product(product: Mapping[str, Any]) -> dict[str, Any]:
    """Flat nutriments for ``normalize_off_product``. A row without an aggregated
    set keeps the nutriments it already has."""
    copied = dict(product)
    name = copied.get("product_name")
    if not isinstance(name, str) or not js_trim(name):
        english = copied.get("product_name_en")
        if isinstance(english, str) and js_trim(english):
            copied["product_name"] = english
    nutrition = _mapping(copied.get("nutrition"))
    aggregated = (
        _mapping(nutrition.get("aggregated_set")) if nutrition is not None else None
    )
    if aggregated is None:
        return copied
    blocks = _mapping(aggregated.get("nutrients")) or {}
    per = aggregated.get("per")
    per_text = js_trim(per).lower() if isinstance(per, str) else ""
    if per_text in ("100g", "100ml"):
        copied["nutrition_data_per"] = per_text
    quantity = num(copied.get("serving_quantity"))
    factor: float | None = None
    if (
        quantity is not None
        and quantity > 0
        and _serving_unit_matches(per_text, copied.get("serving_quantity_unit"))
    ):
        factor = quantity / 100
    nutriments: dict[str, Any] = {}
    for nutrient_id in _NUTRIENT_IDS:
        block = _mapping(blocks.get(nutrient_id))
        if block is None:
            continue
        unit = block.get("unit")
        if nutrient_id == "alcohol" and isinstance(unit, str):
            nutriments["alcohol_unit"] = unit
        value = num(block.get("value"))
        if value is None:
            continue
        nutriments[f"{nutrient_id}_100g"] = value
        if factor is not None:
            nutriments[f"{nutrient_id}_serving"] = value * factor
    copied["nutriments"] = nutriments
    return copied


def food_from_off_row(product: Mapping[str, Any], barcode: str) -> FoodResult | None:
    """One stored OFF document, through the adapter and ``normalize_off_product``."""
    return usable_food(
        normalize_off_product(_adapt_off_product(product), barcode, now_iso())
    )


def _is_finite(row: FoodResult) -> bool:
    """Whether every number a normalized product holds is finite: ``num`` rounds
    ``1.7e308`` to infinity, which no answer can carry."""
    numbers = [*row.values(), *cast("dict[str, Any]", row["per_100"]).values()]
    return all(not isinstance(v, float) or math.isfinite(v) for v in numbers)


def off_fallback_row(document: object, code: str) -> FoodResult | None:
    """A food's stored OFF fallback read as a lookup of its code reads a row: the
    kept fields of the document (what ``off_products.product`` holds, a JSON text or
    the parsed object), through the adapter and ``normalize_off_product``. ``None``
    for anything that is not an object, and for a document that cannot be read as a
    product, whatever is wrong with it (a number too big for a float, a value nested
    past the stack, a number that rounds to infinity): the stored copy is OFF's data,
    and one odd document must not fail every read of the household's catalog. No
    ``usable_food`` filter: the caller says what numbers it needs, and a row that lost
    a macro still reads as the numbers it kept. ``fetched_at`` is empty: nothing reads
    when a stored row was fetched."""
    try:
        parsed = _product_dict(document)
        if parsed is None:
            return None
        row = normalize_off_product(_adapt_off_product(parsed), code, "")
    except Exception:
        # Whatever raised, the document does not read as a product: no fallback.
        return None
    if not _is_finite(row):
        return None
    return row


def _like_needle(text: str) -> str:
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _search_text(query: str) -> str | None:
    text = js_trim(query)[:MAX_OFF_QUERY_CHARS]
    if len(text) < MIN_OFF_QUERY_CHARS or "\x00" in text:
        return None
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if not any(ch.isalnum() for ch in text):
        return None
    return text


def _product_dict(value: object) -> Mapping[str, Any] | None:
    if isinstance(value, str):
        parsed: object = json.loads(value)
        value = parsed
    if isinstance(value, dict):
        return cast("Mapping[str, Any]", value)
    return None


class LocalOffFoodSource:
    """Products from the local Open Food Facts copy. No HTTP and no cache."""

    async def product(self, barcode: str) -> FoodResult | None:
        digits = normalize_barcode(barcode)
        if digits is None:
            return None
        try:
            async with run(SystemActor(), timeout_ms=LOOKUP_TIMEOUT_MS) as tx:
                await _require_ready(tx)
                found = await tx.fetch(
                    "select product from public.off_products where code = %s",
                    (off_key(digits),),
                )
        except psycopg.Error as err:
            raise OffReadError() from err
        if not found:
            return None
        document = _product_dict(found[0]["product"])
        if document is None:
            return None
        return food_from_off_row(document, digits)

    async def search(self, query: str) -> list[FoodResult]:
        needle = _search_text(query)
        if needle is None:
            return []
        try:
            async with run(SystemActor(), timeout_ms=LOOKUP_TIMEOUT_MS) as tx:
                await _require_ready(tx)
                found = await tx.fetch(
                    "select code, product from public.off_products "
                    "where code ~ '^[0-9]{8,14}$' and ("
                    "search_text %% lower(%s) "
                    "or search_text like '%%' || lower(%s) || '%%' escape '!'"
                    ") order by similarity(search_text, lower(%s)) desc, code "
                    "limit 20",
                    (needle, _like_needle(needle), needle),
                )
        except psycopg.Error as err:
            raise OffReadError() from err
        hits: list[FoodResult] = []
        for row in found:
            code = row["code"]
            barcode = normalize_barcode(code if isinstance(code, str) else None)
            document = _product_dict(row["product"])
            if barcode is None or document is None:
                continue
            food = food_from_off_row(document, barcode)
            if food is not None:
                hits.append(food)
        return hits


async def _require_ready(tx: Tx) -> None:
    found = await tx.fetch("select ready from public.off_sync_state where id = 1")
    if not found or not found[0]["ready"]:
        raise OffCopyNotReadyError()


def _canned_products(path: Path) -> list[dict[str, Any]]:
    try:
        parsed: object = json.loads(path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError) as err:
        raise RuntimeError(f"{path}: {err}") from err
    document = _mapping(parsed)
    if path.name == "search.json":
        products = document.get("products") if document is not None else None
        if not isinstance(products, list):
            raise RuntimeError(f"{path}: no products list")
        kept: list[dict[str, Any]] = []
        for item in cast("list[object]", products):
            row = _mapping(item)
            code = row.get("code") if row is not None else None
            if row is not None and isinstance(code, str) and code:
                kept.append(row)
        return kept
    match = _CANNED_FILE.fullmatch(path.name)
    product = _mapping(document.get("product")) if document is not None else None
    if match is None or product is None:
        raise RuntimeError(f"{path}: no product")
    code = product.get("code")
    if not isinstance(code, str) or not code:
        product["code"] = match.group(1)
    return [product]


def read_canned_products(folder: Path) -> list[dict[str, Any]]:
    """The products in a folder of OFF v2 answers: ``product-<digits>.json`` and
    ``search.json``, regular files only. A code in both keeps the product file's
    document, which is the whole product (a search hit is a summary)."""
    if not folder.is_dir():
        raise RuntimeError(f"FOODABLE_PARITY_OFF_DIR {folder} is missing")
    by_code: dict[str, dict[str, Any]] = {}
    from_file: set[str] = set()
    for path in sorted(folder.iterdir()):
        if path.is_symlink() or not path.is_file():
            continue
        is_search = path.name == "search.json"
        if not is_search and _CANNED_FILE.fullmatch(path.name) is None:
            continue
        for product in _canned_products(path):
            code = product.get("code")
            if not isinstance(code, str) or not code:
                continue
            if is_search and code in from_file:
                continue
            by_code[code] = product
            if not is_search:
                from_file.add(code)
    return list(by_code.values())


def _modified_or_zero(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


async def load_canned_off(folder: Path) -> None:
    """Load fixture products into the copy. A real import (``last_full_at`` set)
    is left alone. Not called until a parity run asks for it."""
    from foodable_api.core import off_sync

    async with run(SystemActor()) as tx:
        state = await tx.fetch(
            "select last_full_at from public.off_sync_state where id = 1"
        )
        if state and state[0]["last_full_at"] is not None:
            log.warning("load_canned_off skipped: last_full_at is set")
            return
    products = read_canned_products(folder)
    region = off_sync.current_region()
    async with run(SystemActor()) as tx:
        for product in products:
            try:
                await tx.execute(
                    "insert into public.off_products (code, product, last_modified_t) "
                    "values (%s, %s::jsonb, %s) on conflict (code) do update set "
                    "product = excluded.product, last_modified_t = excluded.last_modified_t",
                    (
                        product["code"],
                        json.dumps(product),
                        _modified_or_zero(product.get("last_modified_t")),
                    ),
                )
            except Exception as err:
                raise RuntimeError(f"{folder}: {err}") from err
        counted = await tx.fetch(
            "select count(*)::bigint as n from public.off_products"
        )
        await tx.execute(
            "insert into public.off_sync_state (id, region, ready, row_count) "
            "values (1, %s, true, %s) on conflict (id) do update set "
            "region = excluded.region, ready = true, last_full_at = null, "
            "last_error = null, row_count = excluded.row_count",
            (region, int(counted[0]["n"])),
        )


def _js_truthy(value: object) -> bool:
    """JavaScript truthiness of a JSON value: every list and object is truthy."""
    if isinstance(value, list | dict):
        return True
    return bool(value)


async def lookup_barcode(barcode: str) -> FoodResult | None:
    """The copy's product for these digits, or None when the copy has no such code."""
    return await LocalOffFoodSource().product(barcode)


def _rank_household_first(
    hits: list[FoodResult], query: str, names: list[str]
) -> list[FoodResult]:
    needle = js_trim(query).lower()
    matching = [n for n in names if needle in js_trim(n).lower()]
    if not matching:
        return hits

    def household_hit(food: FoodResult) -> bool:
        hay = f"{food.get('name')} {food.get('brand') or ''}".lower()
        food_name = str(food.get("name")).lower()
        for name in matching:
            n = js_trim(name).lower()
            if n and (n in hay or food_name in n):
                return True
        return False

    boosted = [h for h in hits if household_hit(h)]
    return boosted + [h for h in hits if not household_hit(h)]


async def search_foods_by_name(
    query: str, household_names: list[str]
) -> list[FoodResult]:
    """The copy's products for the words, household names first."""
    trimmed = js_trim(query)
    if not trimmed:
        return []
    hits = await LocalOffFoodSource().search(trimmed)
    return _rank_household_first(hits, trimmed, household_names)


# ---------------------------------------------------------------------------
# Formatting


def _macro(value: float | None, unit: str) -> str:
    return "n/a" if value is None else f"{number_to_string(float(value))} {unit}"


_NOVA_LABELS = {
    1: "unprocessed/minimally processed",
    2: "processed culinary ingredient",
    3: "processed",
    4: "ultra-processed",
}


def format_food_result(food: Mapping[str, Any], alcohol_line: str | None = None) -> str:
    """A lookup for the model; ``alcohol_line`` is the formatted alcohol when the
    person tracks it."""
    title = f"{food['name']} ({food['brand']})" if food.get("brand") else food["name"]
    lines = [
        title,
        f"Serving: {food.get('serving') or 'n/a'}",
        f"Calories: {_macro(food.get('calories'), 'kcal')} · Protein: "
        f"{_macro(food.get('protein_g'), 'g')} · Carbs: "
        f"{_macro(food.get('carbs_g'), 'g')} · Fat: {_macro(food.get('fat_g'), 'g')}",
        f"Fiber: {_macro(food.get('fiber_g'), 'g')} · Sugar (total): "
        f"{_macro(food.get('sugar_g'), 'g')}",
    ]
    scores: list[str] = []
    if food.get("nutriscore_grade"):
        scores.append(f"Nutri-Score: {str(food['nutriscore_grade']).upper()}")
    if food.get("nova_group"):
        group = int(food["nova_group"])
        scores.append(f"NOVA: {group} ({_NOVA_LABELS[group]})")
    if scores:
        lines.append(" · ".join(scores))
    if alcohol_line is not None and food.get("alcohol_g") is not None:
        lines.append(f"Alcohol: {alcohol_line}")
    unknown = [
        k
        for k, v in (("fiber", food.get("fiber_g")), ("sugar", food.get("sugar_g")))
        if v is None
    ]
    if unknown:
        lines.append(
            f"(Open Food Facts has no {' or '.join(unknown)} figure for this product "
            "— that is missing data, not a zero. Estimate from the ingredients or a "
            "web search and still pass the value to log_meal.)"
        )
    lines.append(f"Source: Open Food Facts (ODbL), barcode {food['barcode']}")
    return "\n".join(lines)
