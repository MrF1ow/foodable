"""product_score.py against the TypeScript originals in Bun, over a generated corpus:
the score, its breakdown as shown and the nutrient info rows. A difference is a port
bug."""

import json
import random
from pathlib import Path
from typing import Any, cast

from foodable_api.core import food_source
from foodable_api.core import product_score as ps
from foodable_api.domains.foods import service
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


# ---- a stored score choice and the weights it resolves to (d3bb0311
#      product-score.test.ts "parseScoreChoice", "resolveWeights" and "every
#      built-in preset is a valid choice")

_CUSTOM = {"nutrition": 10, "processing": 10, "additives": 10, "environment": 70}
_PLANET = ps.ScoreChoice("planet", None)


def test_a_stored_preset_and_a_custom_choice_read_back_as_stored() -> None:
    assert ps.parse_score_choice({"preset": "planet", "weights": None}) == _PLANET
    weights = {"nutrition": 1, "processing": 2, "additives": 3, "environment": 4}
    custom = ps.parse_score_choice({"preset": "custom", "weights": weights})
    assert custom is not None
    assert custom.preset == "custom"
    assert dict(custom.weights or {}) == weights


def test_a_preset_row_with_bad_weights_is_the_preset_and_bad_custom_has_none() -> None:
    for weights in ({"nutrition": "x"}, 7):
        assert ps.parse_score_choice({"preset": "planet", "weights": weights}) == (
            _PLANET
        )
    assert ps.parse_score_choice(
        {"preset": "custom", "weights": {"nutrition": -1}}
    ) == ps.ScoreChoice("custom", None)


def test_an_unknown_preset_or_a_non_object_is_no_choice() -> None:
    raws: list[object] = [{"preset": "keto", "weights": None}, "planet", None, []]
    for raw in raws:
        assert ps.parse_score_choice(raw) is None


def test_every_built_in_preset_reads_back_as_itself() -> None:
    for preset in ps.SCORE_PRESETS:
        choice = ps.parse_score_choice({"preset": preset, "weights": None})
        assert choice is not None
        assert choice.preset == preset


def test_the_member_s_choice_wins_then_the_household_s_then_balanced() -> None:
    health = ps.ScoreChoice("health_first", None)
    assert ps.resolve_weights(health, _PLANET) == dict(ps.SCORE_PRESETS["health_first"])
    own = ps.resolve_weights(ps.ScoreChoice("custom", _CUSTOM), _PLANET)
    assert own == _CUSTOM
    quality = ps.ScoreQuality(
        nutriscore_grade="a", nova_group=4, ecoscore_grade="e", additives=[]
    )
    theirs = ps.resolve_weights(None, _PLANET)
    assert (
        ps.score_product(quality, own).score != ps.score_product(quality, theirs).score
    )
    assert theirs == dict(ps.SCORE_PRESETS["planet"])
    assert ps.resolve_weights(None, ps.ScoreChoice("custom", _CUSTOM)) == _CUSTOM
    assert ps.resolve_weights(None, None) == dict(ps.SCORE_PRESETS["balanced"])


def test_unusable_custom_weights_fall_through_and_a_preset_ignores_weights() -> None:
    empty = ps.ScoreChoice("custom", None)
    assert ps.resolve_weights(empty, _PLANET) == dict(ps.SCORE_PRESETS["planet"])
    assert ps.resolve_weights(empty, None) == dict(ps.SCORE_PRESETS["balanced"])
    assert ps.resolve_weights(ps.ScoreChoice("planet", _CUSTOM), None) == dict(
        ps.SCORE_PRESETS["planet"]
    )


# ---- Open Food Facts products scored with the Balanced preset (d3bb0311
#      product-score.test.ts "OFF fixture scores (balanced preset)"; its fixtures
#      are copied to tests/fixtures/off/scores, its snapshot written out here)

_SCORE_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "off" / "scores"


def _fixture_score(name: str) -> ps.ProductScore:
    product = json.loads((_SCORE_FIXTURES / f"{name}.json").read_text())["product"]
    hit = {"quality": food_source.quality_from_off(product, "2026-11-09T12:00:00.000Z")}
    quality = service.score_quality_of(service.food_quality_from_hit(hit))
    assert quality is not None
    return ps.score_product(quality, ps.SCORE_PRESETS["balanced"])


def test_each_off_fixture_scores_as_typescript_scored_it() -> None:
    names = [
        "cola", "yoghurt", "crisps", "cereal", "bread", "chocolate-spread", "beans",
        "ready-meal",
    ]  # fmt: skip
    rows: list[str] = []
    for name in names:
        s = _fixture_score(name)
        score = "null" if s.score is None else s.score
        rows.append(
            f"{name}: score={score} label={s.label} parts={s.parts_used}/{s.parts_total}"
        )
    assert rows == [
        "cola: score=9 label=poor parts=3/4",
        "yoghurt: score=86 label=good parts=4/4",
        "crisps: score=34 label=poor parts=3/4",
        "cereal: score=98 label=good parts=4/4",
        "bread: score=59 label=middling parts=4/4",
        "chocolate-spread: score=28 label=poor parts=4/4",
        "beans: score=72 label=good parts=4/4",
        "ready-meal: score=79 label=good parts=4/4",
    ]
    assert ps.DEFAULT_SCORE_PRESET == "balanced"


def test_a_settings_row_reads_back_and_a_bad_one_falls_back_to_its_preset() -> None:
    """d3bb0311 score-settings.test.ts: the row mapper."""
    weights = {"nutrition": 1, "processing": 2, "additives": 3, "environment": 4}
    row = {
        "preset": "custom",
        "weights": weights,
        "warn_traces": False,
        "compare_goals": True,
    }
    read = ps.member_score_settings_from_row(row)
    assert (
        read.preset,
        dict(read.weights or {}),
        read.warn_traces,
        read.compare_goals,
    ) == (
        "custom",
        weights,
        False,
        True,
    )
    broken = ps.member_score_settings_from_row(
        {**row, "preset": "planet", "weights": {"nutrition": "lots"}}
    )
    assert (broken.preset, broken.weights) == ("planet", None)
    # An unknown preset is no own choice: the household default applies.
    unknown = ps.member_score_settings_from_row(
        {**row, "preset": "keto", "weights": None}
    )
    assert (unknown.preset, unknown.weights) == ("household", None)
