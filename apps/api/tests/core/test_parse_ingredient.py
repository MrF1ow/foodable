# ruff: noqa: RUF001 - the package's own unicode inputs
"""``core/parse_ingredient`` answers as the npm ``parse-ingredient`` 3.2.1 does: a
differential test runs both on the recorded lines of the TS import tests and on
generated ones (unicode fractions, ranges, mixed numbers, roman numerals, units, "to
taste" lines, odd whitespace)."""

import json
import math
import random
from typing import Any, cast

from foodable_api.core.js_number import number_to_string
from foodable_api.core.parse_ingredient import (
    Ingredient,
    Measurement,
    ParseOptions,
    convert_unit,
    extract_measurements,
    identify_unit,
    parse_ingredient,
)
from tests.support.bun_eval import bun_eval
from tests.support.ingredient_corpus import CORPUS

_PI = """
const pi = await import(Bun.resolveSync("parse-ingredient", server));
const num = (v) => v == null ? null : Object.is(v, -0) ? "-0" : String(v);
const m = (x) => ({
    quantity: num(x.quantity), quantity2: num(x.quantity2),
    unitOfMeasureID: x.unitOfMeasureID, unitOfMeasure: x.unitOfMeasure,
    unitType: x.unitType, text: x.text, startIndex: x.startIndex,
    endIndex: x.endIndex, sourceStartIndex: x.sourceStartIndex ?? null,
    sourceEndIndex: x.sourceEndIndex ?? null,
});
const ing = (x) => ({
    quantity: num(x.quantity), quantity2: num(x.quantity2),
    unitOfMeasureID: x.unitOfMeasureID, unitOfMeasure: x.unitOfMeasure,
    description: x.description, isGroupHeader: x.isGroupHeader,
    meta: x.meta ? [x.meta.sourceText, x.meta.sourceIndex] : null,
    descriptionMeasurements: x.descriptionMeasurements
        ? x.descriptionMeasurements.map(m) : null,
});
return input.map(([kind, text, opts]) => {
    try {
        return kind === "parse"
            ? pi.parseIngredient(text, opts).map(ing)
            : pi.extractMeasurements(text, opts).map(m);
    } catch (e) {
        return `threw ${e}`;
    }
});
"""

# The options the TS server passes (``ingredient-lines.ts``), the defaults, and the
# rest of what the package can be asked.
_OPTIONS: list[dict[str, Any]] = [
    {"ignoreUOMs": ["small", "medium", "large", "sm", "med", "md", "lg"]},
    {},
    {"normalizeUOM": True, "includeMeta": True},
    {"descriptionMeasurements": True},
    {"partialUnitMatching": True},
    {"decimalSeparator": ",", "allowLeadingOf": True},
    {"rangeSeparators": ["bis"], "trailingQuantityContext": ["von"]},
    {"measurementUnits": "convertible", "descriptionMeasurements": True},
]


def _py_options(raw: dict[str, Any]) -> ParseOptions:
    keys = {
        "ignoreUOMs": "ignore_uoms",
        "normalizeUOM": "normalize_uom",
        "includeMeta": "include_meta",
        "descriptionMeasurements": "description_measurements",
        "partialUnitMatching": "partial_unit_matching",
        "decimalSeparator": "decimal_separator",
        "allowLeadingOf": "allow_leading_of",
        "rangeSeparators": "range_separators",
        "trailingQuantityContext": "trailing_quantity_context",
        "measurementUnits": "measurement_units",
    }
    options: dict[str, Any] = {
        keys[k]: tuple(cast("list[Any]", v)) if isinstance(v, list) else v
        for k, v in raw.items()
    }
    return ParseOptions(**options)


def _num(value: float | None) -> str | None:
    if value is None:
        return None
    if value == 0 and math.copysign(1, value) < 0:
        return "-0"
    return number_to_string(value)


def _m(x: Measurement) -> dict[str, Any]:
    return {
        "quantity": _num(x.quantity),
        "quantity2": _num(x.quantity2),
        "unitOfMeasureID": x.unit_of_measure_id,
        "unitOfMeasure": x.unit_of_measure,
        "unitType": x.unit_type,
        "text": x.text,
        "startIndex": x.start_index,
        "endIndex": x.end_index,
        "sourceStartIndex": x.source_start_index,
        "sourceEndIndex": x.source_end_index,
    }


def _ing(x: Ingredient) -> dict[str, Any]:
    return {
        "quantity": _num(x.quantity),
        "quantity2": _num(x.quantity2),
        "unitOfMeasureID": x.unit_of_measure_id,
        "unitOfMeasure": x.unit_of_measure,
        "description": x.description,
        "isGroupHeader": x.is_group_header,
        "meta": list(x.meta) if x.meta else None,
        "descriptionMeasurements": None
        if x.description_measurements is None
        else [_m(m) for m in x.description_measurements],
    }


def _python(kind: str, text: str, opts: dict[str, Any]) -> Any:
    options = _py_options(opts)
    if kind == "parse":
        return [_ing(x) for x in parse_ingredient(text, options)]
    return [_m(x) for x in extract_measurements(text, options)]


_QUANTITIES = ["1", "2", "1/2", "1 1/2", "1½", "½", "⅓", "0.5", ".25", "1,5",
    "1-2", "1 - 2", "1 to 2", "2 or 3", "1–2", "XII", "Ⅳ", "١", "1e2", "10",
    "3/4", "1⁄2", "²/₃", "x2", "1/0"]  # fmt: skip
_UNITS = ["", "cup", "cups", "c", "C", "T", "t", "tbsp", "Tbsp.", "tsp", "g", "kg",
    "mg", "ml", "mL", "l", "L", "oz", "fl oz", "fluid ounces", "lb", "lbs.", "pinch",
    "clove", "cloves", "can", "large", "lg", "medium", "dozen", "in.", "inch",
    "pkg.", "pt", "qt", "gal", "stick", "head", "sprig", "bunch"]  # fmt: skip
_NAMES = ["flour", "sugar, divided", "eggs", "salt to taste", "olive oil (extra "
    "virgin)", "of milk", "garlic, minced", "for garnish", "(15 oz) can beans",
    "butter, softened*", "basil, optional", "chicken thighs", "into 1-inch cubes",
    "fresh herbs: parsley", "water", "To serve", "Cayenne", "大さじ"]  # fmt: skip
_GLUE = [" ", "  ", " ", "\t", "", " - ", ", "]


def _generated(seed: int, count: int) -> list[str]:
    rng = random.Random(seed)  # noqa: S311 - a repeatable corpus, not a secret
    lines: list[str] = []
    for _ in range(count):
        q, u, n, g = (
            rng.choice(_QUANTITIES),
            rng.choice(_UNITS),
            rng.choice(_NAMES),
            rng.choice(_GLUE),
        )
        shape = rng.randrange(4)
        if shape == 0:
            lines.append(f"{q}{g}{u} {n}".strip())
        elif shape == 1:
            lines.append(f"{n}{g}{q} {u}".strip())
        elif shape == 2:
            lines.append(f"{n}{g}{q}{u}")
        else:
            lines.append(f"  {q} {u}{g}{n} ({q} {u})  ")
    return lines


def _compare(cases: list[tuple[str, str, dict[str, Any]]]) -> list[Any]:
    js = bun_eval(_PI, cases)
    diffs: list[Any] = []
    for (kind, text, opts), expected in zip(cases, js, strict=True):
        try:
            actual = _python(kind, text, opts)
        except Exception as err:
            actual = f"threw {err!r}"
        if actual != expected:
            diffs.append(
                {"kind": kind, "text": text, "opts": opts, "js": expected, "py": actual}
            )
    return diffs


def test_the_recorded_lines_parse_as_parse_ingredient_parses_them() -> None:
    cases = [("parse", line, opts) for line in CORPUS for opts in _OPTIONS[:2]]
    diffs = _compare(cases)
    assert diffs == [], json.dumps(diffs[:5], ensure_ascii=False)


def test_generated_lines_parse_as_parse_ingredient_parses_them() -> None:
    lines = _generated(11, 1500)
    cases = [
        ("parse", line, _OPTIONS[i % len(_OPTIONS)]) for i, line in enumerate(lines)
    ]
    cases += [("parse", line, _OPTIONS[0]) for line in lines]
    diffs = _compare(cases)
    assert diffs == [], json.dumps(diffs[:5], ensure_ascii=False)


def test_measurements_are_found_as_extract_measurements_finds_them() -> None:
    texts = [*CORPUS[::3], *_generated(5, 400)]
    cases = [("extract", text, opts) for text in texts for opts in ({}, _OPTIONS[0])]
    diffs = _compare(cases)
    assert diffs == [], json.dumps(diffs[:5], ensure_ascii=False)


def test_a_mixed_number_with_its_unit_and_note() -> None:
    [got] = parse_ingredient("1 ½ cups flour, sifted")
    assert (got.quantity, got.unit_of_measure_id, got.unit_of_measure) == (
        1.5,
        "cup",
        "cups",
    )
    assert got.description == "flour, sifted"


def test_a_range_and_a_group_header() -> None:
    first, header = parse_ingredient("1-2 tbsp oil\nFor the icing:")
    assert (first.quantity, first.quantity2, first.unit_of_measure_id) == (
        1,
        2,
        "tablespoon",
    )
    assert header.is_group_header
    assert header.description == "For the icing:"


def test_an_ignored_size_word_is_part_of_the_name() -> None:
    [got] = parse_ingredient("2 large eggs", ParseOptions(ignore_uoms=("large",)))
    assert (got.quantity, got.unit_of_measure_id, got.description) == (
        2,
        None,
        "large eggs",
    )


def test_units_are_told_apart_by_case_and_converted() -> None:
    assert identify_unit("T") == "tablespoon"
    assert identify_unit("t") == "teaspoon"
    assert convert_unit(1, "cup", "milliliter") == 236.58824
    assert convert_unit(1, "cup", "gram") is None


def test_indices_count_utf_16_code_units_as_javascript_does() -> None:
    # An emoji is one code point but two UTF-16 units: every index after one is
    # the package's, not one lower.
    rng = random.Random(23)  # noqa: S311 - a repeatable corpus, not a secret
    emoji = ["🥚", "🍋", "🧂", "é", "𝟙"]
    texts = [
        line.replace(" ", f" {rng.choice(emoji)} ", 1)
        if i % 2
        else f"{rng.choice(emoji)}{line}"
        for i, line in enumerate(_generated(29, 300))
    ]
    texts += ["🥚 2 eggs, about 100 g", "🍋 juice of 1 lemon (30 ml) 🍋 plus 2 tbsp"]
    with_measurements = [o for o in _OPTIONS if o.get("descriptionMeasurements")]
    cases: list[tuple[str, str, dict[str, Any]]] = [("extract", t, {}) for t in texts]
    cases += [("parse", t, o) for t in texts for o in with_measurements]
    diffs = _compare(cases)
    assert with_measurements
    assert diffs == [], json.dumps(diffs[:5], ensure_ascii=False)
