"""quantity.py against the TypeScript original in Bun, over a generated corpus:
``to_grams``, ``from_grams`` and ``convert_quantity``. A difference is a port bug."""

import random
from dataclasses import replace
from typing import Any, cast

import pytest

from foodable_api.core import quantity as quantity_module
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
    nutrition_scale_amount,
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


# ---- numbers that are one serving's (a quick log's own numbers in use)


@pytest.mark.parametrize("each", [None, 100.0, 340.0])
def test_a_per_serving_food_s_each_is_the_count_times_its_numbers_whatever_the_weight_holds(
    each: float | None,
) -> None:
    food = Factors(grams_per_each=each, nutrition_basis="100g", per_serving=True)
    assert nutrition_scale_amount(2, "each", food) == 200
    assert nutrition_scale_amount(0.25, "each", food) == 25
    assert nutrition_scale_amount(1, "each", food) == 100


@pytest.mark.parametrize("basis", ["100g", "100ml", None])
@pytest.mark.parametrize(
    "unit", ["g", "kg", "mg", "oz", "lb", "ml", "l", "tsp", "cup", "pint", "gallon"]
)
def test_a_per_serving_food_has_no_amount_in_a_weight_or_volume_to_scale_by(
    basis: str | None, unit: str
) -> None:
    food = Factors(
        grams_per_each=340, grams_per_ml=1.03, nutrition_basis=basis, per_serving=True
    )
    assert nutrition_scale_amount(300, unit, food) is None
    assert (
        nutrition_scale_amount(300, unit, replace(food, per_serving=False)) is not None
    )


@pytest.mark.parametrize("unit", ["serving", "bunch", "", "Each", "pint "])
def test_a_per_serving_food_scales_by_no_unit_the_table_does_not_know(
    unit: str,
) -> None:
    food = Factors(grams_per_each=100, nutrition_basis="100g", per_serving=True)
    assert nutrition_scale_amount(1, unit, food) is None


def test_a_per_serving_food_converts_nothing_between_each_and_a_weight() -> None:
    weighed = Factors(grams_per_each=340, per_serving=True)
    assert to_grams(2, "each", weighed) is None
    assert from_grams(680, "each", weighed) is None
    assert to_grams(2, "each", replace(weighed, per_serving=False)) == 680
    assert to_grams(300, "g", weighed) == 300


# ---- the refusal of a food whose numbers are one serving's


def _per_serving_factors(**over: Any) -> ResolvedFactors:
    """A quick log's factors: a weight per piece typed on it, and a density when asked."""
    plain = resolve_factors(_row(name="Burrito", grams_per_each=340, **over), None)
    return replace(plain, per_serving=True)


@pytest.mark.parametrize(
    ("unit", "to"),
    [
        ("each", "g"),
        ("g", "each"),
        ("each", "kg"),
        ("lb", "each"),
        ("each", "ml"),
        ("cup", "each"),
    ],
)
@pytest.mark.parametrize("density", [None, 1.03], ids=["no density", "a density"])
def test_a_per_serving_food_refuses_a_count_to_a_weight_or_a_volume_and_says_why(
    unit: str, to: str, density: float | None
) -> None:
    refused = convert_amount(
        2, unit, to, _per_serving_factors(grams_per_ml=density), "Burrito"
    )
    assert isinstance(refused, Refused)
    assert refused.reason == "missing_grams_per_each"
    assert refused.message == (
        f"Burrito's numbers are for one serving, so {unit} and {to} cannot be "
        "converted. Nothing converts it by weight until its real numbers per 100 g "
        "are typed."
    )
    # The same food read as any other converts by the weight it holds, and by a
    # density when the amount is a volume.
    ordinary = convert_amount(
        2,
        unit,
        to,
        replace(_per_serving_factors(grams_per_ml=density), per_serving=False),
    )
    by_volume = "volume" in (dimension_of(unit), dimension_of(to))
    assert isinstance(ordinary, Converted) is (density is not None or not by_volume)


def test_a_per_serving_food_refuses_only_what_needs_the_weight_it_holds() -> None:
    factors = _per_serving_factors(grams_per_ml=1.03)
    refused = convert_amount(2, "each", "g", factors, "Burrito")
    assert isinstance(refused, Refused)
    assert refused.reason == "missing_grams_per_each"
    # What the unit table alone converts, or a density alone, is as for any food.
    table = convert_amount(500, "g", "oz", factors)
    assert isinstance(table, Converted)
    assert table.amount == 17.6
    count = convert_amount(2, "each", "each", factors)
    assert isinstance(count, Converted)
    assert count.amount == 2
    density = convert_amount(100, "ml", "g", factors)
    assert isinstance(density, Converted)
    assert density.amount == 103
    # Without a density the volume still asks for the one it lacks, as for any food.
    lacking = convert_amount(100, "ml", "g", _per_serving_factors(), "Burrito")
    assert isinstance(lacking, Refused)
    assert lacking.reason == "missing_grams_per_ml"
    assert "Burrito has no grams per ml" in lacking.message


# ---- two foods of one family, one of them a serving's numbers


@pytest.mark.parametrize("weight", [None, 340.0])
@pytest.mark.parametrize("other_weight", [None, 120.0])
def test_pieces_and_grams_never_meet_when_either_food_is_one_serving_s(
    weight: float | None, other_weight: float | None
) -> None:
    serving = Factors(grams_per_each=weight, grams_per_ml=1.0, per_serving=True)
    other = Factors(grams_per_each=other_weight, grams_per_ml=0.5)
    for row, need in ((serving, other), (other, serving), (serving, serving)):
        for amount, unit, to in ((2, "each", "g"), (600, "g", "each")):
            assert quantity_module.shared_amount(amount, unit, to, row, need) is None
        assert quantity_module.shared_amount(2, "each", "ml", row, need) is None
        # A volume and a weight still meet by the row's own density.
        assert quantity_module.shared_amount(100, "ml", "g", row, need) == 100 * cast(
            float, row.grams_per_ml
        )


def test_two_ordinary_foods_meet_by_the_row_s_weight_then_the_needed_one_s() -> None:
    row, need = Factors(grams_per_each=50), Factors(grams_per_each=120)
    assert quantity_module.shared_amount(2, "each", "g", row, need) == 100
    assert quantity_module.shared_amount(2, "each", "g", Factors(), need) == 240
    assert quantity_module.shared_amount(2, "each", "g", None, need) == 240
    assert quantity_module.shared_amount(240, "g", "each", row, need) == 2
    # Into the needed food's pieces only by the needed food's own weight.
    assert quantity_module.shared_amount(240, "g", "each", row, Factors()) is None
    assert quantity_module.shared_amount(2, "each", "g", row, None) == 100
