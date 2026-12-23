"""quantity.py against the TypeScript original in Bun, over a generated corpus:
``to_grams``, ``from_grams`` and ``convert_quantity``. A difference is a port bug."""

import random
from typing import Any

import pytest

from foodable_api.core.quantity import (
    _TO_CANONICAL,  # pyright: ignore[reportPrivateUsage]
    ConversionRow,
    Converted,
    Factors,
    Measure,
    Refused,
    ResolvedFactors,
    ServingLine,
    convert_amount,
    convert_quantity,
    density_from_serving,
    dimension_of,
    from_grams,
    measures_in_label,
    resolve_factors,
    to_grams,
)
from tests.support.bun_eval import bun_eval

SEED = 20261203
UNITS = sorted(_TO_CANONICAL)


def _factors(rng: random.Random) -> dict[str, Any] | None:
    if rng.random() < 0.2:
        return None
    pick = [None, 0, -1, 0.5, 1, 1.03, 50, 113.4]
    return {"gramsPerEach": rng.choice(pick), "gramsPerMl": rng.choice(pick)}


def test_unit_conversion_matches_typescript() -> None:
    rng = random.Random(SEED)  # noqa: S311 - a repeatable corpus
    cases: list[dict[str, Any]] = []
    for _ in range(600):
        unit = rng.choice([*UNITS, "handful", "G", ""])
        to = rng.choice(UNITS)
        amount = rng.choice([0, 1, 0.25, 2.5, 48, 1000, 1e-7, 123456.789, -3])
        cases.append({"amount": amount, "unit": unit, "to": to, "food": _factors(rng)})
    got = bun_eval(
        """
const src = server + "/src";
const fq = await import(src + "/domain/food-quantity.ts");
const q = await import(src + "/domain/quantity.ts");
return input.map((c) => {
    let converted = null;
    try {
        if (q.isQuantityUnit(c.unit) && q.dimensionOf(c.unit) === q.dimensionOf(c.to)) {
            converted = q.convertQuantity({ amount: c.amount, unit: c.unit }, c.to).amount;
        }
    } catch { converted = "error"; }
    return [fq.toGrams({ amount: c.amount, unit: c.unit }, c.food),
            fq.fromGrams(c.amount, c.to, c.food), converted];
});
""",
        cases,
    )

    def factors(raw: dict[str, Any] | None) -> Factors | None:
        if raw is None:
            return None
        return Factors(
            grams_per_each=raw["gramsPerEach"], grams_per_ml=raw["gramsPerMl"]
        )

    ours: list[list[Any]] = []
    for c in cases:
        converted: Any = None
        if c["unit"] in _TO_CANONICAL and dimension_of(c["unit"]) == dimension_of(
            c["to"]
        ):
            try:
                converted = convert_quantity(c["amount"], c["unit"], c["to"])
            except ValueError:
                converted = "error"
        ours.append(
            [
                to_grams(c["amount"], c["unit"], factors(c["food"])),
                from_grams(c["amount"], c["to"], factors(c["food"])),
                converted,
            ]
        )
    assert ours == got


# ---- converting an amount for a food (d3bb0311 unit-conversion.test.ts
#      "convertAmount"): the unit table within a dimension, a factor across one,
#      and a missing factor or an unknown unit refused by name


def _row(**over: Any) -> ConversionRow:
    base: dict[str, Any] = {
        "id": "plain",
        "name": "Heavy cream",
        "grams_per_ml": None,
        "grams_per_each": None,
        "serving": None,
    }
    base.update(over)
    return ConversionRow(**base)


_NONE = ResolvedFactors(grams_per_ml=None, grams_per_each=None)
_CREAM = resolve_factors(_row(grams_per_ml=1.01), None)


def test_within_a_dimension_the_unit_table_is_enough() -> None:
    pint = convert_amount(1, "pint", "cup", _NONE)
    assert isinstance(pint, Converted)
    assert (pint.unit, pint.amount) == ("cup", 1.97)
    pounds = convert_amount(2, "lbs", "g", _NONE)
    assert isinstance(pounds, Converted)
    assert pounds.amount == 907


def test_volume_to_weight_uses_grams_per_ml_and_records_where_it_came_from() -> None:
    r = convert_amount(1, "pint", "g", _CREAM, "Heavy cream")
    assert isinstance(r, Converted)
    assert r.amount == 478
    assert [s.kind for s in r.steps] == ["table", "grams_per_ml"]


def test_volume_to_weight_without_a_factor_is_refused_naming_it() -> None:
    r = convert_amount(1, "cup", "g", _NONE, "Flour")
    assert isinstance(r, Refused)
    assert r.reason == "missing_grams_per_ml"
    assert "Flour has no grams per ml" in r.message


def test_a_count_needs_grams_per_item_and_count_to_volume_needs_both() -> None:
    garlic = resolve_factors(_row(name="Garlic", grams_per_each=5), None)
    each = convert_amount(3, "each", "g", garlic)
    assert isinstance(each, Converted)
    assert each.amount == 15
    tbsp = convert_amount(3, "each", "tbsp", garlic, "Garlic")
    assert isinstance(tbsp, Refused)
    assert tbsp.reason == "missing_grams_per_ml"
    grams = convert_amount(100, "g", "each", _NONE, "Garlic")
    assert isinstance(grams, Refused)
    assert grams.reason == "missing_grams_per_each"


def test_an_unknown_unit_is_refused_never_read_as_grams() -> None:
    r = convert_amount(1, "bunch", "g", _CREAM)
    assert isinstance(r, Refused)
    assert (r.reason, r.unknown_unit) == ("unknown_unit", "bunch")


# ---- grams per ml from a serving line (the deleted web unit-conversion tests'
#      "densityFromServing", "measuresInLabel" and "resolveFactors")


def _serving(label: str, amount: float, unit: Any) -> ServingLine:
    return ServingLine(label=label, amount=amount, unit=unit)


@pytest.mark.parametrize(
    ("label", "amount", "unit", "density"),
    [
        ("2 tbsp (30 g)", 30, "g", 1.0),
        ("2 Tbsp (32g)", 32, "g", 1.067),
        ("1/4 cup (30 g)", 30, "g", 0.5),
        ("\u00bd cup (120 ml) 113 g", 113, "g", 0.942),
    ],
)
def test_a_line_that_states_a_volume_and_a_weight_gives_grams_per_ml(
    label: str, amount: float, unit: str, density: float
) -> None:
    assert density_from_serving(_serving(label, amount, unit)) == density


@pytest.mark.parametrize(
    ("label", "amount", "unit"),
    [
        # A database can store "1 tbsp (15 ml)" as 15 g by assuming 1 g = 1 ml.
        ("1 tbsp (15 ml)", 15, "g"),
        ("2 tbsp", 30, "g"),
        ("1 cup (240 ml)", 240, "ml"),
        ("30 g", 30, "g"),
    ],
)
def test_a_line_with_only_one_side_is_not_evidence_whatever_the_amount_says(
    label: str, amount: float, unit: str
) -> None:
    assert density_from_serving(_serving(label, amount, unit)) is None


def test_no_serving_gives_no_density() -> None:
    assert density_from_serving(None) is None


def test_a_serving_amount_that_disagrees_with_its_own_line_is_refused() -> None:
    assert density_from_serving(_serving("2 tbsp (30 g)", 45, "g")) is None


@pytest.mark.parametrize(
    ("label", "amount", "unit"),
    [
        ("1 tsp (40 g)", 40, "g"),  # 8 g per ml, above any food
        ("1 cup (1 g)", 1, "g"),  # 0.004 g per ml, below any food
    ],
)
def test_a_density_no_food_has_is_refused(label: str, amount: float, unit: str) -> None:
    assert density_from_serving(_serving(label, amount, unit)) is None


def test_measures_read_fractions_and_fluid_ounces() -> None:
    assert measures_in_label("1 1/2 cups (8 fl oz)") == [
        Measure(1.5, "cup"),
        Measure(8, "fl oz"),
    ]


def test_the_usual_product_is_read_before_the_plain_food_and_stored_before_a_serving() -> (
    None
):
    plain = _row(grams_per_ml=0.9, grams_per_each=5)
    product = _row(
        id="prod",
        name="Kirkland Heavy Cream",
        serving=_serving("1 tbsp (15 g)", 15, "g"),
    )
    f = resolve_factors(plain, product)
    assert f.grams_per_ml is not None
    assert (f.grams_per_ml.value, f.grams_per_ml.source) == (1.0, "product_serving")
    assert f.grams_per_ml.food_id == "prod"
    assert f.grams_per_ml.serving_label == "1 tbsp (15 g)"
    assert f.grams_per_each is not None
    assert (f.grams_per_each.value, f.grams_per_each.source) == (5, "food")
    stored = resolve_factors(
        plain,
        _row(
            id="prod",
            name="Kirkland Heavy Cream",
            grams_per_ml=1.01,
            serving=_serving("1 tbsp (15 g)", 15, "g"),
        ),
    )
    assert stored.grams_per_ml is not None
    assert (stored.grams_per_ml.value, stored.grams_per_ml.source) == (1.01, "product")


def test_a_stored_density_is_read_before_the_one_its_own_serving_label_states() -> None:
    row = _row(grams_per_ml=0.9, serving=_serving("2 tbsp (30 g)", 30, "g"))
    f = resolve_factors(row, None)
    assert f.grams_per_ml is not None
    assert (f.grams_per_ml.value, f.grams_per_ml.source) == (0.9, "food")
    assert f.grams_per_ml.serving_label is None


def test_the_plain_foods_serving_is_read_when_nothing_is_stored() -> None:
    row = _row(serving=_serving("2 tbsp (30 g)", 30, "g"))
    f = resolve_factors(row, _row(id="prod"))
    assert f.grams_per_ml is not None
    assert (f.grams_per_ml.value, f.grams_per_ml.source) == (1.0, "food_serving")
    assert f.grams_per_ml.food_id == "plain"


def test_nothing_stored_and_no_usable_serving_leaves_the_factor_unknown() -> None:
    assert resolve_factors(_row(), None) == ResolvedFactors(
        grams_per_ml=None, grams_per_each=None
    )
