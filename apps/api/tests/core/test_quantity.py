"""quantity.py against the TypeScript original in Bun, over a generated corpus:
``to_grams``, ``from_grams`` and ``convert_quantity``. A difference is a port bug."""

import random
from typing import Any

from foodable_api.core.quantity import (
    _TO_CANONICAL,  # pyright: ignore[reportPrivateUsage]
    ConversionRow,
    Converted,
    Factors,
    Refused,
    ResolvedFactors,
    convert_amount,
    convert_quantity,
    dimension_of,
    from_grams,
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
