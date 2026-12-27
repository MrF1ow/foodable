"""Units and quantities: the one conversion path every domain uses.

A port of ``domain/quantity.ts``, ``domain/unit-conversion.ts`` and
``domain/food-quantity.ts``. Within mass or within volume a conversion is a fixed
factor from the unit table. Between mass, volume and count it needs the food's own
grams per ml or grams per item, read from measured data only (the usual product's
stored factor, then its serving line when that line states both a volume and a
weight, then the plain food's). A missing factor is ``None``, never a guessed
density: unknown is never zero.

Kitchen, recipes and nutrition read units through here, so it lives in ``core``.
Pure: no database.
"""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Literal

from foodable_api.core.js_number import math_round, string_to_number
from foodable_api.core.js_text import JS_SPACE_RUN, JS_WHITESPACE, js_trim

type Dimension = Literal["mass", "volume", "count"]

# ---- the unit table (``units.ts``)

GRAMS_PER_LB = 453.59237
GRAMS_PER_OZ = 28.3495
ML_PER_FL_OZ = 29.5735
ML_PER_CUP = 240.0
ML_PER_TBSP = 15.0
ML_PER_TSP = 5.0
ML_PER_PINT = 473.176473
ML_PER_QUART = 946.352946
ML_PER_GALLON = 3785.411784
ML_PER_L = 1000.0
GRAMS_PER_MG = 0.001
GRAMS_PER_KILOGRAM = 1000.0

# Every unit Foodable converts, in picker order.
FOOD_QUANTITY_UNITS: tuple[str, ...] = (
    "g",
    "kg",
    "mg",
    "oz",
    "lb",
    "ml",
    "l",
    "tsp",
    "tbsp",
    "fl oz",
    "cup",
    "pint",
    "quart",
    "gallon",
    "each",
)

_MASS_UNITS = frozenset({"mg", "g", "kg", "oz", "lb"})
_VOLUME_UNITS = frozenset(
    {"ml", "l", "tsp", "tbsp", "fl oz", "cup", "pint", "quart", "gallon"}
)
_COUNT_UNITS = frozenset({"each"})

_TO_CANONICAL: dict[str, float] = {
    "mg": GRAMS_PER_MG,
    "g": 1.0,
    "kg": GRAMS_PER_KILOGRAM,
    "oz": GRAMS_PER_OZ,
    "lb": GRAMS_PER_LB,
    "ml": 1.0,
    "l": ML_PER_L,
    "tsp": ML_PER_TSP,
    "tbsp": ML_PER_TBSP,
    "fl oz": ML_PER_FL_OZ,
    "cup": ML_PER_CUP,
    "pint": ML_PER_PINT,
    "quart": ML_PER_QUART,
    "gallon": ML_PER_GALLON,
    "each": 1.0,
}

# Spellings people write, mapped to the unit they mean. Ambiguous shorthands ("T",
# "c", "pt") are left out on purpose: a wrong unit is worse than an unknown one.
_UNIT_ALIASES: dict[str, str] = {
    "mg": "mg",
    "milligram": "mg",
    "milligrams": "mg",
    "g": "g",
    "gr": "g",
    "gram": "g",
    "grams": "g",
    "gramme": "g",
    "grammes": "g",
    "kg": "kg",
    "kgs": "kg",
    "kilo": "kg",
    "kilos": "kg",
    "kilogram": "kg",
    "kilograms": "kg",
    "oz": "oz",
    "ounce": "oz",
    "ounces": "oz",
    "lb": "lb",
    "lbs": "lb",
    "pound": "lb",
    "pounds": "lb",
    "ml": "ml",
    "millilitre": "ml",
    "millilitres": "ml",
    "milliliter": "ml",
    "milliliters": "ml",
    "l": "l",
    "litre": "l",
    "litres": "l",
    "liter": "l",
    "liters": "l",
    "tsp": "tsp",
    "tsps": "tsp",
    "teaspoon": "tsp",
    "teaspoons": "tsp",
    "tbsp": "tbsp",
    "tbsps": "tbsp",
    "tbs": "tbsp",
    "tablespoon": "tbsp",
    "tablespoons": "tbsp",
    "fl oz": "fl oz",
    "floz": "fl oz",
    "fl. oz": "fl oz",
    "fluid ounce": "fl oz",
    "fluid ounces": "fl oz",
    "cup": "cup",
    "cups": "cup",
    "pint": "pint",
    "pints": "pint",
    "quart": "quart",
    "quarts": "quart",
    "qt": "quart",
    "qts": "quart",
    "gallon": "gallon",
    "gallons": "gallon",
    "gal": "gallon",
    "each": "each",
    "ea": "each",
}

_JS_SPACE_RUN = JS_SPACE_RUN


def canonical_factor(unit: str) -> float:
    """Grams per unit for a mass unit, ml per unit for a volume unit."""
    return _TO_CANONICAL[unit]


def resolve_quantity_unit(raw: str) -> str | None:
    """The unit a written spelling means ("Cups", "litres"), or None when Foodable
    does not convert it ("clove", "can" stay as written)."""
    key = _JS_SPACE_RUN.sub(" ", js_trim(raw).lower())
    if key.endswith("."):
        key = key[:-1]
    if key == "":
        return None
    return _UNIT_ALIASES.get(key)


def canonical_unit_text(raw: str) -> str:
    """The unit to store: the canonical name when known, else the trimmed text."""
    return resolve_quantity_unit(raw) or js_trim(raw)


def is_quantity_unit(unit: object) -> bool:
    return isinstance(unit, str) and unit in _TO_CANONICAL


def dimension_of(unit: str) -> Dimension:
    if unit in _MASS_UNITS:
        return "mass"
    if unit in _VOLUME_UNITS:
        return "volume"
    if unit in _COUNT_UNITS:
        return "count"
    raise ValueError(f"Unknown quantity unit: {unit}")


def _round_tenth(amount: float) -> float:
    return math_round(amount * 10) / 10


def convert_quantity(amount: float, unit: str, to: str) -> float:
    """``convertQuantity(q, to).amount``: within one dimension, to a tenth."""
    if not math.isfinite(amount):
        raise ValueError(f"Invalid quantity amount: {amount}")
    from_dim = dimension_of(unit)
    to_dim = dimension_of(to)
    if from_dim != to_dim:
        raise ValueError(f"Cannot convert {unit} ({from_dim}) to {to} ({to_dim})")
    if unit == "each" and to == "each":
        return amount
    return _round_tenth(amount * _TO_CANONICAL[unit] / _TO_CANONICAL[to])


# ---- food quantities (``food-quantity.ts``)


@dataclass(frozen=True, slots=True)
class Factors:
    """What a food offers a quantity conversion.

    ``per_serving`` says the numbers in use are one serving's (a quick log's own, see
    ``Food.quick_logged``), whatever the basis column says: only "each" scales them,
    by the count, and no weight or volume is an amount of them. Nothing converts
    between "each" and a weight either, so the weight per piece a food holds is not
    read."""

    grams_per_each: float | None = None
    grams_per_ml: float | None = None
    nutrition_basis: str | None = None
    per_serving: bool = False


def shared_factors(row: Factors | None, need: Factors | None) -> Factors:
    """What an amount of one food converts with when another food of its family is
    asked for: the row's own factors first, then the needed food's. One serving's
    numbers on either side leave nothing to convert a piece by, whichever of the two is
    the row: a quick log's piece has no known weight, and it is not a product's piece."""
    each = row.grams_per_each if row is not None else None
    per_ml = row.grams_per_ml if row is not None else None
    if need is not None:
        each = need.grams_per_each if each is None else each
        per_ml = need.grams_per_ml if per_ml is None else per_ml
    return Factors(
        each,
        per_ml,
        per_serving=any(f is not None and f.per_serving for f in (row, need)),
    )


def shared_amount(
    amount: float, unit: str, to: str, row: Factors | None, need: Factors | None
) -> float | None:
    """An amount of ``row``'s food in a unit of ``need``'s, through grams; a missing
    factor is None."""
    shared = shared_factors(row, need)
    grams = to_grams(amount, unit, shared)
    if grams is None:
        return None
    asked = replace(need or Factors(), per_serving=shared.per_serving)
    return from_grams(grams, to, asked)


def _positive(value: float | None) -> bool:
    return value is not None and value > 0


def to_grams(amount: float, unit: str, food: Factors | None) -> float | None:
    """A food quantity in grams. Volume needs ``grams_per_ml``, count needs
    ``grams_per_each``; a missing factor is None, never a guess."""
    if not math.isfinite(amount) or not is_quantity_unit(unit):
        return None
    dim = dimension_of(unit)
    if dim == "mass":
        return convert_quantity(amount, unit, "g")
    if dim == "volume":
        density = food.grams_per_ml if food is not None else None
        if density is None or not _positive(density):
            return None
        return _round_tenth(convert_quantity(amount, unit, "ml") * density)
    if food is not None and food.per_serving:
        return None
    each = food.grams_per_each if food is not None else None
    if each is None or not _positive(each):
        return None
    return _round_tenth(amount * each)


def nutrition_scale_amount(
    amount: float, unit: str, food: Factors | None
) -> float | None:
    """The amount a food's per-100 nutrition scales by: grams, or millilitres for a
    food whose columns are per 100 ml (a mass or count reaches ml only through its own
    ``grams_per_ml``). A food whose numbers are one serving's (``per_serving``) scales
    only in "each": the count times the numbers, whatever weight per piece it holds, and
    any weight or volume is unknown."""
    if food is not None and food.per_serving:
        if not math.isfinite(amount) or unit != "each":
            return None
        return _round_tenth(amount * 100)
    if food is None or food.nutrition_basis != "100ml":
        return to_grams(amount, unit, food)
    if not math.isfinite(amount) or not is_quantity_unit(unit):
        return None
    if dimension_of(unit) == "volume":
        return _round_tenth(convert_quantity(amount, unit, "ml"))
    grams = to_grams(amount, unit, food)
    density = food.grams_per_ml
    if grams is None or density is None or not _positive(density):
        return None
    return _round_tenth(grams / density)


def from_grams(grams: float, unit: str, food: Factors | None) -> float | None:
    if not math.isfinite(grams):
        return None
    one = to_grams(1, unit, food)
    if one is None or one == 0:
        return None
    return _round_tenth(grams / one)


def placeholder_amount_unit(default_unit: str) -> str:
    """The unit of an amount nobody gave: ``each`` for a base-unit food."""
    unit = js_trim(default_unit)
    return "each" if unit in ("", "g", "ml") else unit


def stored_food_unit(unit: str | None, default_unit: str) -> str:
    return canonical_unit_text(unit or "") or default_unit or "g"


# ---- conversion between dimensions (``unit-conversion.ts``)

type FactorSource = Literal["product", "product_serving", "food", "food_serving"]


@dataclass(frozen=True, slots=True)
class ServingLine:
    label: str
    amount: float
    unit: Literal["g", "ml"]


@dataclass(frozen=True, slots=True)
class ConversionRow:
    id: str
    name: str
    grams_per_ml: float | None
    grams_per_each: float | None
    serving: ServingLine | None


@dataclass(frozen=True, slots=True)
class ResolvedFactor:
    value: float
    source: FactorSource
    food_id: str
    food_name: str
    serving_label: str | None


@dataclass(frozen=True, slots=True)
class ResolvedFactors:
    """The factors a food converts with. ``per_serving`` says its numbers are one
    serving's (``Factors.per_serving``): whatever weight per piece it holds is not
    read, and no count converts to a weight or a volume or back."""

    grams_per_ml: ResolvedFactor | None = None
    grams_per_each: ResolvedFactor | None = None
    per_serving: bool = False


_MIN_DENSITY = 0.03
_MAX_DENSITY = 2.5

_FRACTION_CHARS: Mapping[str, float] = {
    "½": 0.5,
    "¼": 0.25,
    "¾": 0.75,
    "⅓": 1 / 3,
    "⅔": 2 / 3,
    "⅛": 0.125,
}

_WS = f"[{re.escape(JS_WHITESPACE)}]"
_MIXED = re.compile(f"^([0-9]+){_WS}+([0-9]+)/([0-9]+)\\Z")
_FRACTION = re.compile(r"^([0-9]+)/([0-9]+)\Z")


def _parse_amount_text(raw: str) -> float | None:
    text = js_trim(raw)
    fraction = _FRACTION_CHARS.get(text[-1:]) if text else None
    if fraction is not None:
        whole = js_trim(text[:-1])
        base = 0.0 if whole == "" else string_to_number(whole)
        return base + fraction if math.isfinite(base) else None
    mixed = _MIXED.match(text)
    if mixed:
        den = float(mixed.group(3))
        return float(mixed.group(1)) + float(mixed.group(2)) / den if den > 0 else None
    frac = _FRACTION.match(text)
    if frac:
        den = float(frac.group(2))
        return float(frac.group(1)) / den if den > 0 else None
    n = string_to_number(text.replace(",", ".", 1))
    return n if math.isfinite(n) else None


_MEASURE = re.compile(
    f"([0-9]+{_WS}+[0-9]+/[0-9]+|[0-9]+/[0-9]+|[0-9]*[.,]?[0-9]+{_WS}*[½¼¾⅓⅔⅛]?|[½¼¾⅓⅔⅛])"
    f"{_WS}*(fl\\.?{_WS}*oz|[a-z]+)\\.?",
    re.IGNORECASE | re.ASCII,
)


@dataclass(frozen=True, slots=True)
class Measure:
    amount: float
    unit: str


def measures_in_label(label: str) -> list[Measure]:
    """Every "<amount> <unit>" in a serving line whose unit the table knows."""
    out: list[Measure] = []
    for found in _MEASURE.finditer(label):
        amount = _parse_amount_text(found.group(1) or "")
        unit = resolve_quantity_unit(found.group(2) or "")
        if amount is None or not amount > 0 or unit is None or unit == "each":
            continue
        out.append(Measure(amount, unit))
    return out


def _total_in(measures: list[Measure], dim: Dimension) -> float | None:
    values = [
        m.amount * canonical_factor(m.unit)
        for m in measures
        if dimension_of(m.unit) == dim
    ]
    if not values:
        return None
    first = values[0]
    agree = all(abs(v - first) <= max(1, 0.06 * first) for v in values)
    return first if agree else None


def density_from_serving(serving: ServingLine | None) -> float | None:
    """Grams per ml from a serving line that states both a volume and a weight
    ("2 tbsp (30 g)"), or None. The serving amount alone is not evidence."""
    if serving is None:
        return None
    measures = measures_in_label(serving.label)
    if _total_in(measures, "mass") is None or _total_in(measures, "volume") is None:
        return None
    if serving.amount > 0:
        measures.append(Measure(serving.amount, serving.unit))
    grams = _total_in(measures, "mass")
    ml = _total_in(measures, "volume")
    if grams is None or ml is None or not ml > 0:
        return None
    density = grams / ml
    if density < _MIN_DENSITY or density > _MAX_DENSITY:
        return None
    return math_round(density * 1000) / 1000


def _positive_or_none(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) and value > 0 else None


def resolve_factors(
    plain: ConversionRow, usual: ConversionRow | None
) -> ResolvedFactors:
    """The factors a plain food converts with, the usual product read first."""
    rows: list[tuple[ConversionRow, FactorSource, FactorSource]] = []
    if usual is not None:
        rows.append((usual, "product", "product_serving"))
    rows.append((plain, "food", "food_serving"))
    per_ml: ResolvedFactor | None = None
    for row, own, from_serving in rows:
        stored = _positive_or_none(row.grams_per_ml)
        if stored is not None:
            per_ml = ResolvedFactor(stored, own, row.id, row.name, None)
            break
        derived = density_from_serving(row.serving)
        if derived is not None:
            per_ml = ResolvedFactor(
                derived,
                from_serving,
                row.id,
                row.name,
                row.serving.label if row.serving is not None else None,
            )
            break
    per_each: ResolvedFactor | None = None
    for row, own, _ in rows:
        stored = _positive_or_none(row.grams_per_each)
        if stored is not None:
            per_each = ResolvedFactor(stored, own, row.id, row.name, None)
            break
    return ResolvedFactors(grams_per_ml=per_ml, grams_per_each=per_each)


type StepKind = Literal["table", "grams_per_ml", "grams_per_each"]


@dataclass(frozen=True, slots=True)
class Step:
    kind: StepKind
    factor: ResolvedFactor | None = None


@dataclass(frozen=True, slots=True)
class Converted:
    amount: float
    unit: str
    exact: float
    steps: list[Step] = field(default_factory=lambda: [])
    ok: Literal[True] = True


type RefusalReason = Literal[
    "unknown_unit", "missing_grams_per_ml", "missing_grams_per_each"
]


@dataclass(frozen=True, slots=True)
class Refused:
    reason: RefusalReason
    unknown_unit: str | None
    message: str
    ok: Literal[False] = False


KNOWN_UNITS_TEXT = (
    "mg, g, kg, oz, lb, ml, l, tsp, tbsp, fl oz, cup, pint, quart, gallon, each"
)


def round_for_display(n: float) -> float:
    if n == 0:
        return 0.0
    size = abs(n)
    digits = 0 if size >= 100 else 1 if size >= 10 else 2 if size >= 1 else 3
    scale = 10.0**digits
    return math_round(n * scale) / scale


def _checked[T](value: T | None) -> T:
    """A factor the earlier checks already proved present."""
    if value is None:
        raise RuntimeError("missing conversion factor")
    return value


def convert_amount(
    amount: float,
    from_raw: str,
    to_raw: str,
    factors: ResolvedFactors,
    food_name: str = "This food",
) -> Converted | Refused:
    """Convert an amount for a food; a missing factor refuses and names it."""
    source = resolve_quantity_unit(from_raw)
    to = resolve_quantity_unit(to_raw)
    if source is None or to is None:
        bad = js_trim(from_raw if source is None else to_raw)
        return Refused(
            "unknown_unit",
            bad,
            f'"{bad}" is not a unit Foodable converts. Known units: {KNOWN_UNITS_TEXT}.',
        )
    from_dim = dimension_of(source)
    to_dim = dimension_of(to)
    steps: list[Step] = []
    if from_dim == to_dim:
        exact = (
            amount
            if from_dim == "count"
            else amount * canonical_factor(source) / canonical_factor(to)
        )
        if source != to:
            steps.append(Step("table"))
        return Converted(round_for_display(exact), to, exact, steps)
    needs_density = "volume" in (from_dim, to_dim)
    needs_each = "count" in (from_dim, to_dim)
    if needs_each and factors.per_serving:
        # Typing a weight per piece would change nothing: only real numbers per 100 g
        # (which end the mark) let the food convert by weight.
        return Refused(
            "missing_grams_per_each",
            None,
            f"{food_name}'s numbers are for one serving, so {source} and {to} cannot "
            "be converted. Nothing converts it by weight until its real numbers per "
            "100 g are typed.",
        )
    per_ml = factors.grams_per_ml
    per_each = factors.grams_per_each
    if needs_density and per_ml is None:
        return Refused(
            "missing_grams_per_ml",
            None,
            f"{food_name} has no grams per ml, so {source} and {to} cannot be converted. "
            "Set its grams per ml, or use a usual product whose serving lists both a "
            "volume and a weight.",
        )
    if needs_each and per_each is None:
        return Refused(
            "missing_grams_per_each",
            None,
            f"{food_name} has no grams per item, so {source} and {to} cannot be "
            "converted. Set what one weighs.",
        )
    if from_dim == "mass":
        grams = amount * canonical_factor(source)
        if source != "g":
            steps.append(Step("table"))
    elif from_dim == "volume":
        per_ml = _checked(per_ml)
        ml = amount * canonical_factor(source)
        if source != "ml":
            steps.append(Step("table"))
        grams = ml * per_ml.value
        steps.append(Step("grams_per_ml", per_ml))
    else:
        per_each = _checked(per_each)
        grams = amount * per_each.value
        steps.append(Step("grams_per_each", per_each))
    if to_dim == "mass":
        exact = grams / canonical_factor(to)
        if to != "g":
            steps.append(Step("table"))
    elif to_dim == "volume":
        per_ml = _checked(per_ml)
        ml = grams / per_ml.value
        if from_dim != "volume":
            steps.append(Step("grams_per_ml", per_ml))
        exact = ml / canonical_factor(to)
        if to != "ml":
            steps.append(Step("table"))
    else:
        per_each = _checked(per_each)
        exact = grams / per_each.value
        if from_dim != "count":
            steps.append(Step("grams_per_each", per_each))
    return Converted(round_for_display(exact), to, exact, steps)
