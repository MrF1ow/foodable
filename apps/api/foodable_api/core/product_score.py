"""The product score and the per-member product checks, pure.

Ports ``domain/product-score.ts``, ``domain/product-score-display.ts``,
``domain/score-settings.ts`` (the choice rules), ``domain/product-checks.ts``,
``domain/product-screen.ts`` (the verdict), ``copy/product-member-reason.ts`` and
the product sentences of ``copy/notices.ts``. Shared by the foods domain's
``rate_product`` and the later Product screen.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol, cast

from foodable_api.core.js_number import (
    js_sum,
    math_round,
    number_to_string,
    string_to_number,
    to_fixed,
)
from foodable_api.core.js_text import JS_SPACE_RUN, js_trim

type ScorePart = Literal["nutrition", "processing", "additives", "environment"]
type ScoreWeights = dict[str, float]
type PartStatus = Literal["good", "warn", "over"]

SCORE_PARTS: tuple[ScorePart, ...] = (
    "nutrition",
    "processing",
    "additives",
    "environment",
)

_ADDITIVE_PENALTY = {"high": 15, "moderate": 6, "none": 0, "unknown": 2}
_ADDITIVE_HIGH_RISK_CAP = 40
_MIN_KNOWN_WEIGHT_SHARE = 0.5

SCORE_PRESETS: Mapping[str, Mapping[str, int]] = {
    "balanced": {"nutrition": 40, "processing": 25, "additives": 20, "environment": 15},
    "health_first": {
        "nutrition": 60,
        "processing": 15,
        "additives": 20,
        "environment": 5,
    },
    "less_processed": {
        "nutrition": 20,
        "processing": 50,
        "additives": 25,
        "environment": 5,
    },
    "planet": {"nutrition": 25, "processing": 15, "additives": 10, "environment": 50},
}
DEFAULT_SCORE_PRESET = "balanced"
SCORE_PRESET_LABELS = {
    "balanced": "Balanced",
    "health_first": "Health first",
    "less_processed": "Less processed",
    "planet": "Planet",
    "custom": "Custom",
}
_CHOICE_PRESETS = frozenset(SCORE_PRESET_LABELS)

# ---------------------------------------------------------------------------
# Choices and weights


@dataclass(frozen=True, slots=True)
class ScoreChoice:
    preset: str
    weights: Mapping[str, float] | None


def _weight(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    if value != int(value) or not 0 <= value <= 100:
        return None
    return int(value)


def _usable_custom_weights(raw: object) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    record = cast("Mapping[str, object]", raw)
    out: dict[str, float] = {}
    for part in SCORE_PARTS:
        weight = _weight(record.get(part))
        if weight is None:
            return None
        out[part] = weight
    return out if js_sum(out.values()) > 0 else None


def parse_score_choice(raw: object) -> ScoreChoice | None:
    """``parseScoreChoice``: a stored ``{preset, weights}``, else ``None``."""
    if not isinstance(raw, dict):
        return None
    record = cast("Mapping[str, object]", raw)
    preset = record.get("preset")
    if not isinstance(preset, str) or preset not in _CHOICE_PRESETS:
        return None
    if preset != "custom":
        return ScoreChoice(preset, None)
    return ScoreChoice("custom", _usable_custom_weights(record.get("weights")))


def _weights_of_choice(choice: ScoreChoice | None) -> dict[str, float] | None:
    if choice is None:
        return None
    if choice.preset == "custom":
        return _usable_custom_weights(
            dict(choice.weights) if choice.weights is not None else None
        )
    return dict(SCORE_PRESETS[choice.preset])


def resolve_weights(
    member: ScoreChoice | None, household_default: ScoreChoice | None
) -> dict[str, float]:
    return (
        _weights_of_choice(member)
        or _weights_of_choice(household_default)
        or dict(SCORE_PRESETS[DEFAULT_SCORE_PRESET])
    )


def is_usable_choice(choice: ScoreChoice | None) -> bool:
    return choice is not None and (
        choice.preset != "custom" or choice.weights is not None
    )


@dataclass(frozen=True, slots=True)
class MemberScoreSettings:
    """A ``member_score_settings`` row as ``memberScoreSettingsFromRow`` reads it."""

    preset: str
    weights: Mapping[str, float] | None
    warn_traces: bool
    compare_goals: bool


def member_score_settings_from_row(row: Mapping[str, Any]) -> MemberScoreSettings:
    choice = parse_score_choice(
        {"preset": row.get("preset"), "weights": row.get("weights")}
    )
    return MemberScoreSettings(
        preset=choice.preset if choice else "household",
        weights=choice.weights if choice else None,
        warn_traces=row.get("warn_traces") is not False,
        compare_goals=row.get("compare_goals") is not False,
    )


@dataclass(frozen=True, slots=True)
class ViewerScoreSettings:
    weights: dict[str, float]
    preset: str
    warn_traces: bool
    compare_goals: bool


def viewer_score_settings(
    row: MemberScoreSettings | None, household_default: ScoreChoice | None
) -> ViewerScoreSettings:
    """``viewerSettingsFrom``: the member's choice, else the household's, else Balanced."""
    member = (
        None
        if row is None or row.preset == "household"
        else ScoreChoice(row.preset, row.weights)
    )
    if is_usable_choice(member):
        preset = member.preset  # pyright: ignore[reportOptionalMemberAccess]
    elif is_usable_choice(household_default):
        preset = household_default.preset  # pyright: ignore[reportOptionalMemberAccess]
    else:
        preset = DEFAULT_SCORE_PRESET
    return ViewerScoreSettings(
        weights=resolve_weights(member, household_default),
        preset=preset,
        warn_traces=row.warn_traces if row else True,
        compare_goals=row.compare_goals if row else True,
    )


# ---------------------------------------------------------------------------
# The score


@dataclass(frozen=True, slots=True)
class ScoreAdditive:
    tag: str
    risk: str | None


@dataclass(frozen=True, slots=True)
class ScoreQuality:
    nutriscore_grade: str | None = None
    nova_group: int | None = None
    ecoscore_grade: str | None = None
    additives: Sequence[ScoreAdditive] | None = None


@dataclass(slots=True)
class BreakdownEntry:
    part: ScorePart
    value: float | None
    weight: float
    known: bool
    source: str | None


@dataclass(frozen=True, slots=True)
class ProductScore:
    score: int | None
    label: str
    breakdown: list[BreakdownEntry]
    parts_used: int
    parts_total: int
    missing: list[ScorePart]


_NUTRISCORE_POINTS = {"a": 100, "b": 75, "c": 50, "d": 25, "e": 0}
_NOVA_POINTS = {1: 100, 2: 67, 3: 33, 4: 0}
_ECOSCORE_POINTS = {"a-plus": 100, "a": 85, "b": 70, "c": 50, "d": 30, "e": 15, "f": 0}


def _additives_part(quality: ScoreQuality) -> tuple[float | None, str | None]:
    items = quality.additives
    if items is None:
        return None, None
    if len(items) == 0:
        return 100, "no additives listed"
    score = 100
    high = 0
    for item in items:
        tier = item.risk if item.risk in ("high", "moderate", "none") else "unknown"
        score -= _ADDITIVE_PENALTY[tier]
        if item.risk == "high":
            high += 1
    if high:
        score = min(score, _ADDITIVE_HIGH_RISK_CAP)
    score = max(0, min(100, score))
    source = (
        f"{len(items)} additive(s), {high} high risk"
        if high
        else f"{len(items)} additive(s)"
    )
    return score, source


def _part_result(
    part: ScorePart, quality: ScoreQuality
) -> tuple[float | None, str | None]:
    if part == "nutrition":
        g = quality.nutriscore_grade
        return (None, None) if g is None else (_NUTRISCORE_POINTS[g], f"nutriscore {g}")
    if part == "processing":
        nova = quality.nova_group
        return (None, None) if nova is None else (_NOVA_POINTS[nova], f"nova {nova}")
    if part == "additives":
        return _additives_part(quality)
    g = quality.ecoscore_grade
    return (None, None) if g is None else (_ECOSCORE_POINTS[g], f"ecoscore {g}")


def _score_label(score: float) -> str:
    if score >= 70:
        return "good"
    if score >= 40:
        return "middling"
    return "poor"


def _configured(weights: Mapping[str, float], part: str) -> float:
    w = weights.get(part)
    if w is None or w != w or w in (float("inf"), float("-inf")):
        return 0
    return w if w > 0 else 0


NOT_ENOUGH_DATA: Final = "not_enough_data"


def score_product(quality: ScoreQuality, weights: Mapping[str, float]) -> ProductScore:
    """``scoreProduct``: the weighted 0-100 score, or not_enough_data when under
    half the configured weight has data."""
    total_configured = js_sum(_configured(weights, p) for p in SCORE_PARTS)
    breakdown: list[BreakdownEntry] = []
    missing: list[ScorePart] = []
    usable: list[tuple[ScorePart, float, float]] = []
    for part in SCORE_PARTS:
        value, source = _part_result(part, quality)
        configured = _configured(weights, part)
        known = value is not None
        if not known:
            missing.append(part)
        if value is not None and configured > 0:
            usable.append((part, value, configured))
        breakdown.append(BreakdownEntry(part, value, 0, known, source))
    parts_used = len(SCORE_PARTS) - len(missing)
    known_configured = js_sum(c for _, _, c in usable)
    if (
        known_configured <= 0
        or known_configured / total_configured < _MIN_KNOWN_WEIGHT_SHARE
    ):
        return ProductScore(
            None, NOT_ENOUGH_DATA, breakdown, parts_used, len(SCORE_PARTS), missing
        )
    weighted = 0.0
    for part, value, configured in usable:
        effective = configured / known_configured
        weighted += value * effective
        for entry in breakdown:
            if entry.part == part:
                entry.weight = effective
                break
    score = int(math_round(max(0, min(100, weighted))))
    return ProductScore(
        score, _score_label(score), breakdown, parts_used, len(SCORE_PARTS), missing
    )


class AdditiveRead(Protocol):
    """An additive as a food keeps it: its tag and the risk tier it was filed under."""

    @property
    def tag(self) -> str: ...
    @property
    def risk(self) -> str | None: ...


class QualityRead(Protocol):
    """The Open Food Facts quality a score reads, as a food row, a stored food or an
    Open Food Facts hit keeps it."""

    @property
    def nutriscore_grade(self) -> str | None: ...
    @property
    def nova_group(self) -> int | None: ...
    @property
    def ecoscore_grade(self) -> str | None: ...
    @property
    def additives(self) -> Sequence[AdditiveRead] | None: ...


def score_quality_from(quality: QualityRead | None) -> ScoreQuality | None:
    """What ``score_product`` reads of a food's quality; ``None`` for no quality."""
    if quality is None:
        return None
    return ScoreQuality(
        nutriscore_grade=quality.nutriscore_grade,
        nova_group=quality.nova_group,
        ecoscore_grade=quality.ecoscore_grade,
        additives=None
        if quality.additives is None
        else [ScoreAdditive(a.tag, a.risk) for a in quality.additives],
    )


def badge_of(
    quality: ScoreQuality | None, weights: Mapping[str, float]
) -> tuple[int | None, str]:
    """The two fields a badge is drawn from, ``(score, label)``: the score 0 to 100
    and ``good``, ``middling`` or ``poor`` by it, or ``(None, "not_enough_data")``
    for a product with no quality data or too little of it."""
    if quality is None:
        return None, NOT_ENOUGH_DATA
    scored = score_product(quality, weights)
    return scored.score, scored.label


# ---------------------------------------------------------------------------
# Display


SCORE_PART_LABELS = {
    "nutrition": "Nutri-Score",
    "processing": "Processing",
    "additives": "Additives",
    "environment": "Green-Score",
}
_NOVA_LABEL = {
    1: "NOVA 1 · unprocessed",
    2: "NOVA 2 · processed culinary",
    3: "NOVA 3 · processed",
    4: "NOVA 4 · ultra-processed",
}


def level_status(level: str | None) -> PartStatus:
    if level == "low":
        return "good"
    if level == "high":
        return "over"
    return "warn"


def part_value_status(value: float) -> PartStatus:
    if value >= 70:
        return "good"
    if value >= 40:
        return "warn"
    return "over"


def _nutriscore_status(grade: str) -> PartStatus:
    if grade in ("a", "b"):
        return "good"
    return "warn" if grade == "c" else "over"


def _additives_label(quality: ScoreQuality) -> str:
    items = quality.additives
    if items is None:
        return "\N{EN DASH}"
    if len(items) == 0:
        return "None"
    high = sum(1 for item in items if item.risk == "high")
    return (
        f"{len(items)} additive(s), {high} high risk"
        if high
        else f"{len(items)} additive(s)"
    )


def breakdown_value(
    part: ScorePart, quality: ScoreQuality, scored: ProductScore
) -> tuple[str, PartStatus] | None:
    """``breakdownValue``: the part's value as the app words it, and its status."""
    entry = next((row for row in scored.breakdown if row.part == part), None)
    value = entry.value if entry is not None else None
    if part == "nutrition" and quality.nutriscore_grade is not None:
        g = quality.nutriscore_grade
        return g.upper(), _nutriscore_status(g)
    if part == "processing" and quality.nova_group is not None:
        status = part_value_status(value if value is not None else 50)
        return _NOVA_LABEL[quality.nova_group], status
    if part == "additives" and quality.additives is not None:
        status = part_value_status(value) if value is not None else "good"
        return _additives_label(quality), status
    if part == "environment" and quality.ecoscore_grade is not None:
        status = part_value_status(value if value is not None else 50)
        g = quality.ecoscore_grade
        return ("A+" if g == "a-plus" else g.upper()), status
    return None


def nutrient_level(
    kind: str, per_100g: float | None, off_levels: Mapping[str, str] | None
) -> str | None:
    """UK FSA / OFF solid-food thresholds per 100 g; OFF's own level wins."""
    raw = off_levels.get(kind) if off_levels else None
    if raw is not None:
        level = js_trim(raw).lower()
        if level in ("low", "moderate", "high"):
            return level
    if per_100g is None:
        return None
    if kind == "sugars":
        if per_100g <= 5:
            return "low"
        return "high" if per_100g > 22.5 else "moderate"
    if per_100g <= 1.5:
        return "low"
    return "high" if per_100g > 5 else "moderate"


def product_info_rows(
    sugar_g: float | None,
    saturated_fat_g: float | None,
    off_levels: Mapping[str, str] | None,
) -> list[tuple[str, float | None, str | None]]:
    return [
        ("sugars", sugar_g, nutrient_level("sugars", sugar_g, off_levels)),
        (
            "saturated-fat",
            saturated_fat_g,
            nutrient_level("saturated-fat", saturated_fat_g, off_levels),
        ),
    ]


# ---------------------------------------------------------------------------
# Product checks


OFF_ALLERGEN_TAG_TO_CODE = {
    "en:peanuts": "peanut",
    "en:nuts": "tree_nut",
    "en:milk": "milk",
    "en:eggs": "egg",
    "en:soybeans": "soy",
    "en:fish": "fish",
    "en:crustaceans": "shellfish",
    "en:molluscs": "shellfish",
    "en:sesame-seeds": "sesame",
    "en:wheat": "wheat",
}
OFF_TAG_FOR_NAMED: Mapping[str, str] = {}
for _tag, _code in OFF_ALLERGEN_TAG_TO_CODE.items():
    OFF_TAG_FOR_NAMED.setdefault(_code, _tag)  # pyright: ignore[reportAttributeAccessIssue]

_ALLERGEN_LABELS = {
    "peanut": "Peanut",
    "tree_nut": "Tree nut",
    "milk": "Milk",
    "egg": "Egg",
    "wheat": "Wheat",
    "soy": "Soy",
    "fish": "Fish",
    "shellfish": "Shellfish",
    "sesame": "Sesame",
    "other": "Other",
}

SERVING_NUTRIENTS = (
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
)
_NUTRIENT_WORD = {
    "calories": "calories",
    "protein_g": "protein",
    "carbs_g": "carbs",
    "fat_g": "fat",
    "fiber_g": "fiber",
    "sugar_g": "sugar",
    "alcohol_g": "alcohol",
    "caffeine_mg": "caffeine",
}

type Nutrition = Mapping[str, float | None]


@dataclass(frozen=True, slots=True)
class ProductCheckInput:
    id: str
    name: str
    allergens_tags: Sequence[str] | None
    traces_tags: Sequence[str] | None
    ingredients_text: str | None = None
    serving_nutrition: Nutrition | None = None
    per_100g: Nutrition | None = None
    serving_grams: float | None = None


@dataclass(frozen=True, slots=True)
class ProductCheckMember:
    id: str
    name: str
    allergens: Sequence[str]
    dislikes: Sequence[str]
    warn_traces: bool = True
    compare_goals: bool = True


@dataclass(frozen=True, slots=True)
class ProductNotice:
    code: str
    severity: Literal["block", "warn", "info"]
    subject_id: str
    member_id: str
    member_name: str
    params: dict[str, Any] = field(default_factory=lambda: {})


def _allergen_code_from_off_tag(tag: str) -> str | None:
    raw = js_trim(tag).lower()
    direct = OFF_ALLERGEN_TAG_TO_CODE.get(raw)
    if direct:
        return direct
    slug = re.sub(r"^en:", "", raw).replace("_", "-")
    for key, code in OFF_ALLERGEN_TAG_TO_CODE.items():
        if re.sub(r"^en:", "", key).replace("_", "-") == slug:
            return code
    return None


def _contains_gluten(tags: Sequence[str] | None) -> bool:
    if tags is None:
        return False
    return any(re.sub(r"^en:", "", js_trim(t).lower()) == "gluten" for t in tags)


def _named_in_tags(tags: Sequence[str] | None) -> set[str]:
    out: set[str] = set()
    for tag in tags or ():
        code = _allergen_code_from_off_tag(tag)
        if code:
            out.add(code)
    return out


def _member_named(member: ProductCheckMember) -> list[str]:
    out: list[str] = []
    for code in member.allergens:
        if code != "other" and code not in out:
            out.append(code)
    return out


def _scale(value: float | None, grams: float) -> float | None:
    return None if value is None else (value * grams) / 100


def scaled_serving(per_100g: Nutrition, grams: float) -> dict[str, float | None]:
    return {k: _scale(per_100g.get(k), grams) for k in SERVING_NUTRIENTS}


def serving_nutrition_for(product: ProductCheckInput) -> Nutrition | None:
    if product.serving_nutrition is not None:
        return product.serving_nutrition
    if (
        product.per_100g is not None
        and product.serving_grams is not None
        and product.serving_grams > 0
    ):
        return scaled_serving(product.per_100g, product.serving_grams)
    return None


def format_nutrient_amount(value: float) -> str:
    rounded = math_round(value * 10) / 10
    return number_to_string(rounded) if rounded.is_integer() else to_fixed(rounded, 1)


def _labels(codes: Sequence[str]) -> list[str]:
    return [_ALLERGEN_LABELS[c].lower() for c in codes]


_SEVERITY = {
    "food.product_allergen": "block",
    "food.product_trace": "warn",
    "food.product_gluten": "warn",
    "food.product_goal": "info",
    "food.product_dislike": "info",
}
_SEVERITY_ORDER = {"block": 0, "warn": 1, "info": 2}


def _notice(
    code: str, product: ProductCheckInput, member: ProductCheckMember, **params: Any
) -> ProductNotice:
    return ProductNotice(
        code=code,
        severity=_SEVERITY[code],  # pyright: ignore[reportArgumentType]
        subject_id=product.id,
        member_id=member.id,
        member_name=member.name,
        params={"name": product.name, **params},
    )


_DISLIKE_SPLIT = re.compile(r"[^a-z0-9]+")
_SPACE_RUN = JS_SPACE_RUN
_SIBILANT_ES = re.compile(r"(?:ses|xes|ches|shes)\Z")


def _singularize(token: str) -> str:
    if len(token) > 3 and token.endswith("ies"):
        return f"{token[:-3]}y"
    if len(token) > 3 and token.endswith("oes"):
        return f"{token[:-3]}o"
    if len(token) > 4 and _SIBILANT_ES.search(token):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def dislike_tokens(text: str) -> list[str]:
    """``dislikeTextTokens``: the name key, apostrophes dropped, ``&`` as "and",
    split on anything but a-z0-9, each token singular."""
    prepared = _SPACE_RUN.sub(" ", js_trim(text)).lower()
    prepared = prepared.replace("'", "").replace("&", " and ")
    return [_singularize(t) for t in _DISLIKE_SPLIT.split(prepared) if t]


def product_matches_dislike(product: ProductCheckInput, dislike: str) -> bool:
    trimmed = js_trim(dislike)
    if not trimmed:
        return False
    haystack = dislike_tokens(f"{product.name} {product.ingredients_text or ''}")
    needle = dislike_tokens(trimmed)
    if not needle:
        return False
    if len(needle) == 1:
        return needle[0] in haystack
    width = len(needle)
    return any(
        haystack[i : i + width] == needle for i in range(len(haystack) - width + 1)
    )


def check_product_for_member(
    product: ProductCheckInput,
    member: ProductCheckMember,
    remaining: Mapping[str, float],
) -> list[ProductNotice]:
    """``checkProductForMember``: allergen, gluten, trace, goal and dislike
    notices, block first."""
    notices: list[ProductNotice] = []
    contains = _named_in_tags(product.allergens_tags)
    named = _member_named(member)
    block_hits = [c for c in named if c in contains]
    if block_hits:
        notices.append(
            _notice(
                "food.product_allergen", product, member, allergens=_labels(block_hits)
            )
        )
    if (
        "wheat" in named
        and _contains_gluten(product.allergens_tags)
        and "wheat" not in block_hits
    ):
        notices.append(_notice("food.product_gluten", product, member))
    traces = _named_in_tags(product.traces_tags) if member.warn_traces else set[str]()
    trace_hits = [c for c in named if c in traces]
    if trace_hits:
        notices.append(
            _notice(
                "food.product_trace", product, member, allergens=_labels(trace_hits)
            )
        )
    gluten_warned = any(n.code == "food.product_gluten" for n in notices)
    if (
        member.warn_traces
        and "wheat" in named
        and _contains_gluten(product.traces_tags)
        and "wheat" not in trace_hits
        and not gluten_warned
    ):
        notices.append(_notice("food.product_gluten", product, member))
    serving = serving_nutrition_for(product) if member.compare_goals else None
    if serving is not None:
        for nutrient, left in remaining.items():
            raw = serving.get(nutrient)
            if raw is None or isinstance(raw, bool):
                continue
            unit = (
                "cal"
                if nutrient == "calories"
                else "mg"
                if nutrient == "caffeine_mg"
                else "g"
            )
            notices.append(
                _notice(
                    "food.product_goal",
                    product,
                    member,
                    nutrient=nutrient,
                    servingAmount=format_nutrient_amount(raw),
                    remainingAmount=format_nutrient_amount(left),
                    unit=unit,
                    word=_NUTRIENT_WORD[nutrient],
                )
            )
    for dislike in member.dislikes:
        if product_matches_dislike(product, dislike):
            notices.append(
                _notice(
                    "food.product_dislike", product, member, dislike=js_trim(dislike)
                )
            )
    return sorted(notices, key=lambda n: _SEVERITY_ORDER[n.severity])


def member_product_verdict(notices: Sequence[ProductNotice]) -> str:
    if any(n.severity == "block" for n in notices):
        return "avoid"
    if any(n.severity == "warn" for n in notices):
        return "careful"
    return "good"


# ---------------------------------------------------------------------------
# Words


def _allergen_list(allergens: Sequence[str]) -> str:
    if not allergens:
        return "allergen"
    if len(allergens) == 1:
        return allergens[0]
    return f"{', '.join(allergens[:-1])} and {allergens[-1]}"


def _js_number(text: str) -> float:
    """``Number(text)``."""
    return string_to_number(text)


def notice_sentence(notice: ProductNotice) -> str:
    """The product sentences of ``copy/notices.ts``."""
    p = notice.params
    name = notice.member_name
    if notice.code == "food.product_allergen":
        return f"Contains {_allergen_list(p['allergens'])} — {name}."
    if notice.code == "food.product_trace":
        return f"May contain {_allergen_list(p['allergens'])} — {name}."
    if notice.code == "food.product_gluten":
        return "Possible wheat (contains gluten)"
    if notice.code == "food.product_dislike":
        return f"{name} dislikes {p['dislike']}"
    serving = str(p["servingAmount"])
    remaining = str(p["remainingAmount"])
    left = _js_number(remaining)
    none_left = remaining != "" and left == left and math_round(left * 10) / 10 <= 0
    word = str(p["word"])
    unit = str(p["unit"])
    if unit == "cal":
        tail = "none left today" if none_left else f"{remaining} {word} left today"
        return f"{serving} {word}, {tail}"
    tail = "none left today" if none_left else f"{remaining} {unit} left today"
    return f"{serving} {unit} {word}, {tail}"


_DISMISSIBLE = frozenset({"food.product_goal", "food.product_dislike"})


def notice_wire(notice: ProductNotice) -> dict[str, Any]:
    """``noticeToWire`` of a product check, with ``digestProductCheck``."""
    sentence = notice_sentence(notice)
    name = notice.params.get("name")
    tone = {"block": "over", "warn": "warn"}.get(notice.severity, "dim")
    dismissible = notice.code in _DISMISSIBLE
    return {
        "code": notice.code,
        "severity": notice.severity,
        "subject": {"kind": "food", "id": notice.subject_id, "recipe_id": None},
        "related": [
            {"kind": "member", "id": notice.member_id, "name": notice.member_name}
        ],
        "message": sentence,
        "action": None,
        "title": name if isinstance(name, str) and name != "" else sentence,
        "detail": sentence,
        "group_key": "product_checks",
        "group_label": "Product checks",
        "dot_tone": tone,
        "detail_tone": "over" if notice.severity == "block" else None,
        "can_dismiss": dismissible,
        "dismiss_label": "Dismiss",
        "dismiss": {
            "code": notice.code,
            "subject_kind": "food",
            "subject_id": notice.subject_id,
            "related_id": None,
        }
        if dismissible
        else None,
    }


def _capitalize(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def _allergen_phrase(allergens: Sequence[str]) -> str:
    if not allergens:
        return "allergen"
    if len(allergens) == 1:
        return _capitalize(allergens[0])
    head = ", ".join(_capitalize(a) for a in allergens[:-1])
    return f"{head} and {_capitalize(allergens[-1])}"


def _goal_line(params: Mapping[str, Any]) -> str:
    serving = _js_number(str(params["servingAmount"]))
    remaining = _js_number(str(params["remainingAmount"]))
    if serving != serving or remaining != remaining:
        return "Fits today"
    word = str(params["word"])
    unit = str(params["unit"])
    serving_text = str(params["servingAmount"])
    if unit == "cal":
        goal = number_to_string(math_round(serving + remaining))
        return f"Fits today · {serving_text} cal toward your {goal} cal"
    total = math_round((serving + remaining) * 10) / 10
    goal = number_to_string(total) if total.is_integer() else to_fixed(total, 1)
    return f"Fits today · {serving_text} {unit} {word} toward your {goal} {unit}"


def member_reason_short(notices: Sequence[ProductNotice]) -> str:
    """``productMemberReasonShort``, as the web's product page words a member's line
    ("Contains milk \u00b7 allergy", "May contain tree nut"); nothing when there is
    nothing to say (the verdict "Good" says it)."""
    if not notices:
        return ""
    notice = notices[0]
    if notice.code == "food.product_allergen":
        return f"Contains {_allergen_phrase(notice.params['allergens']).lower()} \u00b7 allergy"
    if notice.code == "food.product_trace":
        return f"May contain {_allergen_phrase(notice.params['allergens']).lower()}"
    return member_reason_line(notices)


def member_reason_line(notices: Sequence[ProductNotice]) -> str:
    """``productMemberReasonLine``: the one line under a member's verdict."""
    if not notices:
        return "No issues found for this product."
    notice = notices[0]
    p = notice.params
    if notice.code == "food.product_allergen":
        return f"Contains {_allergen_phrase(p['allergens'])} · listed as an allergy"
    if notice.code == "food.product_trace":
        return f"May contain traces of {_allergen_phrase(p['allergens']).lower()}"
    if notice.code == "food.product_gluten":
        return "Possible wheat (contains gluten)"
    if notice.code == "food.product_goal":
        return _goal_line(p)
    return f"Matches dislike · {p['dislike']}"
