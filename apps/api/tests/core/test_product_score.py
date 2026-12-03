"""product_score.py against the TypeScript originals in Bun, over a generated corpus:
the score, its breakdown as shown and the nutrient info rows. A difference is a port
bug."""

import random
from typing import Any, cast

from foodable_api.core import product_score as ps
from tests.support.bun_eval import bun_eval

SEED = 20261204


def _quality(rng: random.Random) -> dict[str, Any]:
    def maybe(values: list[Any]) -> Any:
        return None if rng.random() < 0.3 else rng.choice(values)

    additives = None
    if rng.random() < 0.7:
        additives = [
            {"tag": f"en:e{rng.randint(100, 999)}", "risk": rng.choice(["high", "moderate", "none", None])}
            for _ in range(rng.randint(0, 5))
        ]  # fmt: skip
    return {
        "nutriscoreGrade": maybe(["a", "b", "c", "d", "e"]),
        "novaGroup": maybe([1, 2, 3, 4]),
        "ecoscoreGrade": maybe(["a-plus", "a", "b", "c", "d", "e", "f"]),
        "additives": additives,
    }


def _weights(rng: random.Random) -> dict[str, float]:
    if rng.random() < 0.6:
        return dict(rng.choice(list(ps.SCORE_PRESETS.values())))
    return {p: rng.choice([0, 1, 5, 33, 50, 100, -10]) for p in ps.SCORE_PARTS}


_TS_SCORE = """
const src = server + "/src";
const s = await import(src + "/domain/product-score.ts");
const d = await import(src + "/domain/product-score-display.ts");
return input.map((c) => {
    const scored = s.scoreProduct(c.quality, c.weights);
    return {
        score: scored.score, label: scored.label, used: scored.partsUsed,
        missing: scored.missing,
        breakdown: scored.breakdown.map((b) => [b.part, b.value, b.weight, b.source,
            d.breakdownValue(b.part, c.quality, scored)]),
        info: s.productInfoRows({ sugarG: c.sugar, saturatedFatG: c.sat,
            offNutrientLevels: c.levels }).map((r) => [r.kind, r.level]),
    };
});
"""


def _ts_scores(cases: list[dict[str, Any]]) -> Any:
    return bun_eval(_TS_SCORE, cases)


def _our_scores(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ours: list[dict[str, Any]] = []
    for c in cases:
        q = cast("dict[str, Any]", c["quality"])
        additives = cast("list[dict[str, Any]] | None", q["additives"])
        quality = ps.ScoreQuality(
            nutriscore_grade=q["nutriscoreGrade"],
            nova_group=q["novaGroup"],
            ecoscore_grade=q["ecoscoreGrade"],
            additives=None
            if additives is None
            else [ps.ScoreAdditive(a["tag"], a["risk"]) for a in additives],
        )
        scored = ps.score_product(quality, c["weights"])
        breakdown: list[list[Any]] = []
        for b in scored.breakdown:
            shown = ps.breakdown_value(b.part, quality, scored)
            breakdown.append(
                [
                    b.part,
                    b.value,
                    b.weight,
                    b.source,
                    None
                    if shown is None
                    else {
                        "label": ps.SCORE_PART_LABELS[b.part],
                        "value": shown[0],
                        "status": shown[1],
                    },
                ]
            )
        ours.append(
            {
                "score": scored.score,
                "label": scored.label,
                "used": scored.parts_used,
                "missing": list(scored.missing),
                "breakdown": breakdown,
                "info": [
                    [kind, level]
                    for kind, _, level in ps.product_info_rows(
                        c["sugar"], c["sat"], c["levels"]
                    )
                ],
            }
        )
    return ours


def test_the_product_score_matches_typescript() -> None:
    rng = random.Random(SEED)  # noqa: S311 - a repeatable corpus
    cases: list[dict[str, Any]] = [
        {
            "quality": _quality(rng),
            "weights": _weights(rng),
            "sugar": rng.choice([None, 0, 5, 5.1, 22.5, 30]),
            "sat": rng.choice([None, 0, 1.5, 3, 5, 5.5]),
            "levels": rng.choice(
                [None, {"sugars": "high"}, {"saturated-fat": " LOW "}]
            ),
        }
        for _ in range(500)
    ]
    assert _our_scores(cases) == _ts_scores(cases)


def test_float_weights_score_as_typescripts_left_fold() -> None:
    """``scoreProduct`` totals its weights with ``reduce``, a plain left fold;
    Python's ``sum`` is compensated and differs in the last digit, which shows in
    each part's weight and can flip a score past not_enough_data."""
    rng = random.Random(SEED + 1)  # noqa: S311 - a repeatable corpus
    cases: list[dict[str, Any]] = [
        {
            "quality": _quality(rng),
            "weights": {p: rng.choice([0.0, rng.uniform(0, 1), rng.uniform(0, 100)])
                        for p in ps.SCORE_PARTS},
            "sugar": None,
            "sat": None,
            "levels": None,
        }
        for _ in range(20_000)
    ]  # fmt: skip
    assert _our_scores(cases) == _ts_scores(cases)
