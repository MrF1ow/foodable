# ruff: noqa: RUF001 - the package's own unicode tables (numerals, dashes, fraction slash)
"""A port of the npm package ``parse-ingredient`` 3.2.1 (``dist/parse-ingredient.mjs``).

Copyright (c) 2021 Jake Boone. MIT License:

    Permission is hereby granted, free of charge, to any person obtaining a copy of
    this software and associated documentation files (the "Software"), to deal in the
    Software without restriction, including without limitation the rights to use,
    copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the
    Software, and to permit persons to whom the Software is furnished to do so,
    subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
    FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
    COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN
    AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION
    WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

The TS server reads every imported ingredient line through this package
(``domain/ingredient-lines.ts``), so the api reads them the same way. The port keeps
the package's phases and names, and reads numbers through ``core/numeric_quantity``.
Where JavaScript and Python differ it keeps JavaScript's answer: regular expressions
use JS's ``\\s`` and ``.``, ``$`` is the end of the text, ``\\p{...}`` classes come
from ``unicodedata``, and text is walked by code point (where the package steps by
UTF-16 code unit it only ever lands inside a surrogate pair to fail, so the answers
agree). The index fields a caller reads (``start_index``, ``end_index`` and the
``source_`` pair) become UTF-16 code units where they leave, as JS counts them. A
user pattern is a ``re.Pattern`` where the package takes a ``RegExp``.
"""

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cache
from typing import Literal

from foodable_api.core.js_number import math_round
from foodable_api.core.js_text import JS_WHITESPACE, js_length, js_trim, unicode_class
from foodable_api.core.numeric_quantity import (
    SUPER_SUB_DIGIT_TO_ASCII,
    VULGAR_FRACTION_TO_ASCII,
    WS,
)
from foodable_api.core.numeric_quantity import (
    Options as NumericOptions,
)
from foodable_api.core.numeric_quantity import (
    numeric_quantity as _numeric_quantity,
)

_IU = re.IGNORECASE
_DOT = "[^\n\r\u2028\u2029]"

type Pattern = str | re.Pattern[str]
type UnitType = Literal["count", "mass", "volume", "length", "other"]
type ConversionFactor = float | Mapping[str, float]


@dataclass(frozen=True, slots=True)
class UnitDefinition:
    short: str
    plural: str
    alternates: tuple[str, ...] = ()
    type: UnitType | None = None
    conversion_factor: ConversionFactor | None = None


def _u(
    short: str,
    plural: str,
    alternates: Sequence[str],
    type_: UnitType,
    factor: ConversionFactor | None = None,
) -> UnitDefinition:
    return UnitDefinition(short, plural, tuple(alternates), type_, factor)


# ``unitsOfMeasure``, in the package's order (lookups and the scanner depend on it).
UNITS_OF_MEASURE: Mapping[str, UnitDefinition] = {
    "bag": _u("bag", "bags", [], "count"),
    "box": _u("box", "boxes", [], "count"),
    "bunch": _u("bunch", "bunches", [], "count"),
    "can": _u("can", "cans", [], "count"),
    "carton": _u("carton", "cartons", [], "count"),
    "clove": _u("clove", "cloves", [], "count"),
    "container": _u("container", "containers", [], "count"),
    "dozen": _u("dz", "dozen", ["dz."], "count"),
    "ear": _u("ear", "ears", [], "count"),
    "head": _u("head", "heads", [], "count"),
    "pack": _u("pack", "packs", [], "count"),
    "package": _u("pkg", "packages", ["pkg.", "pkgs", "pkgs."], "count"),
    "piece": _u("piece", "pieces", ["pc", "pc.", "pcs", "pcs."], "count"),
    "sprig": _u("sprig", "sprigs", [], "count"),
    "stick": _u("stick", "sticks", [], "count"),
    "large": _u("lg", "large", ["lg", "lg."], "other"),
    "medium": _u("md", "medium", ["med", "med.", "md."], "other"),
    "small": _u("sm", "small", ["sm."], "other"),
    "centimeter": _u("cm", "centimeters", ["cm."], "length", 10),
    "foot": _u("ft", "feet", ["ft."], "length", 304.8),
    "inch": _u("in", "inches", ["in."], "length", 25.4),
    "meter": _u("m", "meters", ["m."], "length", 1e3),
    "millimeter": _u("mm", "millimeters", ["mm."], "length", 1),
    "yard": _u("yd", "yards", ["yd.", "yds."], "length", 914.4),
    "gram": _u("g", "grams", ["g."], "mass", 1),
    "kilogram": _u("kg", "kilograms", ["kg."], "mass", 1e3),
    "milligram": _u("mg", "milligrams", ["mg."], "mass", 0.001),
    "ounce": _u("oz", "ounces", ["oz."], "mass", 28.349523),
    "pound": _u("lb", "pounds", ["lb.", "lbs", "lbs."], "mass", 453.59237),
    "cup": _u(
        "c",
        "cups",
        ["c.", "C"],
        "volume",
        {"us": 236.58824, "imperial": 284.13063, "metric": 250},
    ),
    "deciliter": _u("dl", "deciliters", ["dl."], "volume", 100),
    "fluid ounce": _u(
        "fl oz",
        "fluid ounces",
        [
            "fluidounce",
            "floz",
            "fl-oz",
            "fluid-ounce",
            "fluid-ounces",
            "fluidounces",
            "fl ounce",
            "fl ounces",
            "fl-ounce",
            "fl-ounces",
            "fluid oz",
            "fluid-oz",
        ],
        "volume",
        {"us": 29.57353, "imperial": 28.413063},
    ),
    "gallon": _u(
        "gal", "gallons", ["gal."], "volume", {"us": 3785.4118, "imperial": 4546.09}
    ),
    "liter": _u("l", "liters", ["l."], "volume", 1e3),
    "milliliter": _u("ml", "milliliters", ["mL", "ml.", "mL."], "volume", 1),
    "pint": _u(
        "pt", "pints", ["pt."], "volume", {"us": 473.17647, "imperial": 568.26125}
    ),
    "quart": _u(
        "qt",
        "quarts",
        ["qt.", "qts", "qts."],
        "volume",
        {"us": 946.35295, "imperial": 1136.5225},
    ),
    "tablespoon": _u(
        "tbsp",
        "tablespoons",
        ["tbsp.", "T", "Tbsp.", "Tbsp", "tablespoonful"],
        "volume",
        {"us": 14.786765, "imperial": 15, "metric": 15},
    ),
    "teaspoon": _u(
        "tsp",
        "teaspoons",
        ["tsp.", "t", "teaspoonful"],
        "volume",
        {"us": 4.9289216, "imperial": 5, "metric": 5},
    ),
    "dash": _u("dash", "dashes", [], "volume"),
    "drop": _u("drop", "drops", [], "volume"),
    "pinch": _u("pinch", "pinches", [], "volume"),
}

DEFAULT_GROUP_HEADER_PATTERNS: tuple[Pattern, ...] = ("For",)
DEFAULT_RANGE_SEPARATORS: tuple[Pattern, ...] = ("or", "to")
DEFAULT_DESCRIPTION_STRIP_PREFIXES: tuple[Pattern, ...] = ("of",)
DEFAULT_TRAILING_QUANTITY_CONTEXT: tuple[str, ...] = ("from", "of")
DEFAULT_LEADING_QUANTITY_PREFIXES: tuple[Pattern, ...] = ()


@dataclass(frozen=True, slots=True)
class ParseOptions:
    """``ParseIngredientOptions``, field for field."""

    additional_uoms: Mapping[str, UnitDefinition] = field(default_factory=lambda: {})
    allow_leading_of: bool = False
    normalize_uom: bool = False
    ignore_uoms: tuple[str, ...] = ()
    decimal_separator: Literal[".", ","] = "."
    round: int | float | Literal[False] = 3
    group_header_patterns: tuple[Pattern, ...] = DEFAULT_GROUP_HEADER_PATTERNS
    range_separators: tuple[Pattern, ...] = DEFAULT_RANGE_SEPARATORS
    description_strip_prefixes: tuple[Pattern, ...] = DEFAULT_DESCRIPTION_STRIP_PREFIXES
    trailing_quantity_context: tuple[str, ...] = DEFAULT_TRAILING_QUANTITY_CONTEXT
    leading_quantity_prefixes: tuple[Pattern, ...] = DEFAULT_LEADING_QUANTITY_PREFIXES
    include_meta: bool = False
    partial_unit_matching: bool = False
    description_measurements: bool = False
    measurement_units: Literal["all", "convertible"] = "all"


DEFAULT_OPTIONS = ParseOptions()


@dataclass(slots=True)
class Measurement:
    quantity: float
    quantity2: float | None
    unit_of_measure_id: str
    unit_of_measure: str
    unit_type: str | None
    text: str
    start_index: int
    end_index: int
    source_start_index: int | None = None
    source_end_index: int | None = None


@dataclass(slots=True)
class Ingredient:
    """One parsed line: the package's ``Ingredient``."""

    quantity: float | None = None
    quantity2: float | None = None
    unit_of_measure_id: str | None = None
    unit_of_measure: str | None = None
    description: str = ""
    is_group_header: bool = False
    meta: tuple[str, int] | None = None
    description_measurements: list[Measurement] | None = None


# ---- regex builders (``constants.ts``)


def escape_regex(text: str) -> str:
    return re.escape(text)


def _source(p: re.Pattern[str]) -> str:
    return p.pattern


def build_prefix_pattern_regex(patterns: Sequence[Pattern]) -> re.Pattern[str] | None:
    if not patterns:
        return None
    parts = [
        f"(?:{_source(p)})"
        if isinstance(p, re.Pattern)
        else f"(?:{escape_regex(p)})[{WS}]"
        for p in patterns
    ]
    return re.compile(f"^(?:{'|'.join(parts)})", _IU)  # js: /u


def strip_named_groups(source: str) -> str:
    """``stripNamedGroups``: named groups become non-capturing (both spellings)."""
    return re.sub(
        r"\\.|\(\?P?<(?![=!])[^>]*>",
        lambda m: m.group(0) if m.group(0).startswith("\\") else "(?:",
        source,
    )


def build_range_separator_source(words: Sequence[Pattern]) -> str:
    inner = "|".join(
        f"(?:{strip_named_groups(_source(w))})"
        if isinstance(w, re.Pattern)
        else f"(?:{escape_regex(w)})"
        for w in words
    )
    return f"(-|–|—|(?:{inner})[{WS}])"


def build_range_separator_regex(words: Sequence[Pattern]) -> re.Pattern[str]:
    return re.compile(f"^{build_range_separator_source(words)}", _IU)  # js: /u


def build_trailing_range_separator_regex(words: Sequence[Pattern]) -> re.Pattern[str]:
    return re.compile(
        f"(?:{build_range_separator_source(words)})[{WS}]*\\Z", _IU
    )  # js: /u


def build_strip_prefix_regex(patterns: Sequence[Pattern]) -> re.Pattern[str] | None:
    if not patterns:
        return None
    parts = [
        f"(?:{_source(p)})"
        if isinstance(p, re.Pattern)
        else f"(?:{escape_regex(p)})[{WS}]+"
        for p in patterns
    ]
    return re.compile(f"^(?:{'|'.join(parts)})", _IU)  # js: /u


def build_leading_quantity_prefix_regex(
    patterns: Sequence[Pattern],
) -> re.Pattern[str] | None:
    if not patterns:
        return None
    parts = [
        f"(?:{_source(p)})[{WS}]*"
        if isinstance(p, re.Pattern)
        else f"(?:{escape_regex(p)})[{WS}]*"
        for p in patterns
    ]
    return re.compile(f"^(?:{'|'.join(parts)})", _IU)  # js: /u


def build_trailing_context_regex(words: Sequence[str]) -> re.Pattern[str]:
    return re.compile(
        f"[{WS}]+(?:{'|'.join(escape_regex(w) for w in words)})\\Z", _IU
    )  # js: /u


@cache
def _letters_numbers() -> str:
    return unicode_class("L", "N")


@cache
def _nd() -> str:
    return unicode_class("Nd")


@cache
def uom_word_source() -> str:
    """``uomWordSource``: a unit word (``fl oz``, ``cups``, ``Scheibe/n``)."""
    w = f"[{_letters_numbers()}_]"
    return f"fl(?:uid)?(?:[{WS}]+|-)(?:oz|ounces?)|{w}+(?:[./-]{w}+|\\({w}+\\))*[-.]?"


@cache
def _first_word_regex() -> re.Pattern[str]:
    return re.compile(f"^({uom_word_source()})({_DOT}+)?", _IU)  # js: /u


# ---- unit lookup (``unitLookup.ts``)


@dataclass(frozen=True, slots=True)
class UnitLookupMaps:
    case_sensitive: Mapping[str, str]
    case_insensitive: Mapping[str, str]
    max_key_length: int


def _js_lower(text: str) -> str:
    return text.lower()


def _utf16_length(text: str) -> int:
    return len(text) + sum(1 for c in text if ord(c) > 0xFFFF)


def build_unit_lookup_maps(
    additional_uoms: Mapping[str, UnitDefinition] | None = None,
) -> UnitLookupMaps:
    sensitive: dict[str, str] = {}
    insensitive: dict[str, str] = {}
    longest = 0

    def add(unit_id: str, definition: UnitDefinition) -> None:
        nonlocal longest
        versions = [
            v
            for v in (
                unit_id,
                definition.short,
                definition.plural,
                *definition.alternates,
            )
            if v
        ]
        for version in versions:
            sensitive[version] = unit_id
            insensitive[_js_lower(version)] = unit_id
            longest = max(
                longest, _utf16_length(version), _utf16_length(_js_lower(version))
            )

    for unit_id, definition in UNITS_OF_MEASURE.items():
        add(unit_id, definition)
    for unit_id, definition in (additional_uoms or {}).items():
        add(unit_id, definition)
    return UnitLookupMaps(sensitive, insensitive, longest)


def lookup_unit(unit: str, maps: UnitLookupMaps) -> str | None:
    if _utf16_length(unit) > maps.max_key_length:
        return None
    return maps.case_sensitive.get(unit) or maps.case_insensitive.get(_js_lower(unit))


@cache
def _default_lookup_maps() -> UnitLookupMaps:
    return build_unit_lookup_maps()


def get_unit_lookup_maps(
    additional_uoms: Mapping[str, UnitDefinition] | None = None,
) -> UnitLookupMaps:
    if not additional_uoms:
        return _default_lookup_maps()
    return build_unit_lookup_maps(additional_uoms)


def identify_unit_from_maps(
    unit: str, maps: UnitLookupMaps, ignored_lower: Sequence[str]
) -> str | None:
    if ignored_lower and _js_lower(unit) in ignored_lower:
        return None
    return lookup_unit(unit, maps)


def collect_uom_strings(maps: UnitLookupMaps) -> list[str]:
    return sorted(maps.case_sensitive.keys(), key=lambda k: -_utf16_length(k))


@dataclass(frozen=True, slots=True)
class UomScanner:
    regex: re.Pattern[str]
    definitions: Mapping[str, UnitDefinition]


def _build_uom_scanner(
    additional_uoms: Mapping[str, UnitDefinition], measurement_units: str
) -> UomScanner:
    maps = get_unit_lookup_maps(additional_uoms)
    definitions = {**UNITS_OF_MEASURE, **additional_uoms}
    strings = collect_uom_strings(maps)
    if measurement_units != "all":
        strings = [
            s
            for s in strings
            if definitions[maps.case_sensitive[s]].conversion_factor is not None
        ]
    return UomScanner(
        re.compile("|".join(escape_regex(s) for s in strings), _IU),
        definitions,  # js: /u
    )


@cache
def _default_scanner(measurement_units: str) -> UomScanner:
    return _build_uom_scanner({}, measurement_units)


def get_uom_scanner(
    additional_uoms: Mapping[str, UnitDefinition], measurement_units: str
) -> UomScanner:
    if not additional_uoms:
        return _default_scanner(measurement_units)
    return _build_uom_scanner(additional_uoms, measurement_units)


def identify_unit(
    unit: str,
    *,
    additional_uoms: Mapping[str, UnitDefinition] | None = None,
    ignore_uoms: Sequence[str] = (),
) -> str | None:
    """``identifyUnit``: the canonical unit id, or None."""
    return identify_unit_from_maps(
        unit, get_unit_lookup_maps(additional_uoms), [_js_lower(u) for u in ignore_uoms]
    )


def _conversion_factor(factor: ConversionFactor | None, system: str) -> float | None:
    if factor is None:
        return None
    if isinstance(factor, int | float):
        return float(factor)
    found = factor.get(system)
    return None if found is None else float(found)


def convert_unit(
    value: float,
    from_unit: str,
    to_unit: str,
    *,
    from_system: str = "us",
    to_system: str = "us",
    additional_uoms: Mapping[str, UnitDefinition] | None = None,
) -> float | None:
    """``convertUnit``: ``value`` in ``to_unit``, or None."""
    from_system = _js_lower(from_system)
    to_system = _js_lower(to_system)
    merged = {**UNITS_OF_MEASURE, **(additional_uoms or {})}
    from_id = identify_unit(from_unit, additional_uoms=additional_uoms)
    to_id = identify_unit(to_unit, additional_uoms=additional_uoms)
    if not from_id or not to_id:
        return None
    if from_id == to_id and from_system == to_system:
        return value
    from_def, to_def = merged[from_id], merged[to_id]
    if not from_def.type or not to_def.type or from_def.type != to_def.type:
        return None
    a = _conversion_factor(from_def.conversion_factor, from_system)
    b = _conversion_factor(to_def.conversion_factor, to_system)
    if a is None or b is None:
        return None
    return math_round(value * a / b * 1e6) / 1e6


# ---- quantity scanning (``quantityScan.ts``)

_FRACTIONS = "".join(VULGAR_FRACTION_TO_ASCII)
_SUPER_SUB = "".join(SUPER_SUB_DIGIT_TO_ASCII)
_VULGAR = frozenset(VULGAR_FRACTION_TO_ASCII)
_DECIMAL_SEPARATORS = frozenset(".,_")
_TRAILING_PREFIX_CHARS = frozenset(":-–—⨯")


@cache
def _non_quantity_char() -> re.Pattern[str]:
    return re.compile(f"[^{_nd()}{WS}.,_/+\u2044{_FRACTIONS}{_SUPER_SUB}eE\\-]")


@cache
def _quantity_digit() -> re.Pattern[str]:
    return re.compile(f"[{_nd()}{_SUPER_SUB}]")


@cache
def quantity_end_class() -> str:
    return f"{_nd()}{_SUPER_SUB}{_FRACTIONS}"


@cache
def _quantity_end_char() -> re.Pattern[str]:
    return re.compile(f"[{quantity_end_class()}]")


def _is_ws(char: str) -> bool:
    return char != "" and char in JS_WHITESPACE


def _is_slash_like(char: str) -> bool:
    return char in ("/", "⁄") or char in _VULGAR


def _test(pattern: re.Pattern[str], char: str) -> bool:
    return char != "" and pattern.search(char) is not None


def _at(text: str, i: int) -> str:
    return text[i] if 0 <= i < len(text) else ""


def _digit_after_gap(text: str, i: int) -> bool:
    if not _test(_quantity_digit(), _at(text, i)) or not _is_ws(_at(text, i - 1)):
        return False
    j = i - 1
    while j >= 0 and _is_ws(text[j]):
        j -= 1
    return j >= 0 and _test(_quantity_digit(), text[j])


def _digit_before_gap(text: str, i: int) -> bool:
    if not _test(_quantity_digit(), _at(text, i)) or not _is_ws(_at(text, i + 1)):
        return False
    j = i + 1
    while j < len(text) and _is_ws(text[j]):
        j += 1
    return j < len(text) and _test(_quantity_digit(), text[j])


def create_quantity_tally(
    decimal_separator: str, backwards: bool = False
) -> Callable[[str], bool]:
    """``createQuantityTally``: False once no span holding every char fed so far can
    parse."""
    slashes = exponents = signs = dots = commas = ws_runs = 0
    prev = ""

    def feed(ch: str) -> bool:
        nonlocal slashes, exponents, signs, dots, commas, ws_runs, prev
        before = prev
        prev = ch
        left, right = (ch, before) if backwards else (before, ch)
        if right in ("-", "+") and left and not (_is_ws(left) or left in "eE"):
            return False
        if left in _DECIMAL_SEPARATORS and left and _is_ws(right):
            return False
        if ch in _VULGAR:
            ws_runs += 1
            slashes += 1
            return slashes <= 1
        if _is_ws(ch):
            if not _is_ws(before):
                ws_runs += 1
            return ws_runs <= 8
        if ch in ("/", "⁄"):
            slashes += 1
            return slashes <= 1
        if ch in ("e", "E"):
            exponents += 1
            return exponents <= 1
        if ch in ("-", "+"):
            signs += 1
            return signs <= 2
        if ch in _DECIMAL_SEPARATORS:
            if before in _DECIMAL_SEPARATORS and before:
                return False
            if ch == "." and decimal_separator != ",":
                dots += 1
                return dots <= 1
            if ch == "," and decimal_separator == ",":
                commas += 1
                return commas <= 1
        return True

    return feed


def _nq(text: str, opts: NumericOptions) -> float:
    value = _numeric_quantity(text, opts)
    if not isinstance(value, float):
        raise TypeError("numeric_quantity answered a non-number")
    return value


@dataclass(frozen=True, slots=True)
class _Leading:
    value: float
    rest: str


def match_leading_quantity(
    text: str, nq_opts: NumericOptions, accept: Callable[[float], bool]
) -> _Leading | None:
    """``matchLeadingQuantity``: the longest prefix that parses as one value."""
    tally = create_quantity_tally(nq_opts.decimal_separator)
    slash = gap = -1
    end = 0
    while end < len(text):
        ch = text[end]
        if _test(_non_quantity_char(), ch) or not tally(ch):
            break
        if slash < 0 and _is_slash_like(ch):
            slash = end
        elif slash < 0 and gap < 0 and _digit_after_gap(text, end):
            gap = end
        end += 1
    for length in range(end, 0, -1):
        if length > gap and gap >= 0 and (slash < 0 or length <= slash):
            continue
        value = _nq(js_trim(text[:length]), nq_opts)
        if accept(value):
            return _Leading(value, js_trim(text[length:]))
        if not math.isnan(value):
            break
    return None


def is_acceptable_quantity(value: float) -> bool:
    return math.isfinite(value) and value >= 0


_QUANTITY_START_BOUNDARY = re.compile(
    f"[{WS}(\\[{{\"'\u2018\u201c\u201d\u2019,;:~\\-\u2010-\u2015]"
)


def _is_quantity_start_boundary(text: str, start: int, nq_opts: NumericOptions) -> bool:
    if _test(_QUANTITY_START_BOUNDARY, _at(text, start - 1)):
        return True
    if _at(text, start - 1) != "/":
        return False
    window = text[max(0, start - 3) : start - 1]
    before = window[-1] if window else ""
    return not before or math.isnan(_nq(before, nq_opts))


@cache
def _cased_letter() -> re.Pattern[str]:
    return re.compile(f"[{unicode_class('Lu', 'Ll', 'Lt')}]")


@cache
def _letter() -> re.Pattern[str]:
    return re.compile(f"[{unicode_class('L')}]")


def is_trailing_quantity_start(text: str, start: int) -> bool:
    """``isTrailingQuantityStart``."""
    if start == 0:
        return True
    prev = text[start - 1]
    if _is_ws(prev) or prev in _TRAILING_PREFIX_CHARS:
        return True
    before_prev = text[start - 2] if start > 1 else ""
    if prev in ("x", "X"):
        return not _test(_letter(), before_prev)
    if prev == ",":
        return not (
            _test(_quantity_end_char(), before_prev)
            and _test(_quantity_digit(), _at(text, start))
        )
    if prev in ("/", "⁄"):
        return not _test(_quantity_end_char(), before_prev)
    return (
        not _test(_cased_letter(), prev)
        and not _test(_quantity_end_char(), prev)
        and prev not in _DECIMAL_SEPARATORS
    )


@dataclass(frozen=True, slots=True)
class _Trailing:
    value: float
    start_index: int


def match_trailing_quantity(
    text: str,
    nq_opts: NumericOptions,
    *,
    min_start: int = 0,
    is_start: Callable[[str, int], bool] | None = None,
    stop_at_rejected: bool = False,
) -> _Trailing | None:
    """``matchTrailingQuantity``: the longest suffix that parses as one acceptable
    quantity and starts on a word boundary."""
    low = min_start
    tally = create_quantity_tally(nq_opts.decimal_separator, True)
    slash = gap = -1
    i = len(text) - 1
    while i >= low:
        ch = text[i]
        if _test(_non_quantity_char(), ch) or not tally(ch):
            low = i + 1
            break
        if slash < 0 and _is_slash_like(ch):
            slash = i
        elif slash < 0 and gap < 0 and _digit_before_gap(text, i):
            gap = i
        i -= 1
    for start in range(low, len(text)):
        if start <= gap and start > slash:
            continue
        if _is_ws(text[start]):
            continue
        if start > 0 and not (
            is_start(text, start)
            if is_start is not None
            else _is_quantity_start_boundary(text, start, nq_opts)
        ):
            continue
        value = _nq(text[start:], nq_opts)
        if is_acceptable_quantity(value) or (
            stop_at_rejected and not math.isnan(value)
        ):
            return _Trailing(value, start)
    return None


# ---- measurements (``measurementScan.ts``, ``extractMeasurements.ts``)


@cache
def _quantity_char() -> re.Pattern[str]:
    return re.compile(f"[{_nd()}{_FRACTIONS}{_SUPER_SUB}]")


@cache
def _word_char() -> re.Pattern[str]:
    return re.compile(f"[{_letters_numbers()}_]")


_CONNECTOR = re.compile("[-\u2010-\u2015]\\Z")


@dataclass(frozen=True, slots=True)
class MeasurementContext:
    scanner: UomScanner
    lookup_maps: UnitLookupMaps
    ignored_lower: tuple[str, ...]
    nq_opts: NumericOptions
    normalize_uom: bool
    trailing_range_separator_regex: re.Pattern[str]


def _nq_opts(opts: ParseOptions) -> NumericOptions:
    return NumericOptions(
        decimal_separator=opts.decimal_separator,
        round=opts.round,
        big_int_on_overflow=False,
        verbose=False,
    )


def create_measurement_context(opts: ParseOptions) -> MeasurementContext:
    return MeasurementContext(
        scanner=get_uom_scanner(opts.additional_uoms, opts.measurement_units),
        lookup_maps=get_unit_lookup_maps(opts.additional_uoms),
        ignored_lower=tuple(_js_lower(u) for u in opts.ignore_uoms),
        nq_opts=_nq_opts(opts),
        normalize_uom=opts.normalize_uom,
        trailing_range_separator_regex=build_trailing_range_separator_regex(
            opts.range_separators
        ),
    )


def _has_word_boundaries(text: str, start: int, end: int) -> bool:
    matched = text[start:end]
    if (
        start > 0
        and _test(_word_char(), text[start - 1])
        and _test(_word_char(), matched[:1])
    ):
        return False
    return not (
        end < len(text)
        and _test(_word_char(), text[end])
        and _test(_word_char(), matched[-1:])
    )


def _trim_end(text: str) -> str:
    return text.rstrip(JS_WHITESPACE)


def scan_measurements(text: str, ctx: MeasurementContext) -> list[Measurement]:
    """``scanMeasurements``: unit first, then the quantity before it."""
    if _quantity_char().search(text) is None:
        return []
    regex = ctx.scanner.regex
    out: list[Measurement] = []
    previous_end = 0
    pos = 0
    while True:
        match = regex.search(text, pos)
        if match is None:
            break
        unit_start, unit_end = match.start(), match.end()
        if not _has_word_boundaries(text, unit_start, unit_end):
            pos = unit_start + 1
            continue
        unit_id = identify_unit_from_maps(
            match.group(0), ctx.lookup_maps, ctx.ignored_lower
        )
        if not unit_id:
            pos = unit_start + 1
            continue
        before = _trim_end(text[:unit_start])
        if _CONNECTOR.search(before):
            before = _trim_end(before[:-1])
        upper = match_trailing_quantity(before, ctx.nq_opts, min_start=previous_end)
        if upper is None:
            pos = unit_start + 1
            continue
        quantity, start_index = upper.value, upper.start_index
        quantity2: float | None = None
        before_quantity = before[:start_index]
        separator = ctx.trailing_range_separator_regex.search(before_quantity)
        if separator is not None:
            lower = match_trailing_quantity(
                before_quantity[: separator.start()],
                ctx.nq_opts,
                min_start=previous_end,
            )
            if lower is not None:
                quantity2 = quantity
                quantity = lower.value
                start_index = lower.start_index
        out.append(
            Measurement(
                quantity=quantity,
                quantity2=quantity2,
                unit_of_measure_id=unit_id,
                unit_of_measure=unit_id if ctx.normalize_uom else match.group(0),
                unit_type=ctx.scanner.definitions[unit_id].type,
                text=text[start_index:unit_end],
                start_index=start_index,
                end_index=unit_end,
            )
        )
        previous_end = unit_end
        # An empty match cannot happen (every unit string is non-empty).
        pos = unit_end
    return out


def _utf16(text: str, index: int) -> int:
    """A code-point index into ``text`` as the UTF-16 index JS gives it."""
    return js_length(text[:index])


def extract_measurements(
    text: str, options: ParseOptions = DEFAULT_OPTIONS
) -> list[Measurement]:
    """``extractMeasurements``: every quantity paired with a known unit in ``text``,
    its indices in UTF-16 code units as the package's."""
    found = scan_measurements(text, create_measurement_context(options))
    for m in found:
        m.start_index, m.end_index = (
            _utf16(text, m.start_index),
            _utf16(text, m.end_index),
        )
    return found


# ---- aligning a description to its line (``alignDescription.ts``)


@dataclass(frozen=True, slots=True)
class _Segment:
    desc_start: int
    desc_end: int
    line_start: int


def _common_prefix_length(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


def _common_suffix_length(a: str, b: str, most: int) -> int:
    limit = min(len(a), len(b), most)
    i = 0
    while i < limit and a[len(a) - 1 - i] == b[len(b) - 1 - i]:
        i += 1
    return i


def _js_last_index_of(text: str, sub: str, from_index: int) -> int:
    start = max(0, min(from_index, len(text)))
    return text.rfind(sub, 0, start + len(sub))


def _align_spliced_head(line: str, description: str) -> list[_Segment] | None:
    suffix_len = _common_suffix_length(line, description, len(description))
    head = description[: len(description) - suffix_len]
    head_start = line.find(head)
    suffix_start = len(line) - suffix_len
    if (
        suffix_len == 0
        or head_start == -1
        or head_start + len(head) > suffix_start
        or _js_last_index_of(line, head, suffix_start - len(head)) != head_start
    ):
        return None
    return [
        _Segment(0, len(head), head_start),
        _Segment(len(head), len(description), suffix_start),
    ]


def align_description(line: str, description: str) -> list[_Segment] | None:
    if description == "":
        return []
    first = line.find(description)
    if first != -1 and first == line.rfind(description):
        return [_Segment(0, len(description), first)]
    prefix_len = _common_prefix_length(line, description)
    suffix_len = _common_suffix_length(line, description, len(description) - prefix_len)
    if (
        prefix_len + suffix_len != len(description)
        or len(line) - suffix_len < prefix_len
    ):
        return _align_spliced_head(line, description)
    segments: list[_Segment] = []
    if prefix_len > 0:
        segments.append(_Segment(0, prefix_len, 0))
    if suffix_len > 0:
        segments.append(_Segment(prefix_len, len(description), len(line) - suffix_len))
    return segments


def map_span(
    alignment: list[_Segment] | None, start: int, end: int
) -> tuple[int, int] | None:
    if alignment is None:
        return None
    for segment in alignment:
        if start >= segment.desc_start and end <= segment.desc_end:
            offset = segment.line_start - segment.desc_start
            return start + offset, end + offset
    return None


# ---- the parse phases (``parsePhases.ts``)


@dataclass(frozen=True, slots=True)
class ParseContext:
    opts: ParseOptions
    lookup_maps: UnitLookupMaps
    nq_opts: NumericOptions
    ignored_lower: tuple[str, ...]
    group_header_regex: re.Pattern[str] | None
    range_separator_regex: re.Pattern[str]
    strip_prefix_regex: re.Pattern[str] | None
    trailing_context_regex: re.Pattern[str]
    trailing_range_separator_regex: re.Pattern[str]
    leading_quantity_prefix_regex: re.Pattern[str] | None
    uom_strings: list[str]
    measurement_ctx: MeasurementContext | None


def create_parse_context(opts: ParseOptions) -> ParseContext:
    maps = get_unit_lookup_maps(opts.additional_uoms)
    return ParseContext(
        opts=opts,
        lookup_maps=maps,
        nq_opts=_nq_opts(opts),
        ignored_lower=tuple(_js_lower(u) for u in opts.ignore_uoms),
        group_header_regex=build_prefix_pattern_regex(opts.group_header_patterns),
        range_separator_regex=build_range_separator_regex(opts.range_separators),
        strip_prefix_regex=build_strip_prefix_regex(opts.description_strip_prefixes),
        trailing_context_regex=build_trailing_context_regex(
            opts.trailing_quantity_context
        ),
        trailing_range_separator_regex=build_trailing_range_separator_regex(
            opts.range_separators
        ),
        leading_quantity_prefix_regex=build_leading_quantity_prefix_regex(
            opts.leading_quantity_prefixes
        ),
        uom_strings=collect_uom_strings(maps) if opts.partial_unit_matching else [],
        measurement_ctx=create_measurement_context(opts)
        if opts.description_measurements
        else None,
    )


@cache
def _next_word_regex() -> re.Pattern[str]:
    w = f"[{_letters_numbers()}_]"
    return re.compile(f"^({w}+(?:[.-]{w}+)*[-.]?)(?:[{WS}]+|\\Z)", _IU)  # js: /u


def strip_leading_quantity_prefixes(text: str, prefix: re.Pattern[str] | None) -> str:
    if not text or prefix is None:
        return text
    out = text.lstrip(JS_WHITESPACE)
    while out:
        found = prefix.match(out)
        if found is None or not found.group(0):
            break
        out = out[len(found.group(0)) :].lstrip(JS_WHITESPACE)
    return out


@dataclass(frozen=True, slots=True)
class _Unit:
    unit_id: str
    matched_text: str
    is_two_word: bool


def _identify_greedy_unit(
    single_word: str, two_word: str | None, ctx: ParseContext
) -> _Unit | None:
    if two_word:
        two = identify_unit_from_maps(two_word, ctx.lookup_maps, ctx.ignored_lower)
        if two:
            return _Unit(two, two_word, True)
    one = identify_unit_from_maps(single_word, ctx.lookup_maps, ctx.ignored_lower)
    return _Unit(one, single_word, False) if one else None


def _starts_with_quantity(text: str, ctx: ParseContext) -> bool:
    chars = text[:4]
    first = chars[0] if chars else None
    second = chars[1] if len(chars) > 1 else None
    return first is not None and (
        not math.isnan(_nq(first, ctx.nq_opts))
        or (
            first == ctx.opts.decimal_separator
            and second is not None
            and not math.isnan(_nq(first + second, ctx.nq_opts))
        )
    )


def _parse_leading_quantity(
    ingredient: Ingredient, text: str, ctx: ParseContext
) -> bool:
    leading = match_leading_quantity(text, ctx.nq_opts, is_acceptable_quantity)
    if leading is None:
        return False
    ingredient.quantity = leading.value
    ingredient.description = leading.rest
    return True


@cache
def _spaced_trailing_uom() -> re.Pattern[str]:
    return re.compile(f"(?<=[{WS}])(?:{uom_word_source()})\\Z", _IU)  # js: /u


@cache
def _uom_word() -> re.Pattern[str]:
    return re.compile(f"^(?:{uom_word_source()})\\Z", _IU)  # js: /u


@cache
def _glued_trailing_uom() -> re.Pattern[str]:
    q = quantity_end_class()
    return re.compile(f"[{q}](?P<uom>(?![{q}])[{_letters_numbers()}_][^{q}]*)\\Z")


@cache
def _ends_with_quantity_char() -> re.Pattern[str]:
    return re.compile(f"[{quantity_end_class()}]\\Z")


def _is_quantity1_start(text: str, start: int) -> bool:
    return not (
        _at(text, start) in ("-", "+") and _is_ws(_at(text, start + 1))
    ) and is_trailing_quantity_start(text, start)


def _is_quantity2_start(text: str, start: int) -> bool:
    return _at(text, start) not in ("-", ",") and is_trailing_quantity_start(
        text, start
    )


@dataclass(frozen=True, slots=True)
class _Range:
    sep_index: int
    quantity1: _Trailing | None


def _match_trailing_range(head: str, ctx: ParseContext) -> _Range | None:
    sep = ctx.trailing_range_separator_regex.search(head)
    if sep is None:
        return None
    before = _trim_end(head[: sep.start()])
    return _Range(
        sep.start(),
        match_trailing_quantity(
            before, ctx.nq_opts, is_start=_is_quantity1_start, stop_at_rejected=True
        )
        if _ends_with_quantity_char().search(before)
        else None,
    )


def _trailing_prefix_start(text: str, start: int) -> int:
    before = _trim_end(text[:start])
    if before.endswith("-"):
        before = _trim_end(before[:-1])
    prefix = before[-1:]
    if prefix in ("x", "X"):
        cut = _letter_at_end(before[-3:-1])
        return len(before) - 1 if not cut else len(before)
    return len(before) - 1 if prefix != "" and prefix in ",:-–—⨯" else len(before)


def _letter_at_end(text: str) -> bool:
    return text != "" and _test(_letter(), text[-1])


@dataclass(frozen=True, slots=True)
class _Expression:
    start: int
    rejected: bool
    quantity: float
    quantity2: float | None
    uom: str


def _match_trailing_quantity_expression(
    body: str, uom: str, ctx: ParseContext
) -> _Expression | None:
    end = _trim_end(body)
    if not _ends_with_quantity_char().search(end):
        return None
    last = match_trailing_quantity(end, ctx.nq_opts, is_start=_is_quantity2_start)
    if last is None:
        return None
    head = end[: last.start_index]
    signed = _match_trailing_range(head[:-1], ctx) if head.endswith("-") else None
    if signed is not None and signed.quantity1 is not None:
        return _Expression(signed.quantity1.start_index, True, math.nan, None, uom)
    found = _match_trailing_range(head, ctx)
    if found is not None and found.quantity1 is not None:
        value, start_index = found.quantity1.value, found.quantity1.start_index
        rejected = not is_acceptable_quantity(value)
        return _Expression(
            start_index if rejected else _trailing_prefix_start(end, start_index),
            rejected,
            value,
            last.value,
            uom,
        )
    return _Expression(
        _trailing_prefix_start(end, last.start_index), False, last.value, None, uom
    )


_SPLIT_WS = re.compile(f"[{WS}]+")


def _parse_trailing_quantity(
    ingredient: Ingredient, text: str, ctx: ParseContext
) -> bool:
    candidates: list[tuple[str, str]] = []
    spaced = _spaced_trailing_uom().search(text)
    if spaced is not None:
        candidates.append((text[: spaced.start()], spaced.group(0)))
    glued_match = _glued_trailing_uom().search(text)
    glued = glued_match.group("uom") if glued_match is not None else None
    if glued and _uom_word().match(glued):
        candidates.append((text[: len(text) - len(glued)], glued))
    candidates.append((text, ""))
    best: _Expression | None = None
    for body, uom in candidates:
        found = _match_trailing_quantity_expression(body, uom, ctx)
        if found is not None and (best is None or found.start <= best.start):
            best = found
    if best is None or best.rejected:
        return False
    uom_raw = best.uom
    if uom_raw and _js_lower(uom_raw) in ctx.ignored_lower:
        ingredient.description = text
        return True
    ingredient.description = js_trim(text[: best.start])
    ingredient.quantity = best.quantity
    ingredient.quantity2 = best.quantity2
    if uom_raw:
        words = (
            _SPLIT_WS.split(js_trim(ingredient.description))
            if ingredient.description
            else None
        )
        unit = _identify_greedy_unit(
            uom_raw, f"{words[-1]} {uom_raw}" if words else None, ctx
        )
        if unit is not None:
            if unit.is_two_word and words is not None:
                ingredient.description = " ".join(words[:-1])
            ingredient.unit_of_measure_id = unit.unit_id
            ingredient.unit_of_measure = (
                unit.unit_id if ctx.opts.normalize_uom else unit.matched_text
            )
        elif ctx.trailing_context_regex.search(ingredient.description):
            ingredient.description += f" {uom_raw}"
    return True


def _parse_plain_description(
    ingredient: Ingredient, text: str, ctx: ParseContext
) -> None:
    ingredient.description = text
    if text.endswith(":") or (
        ctx.group_header_regex is not None and ctx.group_header_regex.search(text)
    ):
        ingredient.is_group_header = True


def _parse_range_quantity2(ingredient: Ingredient, ctx: ParseContext) -> None:
    if ingredient.quantity is None:
        return
    found = ctx.range_separator_regex.search(ingredient.description)
    if found is None:
        return
    text = strip_leading_quantity_prefixes(
        js_trim(ingredient.description[len(found.group(1)) :]),
        ctx.leading_quantity_prefix_regex,
    )
    if not _starts_with_quantity(text, ctx):
        return
    second = match_leading_quantity(text, ctx.nq_opts, is_acceptable_quantity)
    if second is not None:
        ingredient.quantity2 = second.value
        ingredient.description = second.rest


def _js_rindex(text: str, sub: str, before: int) -> int:
    """``text.lastIndexOf(sub, before)`` (``before`` may be negative: -1 then)."""
    if before < 0:
        return 0 if text.startswith(sub) else -1
    return text.rfind(sub, 0, before + len(sub))


def _identify_slashed_leading_unit(
    ingredient: Ingredient, first_word: str, remaining: str, ctx: ParseContext
) -> None:
    slash = first_word.rfind("/")
    while slash > 0:
        if _starts_with_quantity(first_word[slash + 1 :], ctx):
            unit_word = first_word[:slash]
            unit_id = identify_unit_from_maps(
                unit_word, ctx.lookup_maps, ctx.ignored_lower
            )
            if unit_id:
                ingredient.unit_of_measure_id = unit_id
                ingredient.unit_of_measure = (
                    unit_id if ctx.opts.normalize_uom else unit_word
                )
                ingredient.description = js_trim(f"{first_word[slash:]} {remaining}")
                return
        slash = _js_rindex(first_word, "/", slash - 1)


def _identify_unit_at_start(ingredient: Ingredient, ctx: ParseContext) -> None:
    found = _first_word_regex().match(ingredient.description)
    if found is None:
        return
    first_word = _SPLIT_WS.sub(" ", found.group(1))
    remaining = js_trim(found.group(2) or "")
    if not remaining:
        _identify_slashed_leading_unit(ingredient, first_word, "", ctx)
        return
    next_words = _next_word_regex().match(remaining)
    final_desc = (
        js_trim(remaining[len(next_words.group(0)) :]) if next_words else remaining
    )
    two_word_eligible = next_words is not None and (
        ingredient.quantity is not None or bool(final_desc)
    )
    unit = _identify_greedy_unit(
        first_word,
        f"{first_word} {next_words.group(1)}"
        if two_word_eligible and next_words is not None
        else None,
        ctx,
    )
    if unit is None:
        _identify_slashed_leading_unit(ingredient, first_word, remaining, ctx)
        return
    ingredient.unit_of_measure_id = unit.unit_id
    ingredient.unit_of_measure = (
        unit.unit_id if ctx.opts.normalize_uom else unit.matched_text
    )
    ingredient.description = final_desc if unit.is_two_word else remaining


_LEADING_PARENTHETICAL = re.compile(f"^(\\([^()]*\\))[{WS}]+([^{WS}]{_DOT}*)\\Z")


def _identify_leading_unit(ingredient: Ingredient, ctx: ParseContext) -> str:
    parenthetical = (
        None
        if ingredient.quantity is None
        else _LEADING_PARENTHETICAL.match(ingredient.description)
    )
    if parenthetical is None:
        _identify_unit_at_start(ingredient, ctx)
        return ""
    rest = replace(
        ingredient,
        unit_of_measure_id=None,
        unit_of_measure=None,
        description=parenthetical.group(2),
    )
    _identify_unit_at_start(rest, ctx)
    if not rest.unit_of_measure_id:
        return ""
    head = f"{parenthetical.group(1)} "
    ingredient.unit_of_measure_id = rest.unit_of_measure_id
    ingredient.unit_of_measure = rest.unit_of_measure
    ingredient.description = head + rest.description
    return head


def _identify_partial_unit(ingredient: Ingredient, ctx: ParseContext) -> None:
    if (
        ingredient.unit_of_measure_id
        or not ctx.opts.partial_unit_matching
        or not ingredient.description
    ):
        return
    lower = _js_lower(ingredient.description)
    for uom in ctx.uom_strings:
        idx = lower.find(_js_lower(uom))
        if idx == -1:
            continue
        matched = ingredient.description[idx : idx + len(uom)]
        unit_id = identify_unit_from_maps(matched, ctx.lookup_maps, ctx.ignored_lower)
        if not unit_id:
            continue
        new_desc = " ".join(
            part
            for part in (
                js_trim(ingredient.description[:idx]),
                js_trim(ingredient.description[idx + len(uom) :]),
            )
            if part
        )
        if not new_desc:
            continue
        ingredient.unit_of_measure_id = unit_id
        ingredient.unit_of_measure = unit_id if ctx.opts.normalize_uom else matched
        ingredient.description = new_desc
        break


def _strip_description_prefix(
    ingredient: Ingredient, ctx: ParseContext, head: str
) -> None:
    regex = ctx.strip_prefix_regex
    if ctx.opts.allow_leading_of or regex is None:
        return
    text = ingredient.description[len(head) :]
    if regex.search(text):
        ingredient.description = head + regex.sub("", text, count=1)


def _collect_description_measurements(
    ingredient: Ingredient, line: str, ctx: ParseContext
) -> None:
    if ctx.measurement_ctx is None:
        return
    if ingredient.is_group_header:
        ingredient.description_measurements = []
        return
    found = scan_measurements(ingredient.description, ctx.measurement_ctx)
    alignment = align_description(line, ingredient.description) if found else None
    description = ingredient.description
    for m in found:
        # Aligned in code points, then each index as JS counts it (UTF-16 units).
        span = map_span(alignment, m.start_index, m.end_index)
        m.source_start_index, m.source_end_index = (
            (_utf16(line, span[0]), _utf16(line, span[1])) if span else (None, None)
        )
        m.start_index = _utf16(description, m.start_index)
        m.end_index = _utf16(description, m.end_index)
    ingredient.description_measurements = found


def parse_ingredient_line(
    line: str, source_index: int, ctx: ParseContext
) -> Ingredient:
    """``parseIngredientLine``: one trimmed, non-empty line, phase by phase."""
    ingredient = Ingredient()
    if ctx.opts.include_meta:
        ingredient.meta = (line, source_index)
    text = strip_leading_quantity_prefixes(line, ctx.leading_quantity_prefix_regex)
    if not (
        _starts_with_quantity(text, ctx)
        and _parse_leading_quantity(ingredient, text, ctx)
    ) and not _parse_trailing_quantity(ingredient, text, ctx):
        _parse_plain_description(ingredient, text, ctx)
    _parse_range_quantity2(ingredient, ctx)
    head = _identify_leading_unit(ingredient, ctx)
    _identify_partial_unit(ingredient, ctx)
    _strip_description_prefix(ingredient, ctx, head)
    _collect_description_measurements(ingredient, line, ctx)
    return ingredient


_NEW_LINE = re.compile(r"\r?\n")


def parse_ingredient(
    text: str | Sequence[str], options: ParseOptions = DEFAULT_OPTIONS
) -> list[Ingredient]:
    """``parseIngredient``: each non-blank line as an ``Ingredient``."""
    ctx = create_parse_context(options)
    lines = _NEW_LINE.split(text) if isinstance(text, str) else list(text)
    out: list[Ingredient] = []
    for index, raw in enumerate(lines):
        line = js_trim(raw)
        if line:
            out.append(parse_ingredient_line(line, index, ctx))
    return out
