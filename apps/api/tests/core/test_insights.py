"""``core/insights`` answers as ``domain/insights.ts`` does, text byte for byte, over
generated months of meals, water and goals: sums of awkward floats, unknown
nutrients, alcohol on and off, goal overrides, DST and day boundaries, and the
rounding of every average and percentage."""

import random
from typing import Any

import pytest

from foodable_api.core import insights
from tests.support.bun_eval import bun_eval

_TS = """
const src = server + "/src";
const ins = await import(src + "/domain/insights.ts");
return input.cases.map((c) => {
    const buckets = ins.gateAlcohol(
        ins.buildDailyBuckets(c.meals, c.water, c.start, c.end, c.tz), c.alcohol);
    const goals = ins.goalsResolver(c.goals, c.overrides);
    return {
        trends: ins.computeTrends(buckets, goals),
        patterns: ins.computeMealPatterns(buckets, c.tz),
        buckets: buckets.map((b) => [b.date, b.calories, b.protein_g, b.carbs_g,
            b.fat_g, b.fiber_g, b.sugar_g, b.alcohol_g, b.caffeine_mg, b.waterMl,
            b.meals.length]),
    };
});
"""

FLOATS = [0.1, 0.2, 0.3, 1 / 3, 2.675, 12.5, 0.05, 99.95, 7, 0]
TYPES = ["breakfast", "lunch", "dinner", "snack", None]


def _maybe(rng: random.Random, value: float, unknown: float) -> float | None:
    return None if rng.random() < unknown else value


def _case(seed: int, tz: str, alcohol: str | None) -> dict[str, Any]:
    rng = random.Random(seed)  # noqa: S311 - a reproducible corpus, not a secret
    start, days = "2026-10-10", 40  # spans the late-October DST change
    meals: list[dict[str, Any]] = []
    for d in range(days):
        if rng.random() < 0.2:
            continue  # an unlogged day
        for _ in range(rng.randint(1, 5)):
            hour, minute = rng.randint(0, 23), rng.choice([0, 1, 30, 59])
            day = insights.add_days(start, d)
            meals.append({
                "logged_at": f"{day}T{hour:02d}:{minute:02d}:00.000Z",
                "meal_type": rng.choice(TYPES),
                "description": "x",
                "calories": _maybe(rng, rng.choice([120, 333, 451, 800]), 0.05),
                "protein_g": _maybe(rng, rng.choice(FLOATS), 0.05),
                "carbs_g": _maybe(rng, rng.choice(FLOATS) * 10, 0.05),
                "fat_g": _maybe(rng, rng.choice(FLOATS) * 3, 0.05),
                "fiber_g": _maybe(rng, rng.choice(FLOATS), 0.4),
                "sugar_g": _maybe(rng, rng.choice(FLOATS) * 2, 0.4),
                "alcohol_g": _maybe(rng, rng.choice([0, 14, 9.6]), 0.7),
                "caffeine_mg": _maybe(rng, rng.choice([0, 95, 63.5]), 0.6),
            })  # fmt: skip
    water = [
        {"logged_at": f"{insights.add_days(start, d)}T10:00:00.000Z",
         "amount_ml": rng.choice([250, 333, 500])}
        for d in range(days) if rng.random() < 0.5
    ]  # fmt: skip
    goals = {
        "user_id": "u",
        "daily_calories": rng.choice([None, 2000, 2300]),
        "daily_protein_g": rng.choice([None, 120.5, 160]),
        "daily_carbs_g": rng.choice([None, 250]),
        "daily_fat_g": rng.choice([None, 70]),
        "daily_fiber_g": rng.choice([None, 30]),
        "daily_sugar_g": rng.choice([None, 0, 50]),
        "daily_alcohol_g": rng.choice([None, 0, 28]),
        "daily_caffeine_mg": rng.choice([None, 400]),
        "daily_water_ml": rng.choice([None, 2500]),
    }
    overrides = [
        {"user_id": "u", "date": insights.add_days(start, d),
         "updated_at": "2026-10-01T00:00:00.000Z",
         **{f: rng.choice([None, 1800, 0]) for f in insights.GOAL_DAY_FIELDS}}
        for d in rng.sample(range(days), 4)
    ]  # fmt: skip
    return {
        "meals": meals,
        "water": water,
        "start": start,
        "end": insights.add_days(start, days - 1),
        "tz": tz,
        "alcohol": alcohol,
        "goals": goals if rng.random() < 0.8 else None,
        "overrides": overrides,
    }


CASES = [
    _case(seed, tz, alcohol)
    for seed, (tz, alcohol) in enumerate(
        [
            ("UTC", None),
            ("Europe/Kyiv", "us"),
            ("America/New_York", None),
            ("Asia/Kathmandu", "uk"),
            ("Pacific/Kiritimati", "us"),
            ("America/St_Johns", None),
        ]
        * 3
    )
]


@pytest.fixture(scope="module")
def typescript() -> list[dict[str, Any]]:
    return bun_eval(_TS, {"cases": CASES})


def _api(case: dict[str, Any]) -> dict[str, Any]:
    buckets = insights.gate_alcohol(
        insights.build_daily_buckets(
            case["meals"], case["water"], case["start"], case["end"], case["tz"]
        ),
        case["alcohol"],
    )
    goals = insights.goals_resolver(case["goals"], case["overrides"])
    return {
        "trends": insights.compute_trends(buckets, goals),
        "patterns": insights.compute_meal_patterns(buckets, case["tz"]),
        "buckets": [
            [b.date, b.calories, b.protein_g, b.carbs_g, b.fat_g, b.fiber_g,
             b.sugar_g, b.alcohol_g, b.caffeine_mg, b.water_ml, len(b.meals)]
            for b in buckets
        ],
    }  # fmt: skip


@pytest.mark.parametrize("index", range(len(CASES)))
def test_trends_and_patterns_read_as_typescript_writes_them(
    typescript: list[dict[str, Any]], index: int
) -> None:
    got, want = _api(CASES[index]), typescript[index]
    assert got["buckets"] == want["buckets"]
    assert got["trends"] == want["trends"]
    assert got["patterns"] == want["patterns"]


@pytest.mark.parametrize(
    "value", [0.05, 0.15, 0.25, 1.005, 2.675, -0.5, -1.5, 1e21, 123456.789, 0.45]
)
def test_rounding_to_one_place_is_javascript_s(value: float) -> None:
    want = bun_eval("return Math.round(input * 10) / 10;", value)
    assert insights.js_round(value) == want
