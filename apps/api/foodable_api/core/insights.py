"""Daily buckets, trends and meal patterns over a person's meals and water
(``domain/insights.ts``), free of the database like the TS module.

Every figure is the float arithmetic TS does, in the order TS does it, and every
number is printed as JS prints it (``number_to_string``), so the text matches the
TS server's byte for byte. ``get_trends`` and ``get_meal_patterns`` render these;
``get_nutrition_summary`` reuses ``day_carries`` and ``date_diff_days``.
"""

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from foodable_api.core import js_date
from foodable_api.core import tz as tz_names
from foodable_api.core.js_number import math_round, number_to_string

type Row = Mapping[str, Any]
type GoalsByDate = Callable[[str], Row | None]

GOAL_DAY_FIELDS = (
    "daily_calories",
    "daily_protein_g",
    "daily_carbs_g",
    "daily_fat_g",
    "daily_fiber_g",
    "daily_sugar_g",
    "daily_alcohol_g",
    "daily_caffeine_mg",
    "daily_water_ml",
)

PartialNutrient = Literal["fiber_g", "sugar_g", "alcohol_g", "caffeine_mg"]
StatDirection = Literal["floor", "ceiling"]

_DOW = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
_WINDOWS = (7, 14, 30)
_MS_PER_DAY = 86_400_000


def n(value: float) -> str:
    """A number as a JS template literal prints it."""
    return number_to_string(float(value))


def js_round(value: float, places: int = 1) -> float:
    """``round`` in insights.ts: ``Math.round(n * 10 ** places) / 10 ** places``."""
    f = 10.0**places
    return math_round(value * f) / f


def instant_ms(value: object) -> float:
    """A stored instant (``2026-11-30T08:00:00+00:00``) as a JS time value."""
    return js_date.parse(str(value))


def date_in_tz(value: object, tz: str) -> str:
    return tz_names.local_date(instant_ms(value), tz)


def hour_in_tz(value: object, tz: str) -> int:
    return tz_names.wall_fields(instant_ms(value), tz)[3]


def _day_ms(date: str) -> float:
    return js_date.parse(f"{date}T00:00:00Z")


def add_days(date: str, days: int) -> str:
    """``addDays`` / ``shiftLocalDate``: a calendar date moved by whole days."""
    return js_date.iso_string(_day_ms(date) + days * _MS_PER_DAY)[:10]


def date_diff_days(start: str, end: str) -> float:
    """``dateDiffDays``: whole calendar days from ``start`` to ``end``; NaN when
    either is not a ``YYYY-MM-DD`` that ``Date`` reads (``2026-1-5`` is not)."""
    return math_round((_day_ms(end) - _day_ms(start)) / _MS_PER_DAY)


def date_range(start: str, end: str) -> range:
    """The day offsets ``0..dateDiffDays`` of a ``for (i = 0; i <= diff; i++)``
    loop: none for a reversed range, or when the difference is NaN."""
    diff = date_diff_days(start, end)
    return range(0) if math.isnan(diff) else range(int(diff) + 1)


def utc_weekday(date: str) -> int:
    """``new Date(`${date}T00:00:00Z`).getUTCDay()``: 0 is Sunday."""
    return int((_day_ms(date) // _MS_PER_DAY + 4) % 7)


def is_calendar_date(text: str) -> bool:
    """``isCalendarDate``: ``YYYY-MM-DD`` that exists on the Gregorian calendar."""
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        return False
    digits = text[:4] + text[5:7] + text[8:]
    if not all("0" <= c <= "9" for c in digits):
        return False
    y, m, d = int(text[:4]), int(text[5:7]), int(text[8:])
    at = js_date.utc(y, m - 1, d)
    fy, fm, fd, *_ = js_date.fields(at)
    return fy == y and fm == m and fd == d


# ---- goals per day


def goal_num(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, int | float):
        return float(value)
    try:
        out = float(str(value))
    except ValueError:
        return None
    return out if math.isfinite(out) else None


def goal_day_from_row(row: Row) -> dict[str, Any]:
    """``goalDayFromRow``: an override row with its targets as numbers."""
    out: dict[str, Any] = {
        "user_id": str(row["user_id"]),
        "date": str(row["date"])[:10],
        "updated_at": str(row["updated_at"]),
    }
    for f in GOAL_DAY_FIELDS:
        out[f] = goal_num(row.get(f))
    return out


def goals_for_date(
    defaults: Row | None, overrides: Sequence[Row], date: str
) -> dict[str, Any] | None:
    """``goalsForDate``: the standing goals with the day's override laid over them
    field by field; the name, note and set date stay the standing goals'."""
    found = [o for o in overrides if o["date"] == date]
    if not found:
        return dict(defaults) if defaults is not None else None
    override = found[-1]
    resolved: dict[str, Any] = {}
    any_daily = False
    for f in GOAL_DAY_FIELDS:
        v = override.get(f)
        if v is None and defaults is not None:
            v = defaults.get(f)
        resolved[f] = v
        if v is not None:
            any_daily = True
    if defaults is None and not any_daily:
        return None
    d = defaults or {}
    return {
        "user_id": d.get("user_id") or override["user_id"],
        **resolved,
        "target_weight_g": d.get("target_weight_g"),
        "goal_name": d.get("goal_name"),
        "goal_note": d.get("goal_note"),
        "goals_set_on": d.get("goals_set_on"),
        "updated_at": d.get("updated_at") or override["updated_at"],
    }


def goals_resolver(defaults: Row | None, overrides: Iterable[Row]) -> GoalsByDate:
    """``goalsResolver``: the goals of any date, from one read of the range."""
    by_date = {o["date"]: o for o in overrides}

    def on(date: str) -> Row | None:
        o = by_date.get(date)
        if o is None:
            return defaults
        return goals_for_date(defaults, [o], date)

    return on


def active_calorie_goal(goals: Row | None) -> float | None:
    g = goals.get("daily_calories") if goals else None
    if g is None or not math.isfinite(g) or g <= 0:
        return None
    return g


# ---- daily buckets


@dataclass(slots=True)
class DailyBucket:
    date: str
    meals: list[Row] = field(default_factory=list[Row])
    water_ml: float = 0.0
    calories: float = 0.0
    protein_g: float = 0.0
    carbs_g: float = 0.0
    fat_g: float = 0.0
    fiber_g: float = 0.0
    sugar_g: float = 0.0
    alcohol_g: float = 0.0
    caffeine_mg: float = 0.0
    meal_types: set[str] = field(default_factory=set[str])

    def value(self, name: str) -> float:
        return float(getattr(self, name))


_BUCKET_SUMS = (
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
)


def build_daily_buckets(
    meals: Iterable[Row],
    water: Iterable[Row],
    start_date: str,
    end_date: str,
    tz: str = "UTC",
) -> list[DailyBucket]:
    """``buildDailyBuckets``: one bucket per date in ``[start, end]``, empty days
    included, dates read in ``tz``; a null nutrient adds nothing."""
    buckets: dict[str, DailyBucket] = {}
    for i in date_range(start_date, end_date):
        date = add_days(start_date, i)
        buckets[date] = DailyBucket(date=date)
    for m in meals:
        b = buckets.get(date_in_tz(m["logged_at"], tz))
        if b is None:
            continue
        b.meals.append(m)
        for key in _BUCKET_SUMS:
            v = m.get(key)
            setattr(b, key, getattr(b, key) + (float(v) if v is not None else 0.0))
        if m.get("meal_type"):
            b.meal_types.add(str(m["meal_type"]))
    for w in water:
        b = buckets.get(date_in_tz(w["logged_at"], tz))
        if b is None:
            continue
        b.water_ml += float(w["amount_ml"])
    return sorted(buckets.values(), key=lambda b: b.date)


def gate_alcohol(buckets: list[DailyBucket], alcohol: str | None) -> list[DailyBucket]:
    """``gateAlcohol``: alcohol zeroed for a person who tracks none."""
    if alcohol:
        return buckets
    return [replace(b, alcohol_g=0.0) for b in buckets]


def mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    total = 0.0
    for v in values:
        total += v
    return total / len(values)


def std_dev(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    m = mean(values)
    sq = 0.0
    for v in values:
        # A float product overflows to inf, as JS's ``**`` does; Python's ``**`` raises.
        d = v - m
        sq += d * d
    return math.sqrt(sq / (len(values) - 1))


def day_carries(meals: Iterable[Row], nutrient: str) -> bool:
    """THE RULE: a day carries a nutrient when one of its meals has a value."""
    return any(m.get(nutrient) is not None for m in meals)


def covered_daily_average(
    meals_by_day: Iterable[Sequence[Row]], nutrient: str
) -> tuple[float | None, int]:
    """``coveredDailyAverage``: the mean over only the days that carry it."""
    totals: list[float] = []
    for meals in meals_by_day:
        if not day_carries(meals, nutrient):
            continue
        s = 0.0
        for m in meals:
            v = m.get(nutrient)
            s += float(v) if v is not None else 0.0
        totals.append(s)
    return (mean(totals) if totals else None, len(totals))


def non_empty(b: DailyBucket) -> bool:
    return len(b.meals) > 0 or b.water_ml > 0


def longest_streak[T](items: Sequence[T], predicate: Callable[[T], bool]) -> int:
    best = cur = 0
    for b in items:
        if predicate(b):
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return best


def current_streak[T](items: Sequence[T], predicate: Callable[[T], bool]) -> int:
    count = 0
    for b in reversed(items):
        if not predicate(b):
            break
        count += 1
    return count


# ---- trends


@dataclass(frozen=True, slots=True)
class _Trailing:
    n: int
    avg: float | None
    days: int
    window: int
    logged_days: int


@dataclass(frozen=True, slots=True)
class _StatSeries:
    values: list[float]
    targets: list[float | None]
    trailing: list[_Trailing]
    partial: bool


def _full_series(
    buckets: list[DailyBucket], name: str, target_for: Callable[[str], float | None]
) -> _StatSeries:
    trailing: list[_Trailing] = []
    for w in _WINDOWS:
        sl = buckets[-w:]
        values = [b.value(name) for b in sl]
        trailing.append(
            _Trailing(
                n=w,
                avg=mean(values) if values else None,
                days=len(values),
                window=len(sl),
                logged_days=sum(1 for b in sl if non_empty(b)),
            )
        )
    return _StatSeries(
        values=[b.value(name) for b in buckets],
        targets=[target_for(b.date) for b in buckets],
        trailing=trailing,
        partial=False,
    )


def _covered_series(
    buckets: list[DailyBucket],
    nutrient: str,
    target_for: Callable[[str], float | None],
) -> _StatSeries:
    def carrying(bs: list[DailyBucket]) -> list[DailyBucket]:
        return [b for b in bs if day_carries(b.meals, nutrient)]

    trailing: list[_Trailing] = []
    for w in _WINDOWS:
        sl = buckets[-w:]
        values = [b.value(nutrient) for b in carrying(sl)]
        trailing.append(
            _Trailing(
                n=w,
                avg=mean(values) if values else None,
                days=len(values),
                window=len(sl),
                logged_days=sum(1 for b in sl if non_empty(b)),
            )
        )
    kept = carrying(buckets)
    return _StatSeries(
        values=[b.value(nutrient) for b in kept],
        targets=[target_for(b.date) for b in kept],
        trailing=trailing,
        partial=True,
    )


def target_applies(target: float | None, direction: StatDirection) -> bool:
    """A zero limit is real; a zero floor is unset."""
    if target is None:
        return False
    return target >= 0 if direction == "ceiling" else target > 0


def _format_target_band(
    targets: list[float | None], direction: StatDirection, unit: str, decimals: int
) -> str | None:
    applicable = [t for t in targets if t is not None and target_applies(t, direction)]
    if not applicable:
        return None
    kind = "Limit" if direction == "ceiling" else "Target"
    first = applicable[0]
    if all(t == first for t in applicable):
        return f"  {kind}: {n(js_round(first, decimals))}{unit}"
    rounded = [js_round(t, decimals) for t in applicable]
    lo, hi = min(rounded), max(rounded)
    if lo == hi:
        return f"  {kind}: {n(lo)}{unit}"
    return f"  {kind}: {n(lo)}–{n(hi)}{unit} (varies by day)"  # noqa: RUF001


def _format_stat_line(
    label: str,
    unit: str,
    series: _StatSeries,
    direction: StatDirection = "floor",
    decimals: int = 1,
) -> str | None:
    values, targets, partial = series.values, series.targets, series.partial
    if partial and not values:
        return None
    of = f"/{len(values)} days with data" if partial else f"/{len(values)}"
    parts = [f"{label}:"]
    for t in series.trailing:
        if t.avg is None:
            parts.append(f"  {t.n}d avg: no data")
            continue
        if partial:
            note = (
                f" ({t.days} of {t.window} days with data)" if t.days < t.window else ""
            )
        else:
            note = (
                f" (calendar-day average; {t.logged_days} of {t.window} days logged)"
                if t.logged_days < t.window
                else ""
            )
        parts.append(f"  {t.n}d avg: {n(js_round(t.avg, decimals))}{unit}{note}")
    judged = [
        (v, targets[i] if i < len(targets) else None) for i, v in enumerate(values)
    ]
    with_target = [(v, t) for v, t in judged if target_applies(t, direction)]
    band = _format_target_band(targets, direction, unit, decimals)
    if band is not None:
        parts.append(band)
        denom = (
            of
            if len(with_target) == len(values)
            else f"/{len(with_target)} days with a target"
        )
        if direction == "ceiling":
            over = sum(1 for v, t in with_target if t is not None and v > t)
            parts.append(f"  Days over limit: {over}{denom}")
        else:
            on = sum(
                1
                for v, t in with_target
                if t is not None and v >= t * 0.9 and v <= t * 1.1
            )
            parts.append(f"  Days within ±10% of target: {on}{denom}")
    sd = std_dev(values)
    m = mean(values)
    cv = (sd / m) * 100 if m > 0 else 0.0
    parts.append(
        f"  Std dev: {n(js_round(sd, decimals))}{unit} (CV {n(js_round(cv))}%)"
    )
    return "\n".join(parts)


def _goals_on(goals: Row | GoalsByDate | None) -> GoalsByDate:
    if callable(goals):
        return goals
    fixed = goals
    return lambda _date: fixed


def _goal_number(goals_on: GoalsByDate, date: str, name: str) -> float | None:
    g = goals_on(date)
    return goal_num(g.get(name)) if g is not None else None


def compute_trends(buckets: list[DailyBucket], goals: Row | GoalsByDate | None) -> str:
    """``computeTrends``: logging activity, a stat block per nutrient, extremes and
    day-of-week calorie averages."""
    if not buckets:
        return "No data in range."
    goals_on = _goals_on(goals)

    def target_for(name: str) -> Callable[[str], float | None]:
        return lambda date: _goal_number(goals_on, date, name)

    logged = [b for b in buckets if non_empty(b)]
    alcohol = _covered_series(buckets, "alcohol_g", target_for("daily_alcohol_g"))
    caffeine = _covered_series(buckets, "caffeine_mg", target_for("daily_caffeine_mg"))
    sections: list[str] = []

    def push(line: str | None) -> None:
        if line is not None:
            sections.append(line)

    sections.append(
        f"Trends — {buckets[0].date} to {buckets[-1].date} ({len(buckets)} days)"
    )
    sections.append(
        "\n".join(
            [
                "Logging activity:",
                f"  Days with any log: {len(logged)}/{len(buckets)} "
                f"({n(js_round((len(logged) / len(buckets)) * 100, 0))}%)",
                f"  Current logging streak: {current_streak(buckets, non_empty)} days",
                f"  Longest logging streak: {longest_streak(buckets, non_empty)} days",
            ]
        )
    )
    push(
        _format_stat_line(
            "Calories",
            " kcal",
            _full_series(buckets, "calories", target_for("daily_calories")),
        )
    )
    push(
        _format_stat_line(
            "Protein",
            "g",
            _full_series(buckets, "protein_g", target_for("daily_protein_g")),
        )
    )
    push(
        _format_stat_line(
            "Carbs", "g", _full_series(buckets, "carbs_g", target_for("daily_carbs_g"))
        )
    )
    push(
        _format_stat_line(
            "Fat", "g", _full_series(buckets, "fat_g", target_for("daily_fat_g"))
        )
    )
    push(
        _format_stat_line(
            "Fiber",
            "g",
            _covered_series(buckets, "fiber_g", target_for("daily_fiber_g")),
        )
    )
    push(
        _format_stat_line(
            "Sugar",
            "g",
            _covered_series(buckets, "sugar_g", target_for("daily_sugar_g")),
            "ceiling",
        )
    )
    if any(v > 0 for v in alcohol.values):
        push(_format_stat_line("Alcohol", "g", alcohol, "ceiling"))
    if any(v > 0 for v in caffeine.values):
        push(_format_stat_line("Caffeine", " mg", caffeine, "ceiling", 0))
    push(
        _format_stat_line(
            "Water",
            " ml",
            _full_series(buckets, "water_ml", target_for("daily_water_ml")),
        )
    )

    if logged:
        cal = target_for("daily_calories")
        all_have_target = all(cal(b.date) is not None for b in logged)
        per_day = all((t := cal(b.date)) is not None and t > 0 for b in logged)
        best: DailyBucket | None = None
        worst: DailyBucket | None = None
        if per_day:
            best_dist, worst_dist = math.inf, -math.inf
            for b in logged:
                target = cal(b.date) or 0.0
                dist = abs(b.calories - target)
                if dist < best_dist:
                    best_dist, best = dist, b
                if dist > worst_dist:
                    worst_dist, worst = dist, b
        else:
            best = logged[0]
            for b in logged[1:]:
                best = best if best.calories < b.calories else b
            worst = logged[0]
            for b in logged[1:]:
                worst = worst if worst.calories > b.calories else b
        if best is not None and worst is not None:
            sections.append(
                "\n".join(
                    [
                        "Extremes (by calories):",
                        f"  Closest to {'target' if all_have_target else 'lowest'}: "
                        f"{best.date} — {n(best.calories)} kcal, "
                        f"{n(js_round(best.protein_g))}g P",
                        f"  Furthest / highest: {worst.date} — {n(worst.calories)} kcal, "
                        f"{n(js_round(worst.protein_g))}g P",
                    ]
                )
            )

    dow_totals = [0.0] * 7
    dow_counts = [0] * 7
    for b in buckets:
        if not non_empty(b):
            continue
        d = utc_weekday(b.date)
        dow_totals[d] += b.calories
        dow_counts[d] += 1
    dow_lines = [
        f"  {name}: —"
        if dow_counts[i] == 0
        else f"  {name}: {n(math_round(dow_totals[i] / dow_counts[i]))} kcal avg"
        for i, name in enumerate(_DOW)
    ]
    sections.append("\n".join(["Day-of-week calorie averages:", *dow_lines]))
    return "\n\n".join(sections)


# ---- meal patterns


def compute_meal_patterns(buckets: list[DailyBucket], tz: str = "UTC") -> str:
    """``computeMealPatterns``: meal-type presence, the breakfast, big-lunch and
    late-dinner effects, weekend vs weekday and calorie outlier days."""
    logged = [b for b in buckets if non_empty(b)]
    if not logged:
        return "No data in range."
    sections = [
        f"Patterns — {buckets[0].date} to {buckets[-1].date} "
        f"({len(logged)} logged days of {len(buckets)})"
    ]
    presence: list[str] = []
    for t in ("breakfast", "lunch", "dinner", "snack"):
        with_type = [b for b in logged if t in b.meal_types]
        rate = (len(with_type) / len(logged)) * 100
        presence.append(
            f"  {t}: {len(with_type)}/{len(logged)} days ({n(js_round(rate, 0))}%)"
        )
    sections.append("\n".join(["Meal-type presence (logged days):", *presence]))

    def avg_of(xs: list[DailyBucket], name: str) -> str:
        return n(js_round(mean([b.value(name) for b in xs])))

    def avg_cal(xs: list[DailyBucket]) -> float:
        return mean([b.calories for b in xs])

    with_bf = [b for b in logged if "breakfast" in b.meal_types]
    without_bf = [b for b in logged if "breakfast" not in b.meal_types]
    if with_bf and without_bf:
        sections.append(
            "\n".join(
                [
                    "Breakfast effect:",
                    f"  Days WITH breakfast: {len(with_bf)} — {avg_of(with_bf, 'calories')} kcal, "
                    f"{avg_of(with_bf, 'protein_g')}g P, {avg_of(with_bf, 'water_ml')} ml water",
                    f"  Days WITHOUT breakfast: {len(without_bf)} — {avg_of(without_bf, 'calories')} kcal, "
                    f"{avg_of(without_bf, 'protein_g')}g P, {avg_of(without_bf, 'water_ml')} ml water",
                    f"  Delta: {n(js_round(avg_cal(with_bf) - avg_cal(without_bf)))} kcal",
                ]
            )
        )

    def lunch_kcal(b: DailyBucket) -> float:
        s = 0.0
        for m in b.meals:
            if m.get("meal_type") == "lunch":
                v = m.get("calories")
                s += float(v) if v is not None else 0.0
        return s

    big = [b for b in logged if lunch_kcal(b) >= 900]
    normal = [b for b in logged if 0 < lunch_kcal(b) < 900]
    if big and normal:
        sections.append(
            "\n".join(
                [
                    "High-calorie-lunch days (lunch ≥ 900 kcal):",
                    f"  Frequency: {len(big)}/{len(logged)} days",
                    f"  Avg daily total on big-lunch days: {n(js_round(avg_cal(big)))} kcal",
                    f"  Avg daily total on normal-lunch days: {n(js_round(avg_cal(normal)))} kcal",
                ]
            )
        )

    def is_late(b: DailyBucket) -> bool:
        for m in b.meals:
            if m.get("meal_type") != "dinner":
                continue
            h = hour_in_tz(m["logged_at"], tz)
            if h >= 20 or h < 4:
                return True
        return False

    late = [b for b in logged if is_late(b)]
    early = [b for b in logged if "dinner" in b.meal_types and not is_late(b)]
    if late and early:
        sections.append(
            "\n".join(
                [
                    "Late-dinner effect (dinner ≥ 20:00 local):",
                    f"  Late-dinner days: {len(late)} — avg {n(js_round(avg_cal(late)))} kcal, "
                    f"{avg_of(late, 'protein_g')}g P",
                    f"  Early-dinner days: {len(early)} — avg {n(js_round(avg_cal(early)))} kcal, "
                    f"{avg_of(early, 'protein_g')}g P",
                ]
            )
        )

    weekend = [b for b in logged if utc_weekday(b.date) in (0, 6)]
    weekday = [b for b in logged if utc_weekday(b.date) not in (0, 6)]
    if weekend and weekday:
        sections.append(
            "\n".join(
                [
                    "Weekend vs weekday:",
                    f"  Weekday avg: {n(js_round(avg_cal(weekday)))} kcal, {avg_of(weekday, 'protein_g')}g P",
                    f"  Weekend avg: {n(js_round(avg_cal(weekend)))} kcal, {avg_of(weekend, 'protein_g')}g P",
                ]
            )
        )

    cals = [b.calories for b in logged]
    m = mean(cals)
    sd = std_dev(cals)
    outliers = [b for b in logged if abs(b.calories - m) > 2 * sd]
    if outliers and sd > 0:
        # Array.prototype.sort is stable, as sorted is.
        top = sorted(outliers, key=lambda b: -abs(b.calories - m))[:5]
        lines = [
            f"  {b.date}: {n(b.calories)} kcal ({'+' if b.calories > m else ''}"
            f"{n(js_round(b.calories - m))} vs avg)"
            for b in top
        ]
        sections.append("\n".join(["Outlier days (>2σ from avg):", *lines]))  # noqa: RUF001
    return "\n\n".join(sections)


# ---- weekly digest


@dataclass(frozen=True, slots=True)
class DigestTarget:
    """A week's target for one goal: ``full`` (one value, ``averaged`` when the days
    differ), ``partial`` (set on ``covered`` of ``total`` days) or ``none``."""

    kind: Literal["full", "partial", "none"]
    value: float = 0.0
    averaged: bool = False
    covered: int = 0
    total: int = 0

    def wire(self) -> dict[str, Any]:
        if self.kind == "full":
            return {"kind": "full", "value": self.value, "averaged": self.averaged}
        if self.kind == "partial":
            return {"kind": "partial", "covered": self.covered, "total": self.total}
        return {"kind": "none"}


def _weekly_digest_target(
    buckets: list[DailyBucket],
    goals_on: GoalsByDate,
    name: str,
    direction: StatDirection,
    partial_nutrient: str | None = None,
    caffeine_field: bool = False,
) -> DigestTarget:
    """``weeklyDigestTarget``."""
    source = (
        [b for b in buckets if day_carries(b.meals, partial_nutrient)]
        if partial_nutrient
        else buckets
    )
    raw = [_goal_number(goals_on, b.date, name) for b in source]
    applicable = [t for t in raw if t is not None and target_applies(t, direction)]
    if not applicable:
        return DigestTarget("none")
    if len(applicable) < len(source):
        return DigestTarget("partial", covered=len(applicable), total=len(source))
    first = applicable[0]
    if all(t == first for t in applicable):
        # One shared target prints exactly as stored; only caffeine is whole mg.
        return DigestTarget("full", math_round(first) if caffeine_field else first)
    avg = mean(applicable)
    value = math_round(avg) if caffeine_field else js_round(avg)
    return DigestTarget("full", value, averaged=True)


def _best_and_roughest(
    meal_days: list[DailyBucket], goals_on: GoalsByDate
) -> tuple[DailyBucket, DailyBucket]:
    """The logged day closest to and furthest from its own calorie goal when every
    one has a goal, else the lowest and the highest (``reduce`` with no seed: ties
    keep the earlier day for the closest and the later one for the furthest)."""

    def goal(b: DailyBucket) -> float:
        return _goal_number(goals_on, b.date, "daily_calories") or 0.0

    per_day = all(
        (t := _goal_number(goals_on, b.date, "daily_calories")) is not None and t > 0
        for b in meal_days
    )
    best = worst = meal_days[0]
    for b in meal_days[1:]:
        if per_day:
            if not abs(best.calories - goal(best)) <= abs(b.calories - goal(b)):
                best = b
            if not abs(worst.calories - goal(worst)) >= abs(b.calories - goal(b)):
                worst = b
        else:
            if not best.calories < b.calories:
                best = b
            if not worst.calories > b.calories:
                worst = b
    return best, worst


def best_and_roughest(
    buckets: Sequence[DailyBucket], goals_on: GoalsByDate
) -> tuple[DailyBucket, DailyBucket] | None:
    """The best and roughest of the days with meals; None when there are none."""
    meal_days = [b for b in buckets if b.meals]
    return _best_and_roughest(meal_days, goals_on) if meal_days else None


def compute_weekly_digest(
    buckets: list[DailyBucket], goals: Row | GoalsByDate | None
) -> str:
    """``computeWeeklyDigest``: the logged-day count, daily averages against the
    targets, and the best and roughest day of the week."""
    if not buckets:
        return "No data in the past week."
    goals_on = _goals_on(goals)
    days = len(buckets)
    logged = [b for b in buckets if non_empty(b)]

    def avg_of(name: str) -> float:
        return js_round(mean([b.value(name) for b in buckets]))

    def covered(nutrient: str) -> tuple[float | None, int]:
        carrying = [b for b in buckets if day_carries(b.meals, nutrient)]
        if not carrying:
            return None, 0
        return js_round(mean([b.value(nutrient) for b in carrying])), len(carrying)

    fiber, fiber_days = covered("fiber_g")
    sugar, sugar_days = covered("sugar_g")
    alcohol, alcohol_days = covered("alcohol_g")
    caffeine, caffeine_days = covered("caffeine_mg")
    caffeine_avg = math_round(caffeine) if caffeine is not None else None
    total_meals = 0
    for b in buckets:
        total_meals += len(b.meals)

    lines = [
        f"Weekly digest — {buckets[0].date} to {buckets[-1].date}",
        "",
        f"Logged {len(logged)}/{days} days, {total_meals} meals total.",
        "",
        f"Daily averages (per calendar day; {len(logged)} of {days} days logged):"
        if len(logged) < days
        else "Daily averages:",
    ]

    def line(
        label: str,
        val: float,
        unit: str,
        target: DigestTarget,
        noun: Literal["target", "limit"] = "target",
        over: int | None = None,
    ) -> str:
        note = (
            f" — over {over} of {days} days with data"
            if over is not None and over < days
            else ""
        )
        if target.kind == "partial":
            return (
                f"  {label}: {n(val)}{unit}{note} — target set on "
                f"{target.covered} of {target.total} days"
            )
        if target.kind == "none":
            return f"  {label}: {n(val)}{unit}{note}"
        value = target.value
        if not target_applies(value, "ceiling" if noun == "limit" else "floor"):
            return f"  {label}: {n(val)}{unit}{note}"
        if value == 0:
            verdict = f"{n(val)}{unit} over" if val > 0 else "clear"
            return f"  {label}: {n(val)}{unit} / 0{unit} limit ({verdict}){note}"
        pct = js_round((val / value) * 100, 0)
        vary = f" (daily {noun}s vary; averaged)" if target.averaged else ""
        return (
            f"  {label}: {n(val)}{unit} / {n(value)}{unit} {noun} ({n(pct)}%)"
            f"{vary}{note}"
        )

    def target(
        name: str, direction: StatDirection, nutrient: str | None = None
    ) -> DigestTarget:
        return _weekly_digest_target(buckets, goals_on, name, direction, nutrient)

    lines.append(
        line("Calories", avg_of("calories"), " kcal", target("daily_calories", "floor"))
    )
    lines.append(
        line("Protein", avg_of("protein_g"), "g", target("daily_protein_g", "floor"))
    )
    lines.append(
        line("Carbs", avg_of("carbs_g"), "g", target("daily_carbs_g", "floor"))
    )
    lines.append(line("Fat", avg_of("fat_g"), "g", target("daily_fat_g", "floor")))
    if fiber is not None:
        fiber_target = target("daily_fiber_g", "floor", "fiber_g")
        lines.append(line("Fiber", fiber, "g", fiber_target, "target", fiber_days))
    if sugar is not None:
        sugar_target = target("daily_sugar_g", "ceiling", "sugar_g")
        lines.append(line("Sugar", sugar, "g", sugar_target, "limit", sugar_days))
    if alcohol is not None and alcohol > 0:
        alcohol_target = target("daily_alcohol_g", "ceiling", "alcohol_g")
        lines.append(
            line("Alcohol", alcohol, "g", alcohol_target, "limit", alcohol_days)
        )
    if caffeine_avg is not None and caffeine_avg > 0:
        caffeine_target = _weekly_digest_target(
            buckets, goals_on, "daily_caffeine_mg", "ceiling", "caffeine_mg", True
        )
        lines.append(
            line(
                "Caffeine",
                caffeine_avg,
                " mg",
                caffeine_target,
                "limit",
                caffeine_days,
            )
        )
    lines.append(
        line(
            "Water",
            js_round(mean([b.water_ml for b in buckets])),
            " ml",
            target("daily_water_ml", "floor"),
        )
    )

    found = best_and_roughest(logged, goals_on)
    if found is not None:
        best, worst = found
        lines.append("")
        lines.append(
            f"Best day: {best.date} ({n(best.calories)} kcal, "
            f"{n(js_round(best.protein_g))}g P)"
        )
        lines.append(
            f"Roughest day: {worst.date} ({n(worst.calories)} kcal, "
            f"{n(js_round(worst.protein_g))}g P)"
        )

    if all(goals_on(b.date) is None for b in buckets):
        lines.append("")
        lines.append(
            "(Tip: call set_nutrition_goals to get target-based coaching in future "
            "digests.)"
        )
    return "\n".join(lines)
