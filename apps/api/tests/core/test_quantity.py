"""quantity.py against the TypeScript original in Bun, over a generated corpus:
``to_grams``, ``from_grams`` and ``convert_quantity``. A difference is a port bug."""

import random
from typing import Any

from foodable_api.core.quantity import (
    _TO_CANONICAL,  # pyright: ignore[reportPrivateUsage]
    Factors,
    convert_quantity,
    dimension_of,
    from_grams,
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
