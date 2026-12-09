"""A person's nutrition goals: the standing defaults, per-day overrides, and the
text and payloads that show them (``db/nutrition.ts``' goals half,
``mcp/tools/goals.ts``, ``mcp/shared.ts``' goal helpers).

The nutrition domain reads a person's goals for a day or a range through here
(``goals_for_date``, ``goals_for_range``); ``set_nutrition_goals`` writes them,
through the agent-action guard whenever it clears what a person set.
"""

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from foodable_api.core import clock
from foodable_api.core.actor import Actor
from foodable_api.core.db import Tx, run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.guard import (
    DestructiveWrite,
    Refused,
    SnapshotRecorder,
    ToolCaller,
    run_destructive,
    with_undo,
)
from foodable_api.core.ids import new_id
from foodable_api.core.insights import (
    GOAL_DAY_FIELDS,
    GoalsByDate,
    date_diff_days,
    goal_day_from_row,
    goals_resolver,
    is_calendar_date,
)
from foodable_api.core.insights import (
    goals_for_date as resolve_goals_for_date,
)
from foodable_api.core.js_date import iso_string
from foodable_api.core.js_date import parse as parse_date
from foodable_api.core.js_number import math_round, number_to_string, to_fixed
from foodable_api.core.js_text import js_trim
from foodable_api.core.notify import Notify
from foodable_api.domains.goals import repository
from foodable_api.domains.profile import service as profile
from foodable_api.domains.weight import service as weight

type Row = Mapping[str, Any]
Direction = Literal["floor", "ceiling"]

MAX_CALORIES = 20_000
MAX_GOAL_G = 9_999.99
MAX_GOAL_MG = 99_999.99
GOAL_NAME_MAX = 40
GOAL_NOTE_MAX = 280
MAX_GOAL_DAYS_PER_CALL = 92

GOAL_TARGET_ARGS = (*GOAL_DAY_FIELDS, "target_weight")

_GRAMS_PER_DRINK = {"us": 14.0, "uk": 7.893}
_DRINK_LABEL = {"us": "US drinks", "uk": "UK units"}


def js(value: float | int) -> str:
    """A number as a JS template literal prints it."""
    return number_to_string(float(value))


# ---- display


def has_active_target(target: float | None, direction: Direction = "floor") -> bool:
    """``hasActiveTarget``: a zero limit is real, a zero floor is unset."""
    if target is None or math.isnan(target):
        return False
    return target >= 0 if direction == "ceiling" else target > 0


def format_alcohol(grams: float, unit: str) -> str:
    """``formatAlcohol``: ``28 g (2.0 US drinks)``."""
    rounded = math_round(grams * 10) / 10
    drinks = to_fixed(grams / _GRAMS_PER_DRINK[unit], 1)
    return f"{js(rounded)} g ({drinks} {_DRINK_LABEL[unit]})"


def format_mg(mg: float) -> str:
    return f"{js(math_round(mg))} mg"


def goals_payload_of(goals: Row | None, alcohol: str | None) -> dict[str, Any] | None:
    """``goalsPayloadOf``: the goals as the widgets read them."""
    if not goals:
        return None
    return {
        "calories": goals.get("daily_calories"),
        "protein_g": goals.get("daily_protein_g"),
        "carbs_g": goals.get("daily_carbs_g"),
        "fat_g": goals.get("daily_fat_g"),
        "fiber_g": goals.get("daily_fiber_g"),
        "sugar_g": goals.get("daily_sugar_g"),
        "alcohol_g": goals.get("daily_alcohol_g") if alcohol else None,
        "caffeine_mg": goals.get("daily_caffeine_mg"),
        "water_ml": goals.get("daily_water_ml"),
        "goal_name": goals.get("goal_name"),
        "goal_note": goals.get("goal_note"),
        "goals_set_on": goals.get("goals_set_on"),
    }


def format_goals(
    goals: Row | None, weight_unit: str = "kg", alcohol: str | None = None
) -> str:
    """``formatGoals``: the standing goals, one line each."""
    if not goals:
        return (
            "No nutrition goals set. Use set_nutrition_goals to define daily targets."
        )

    def floor(v: Any, render: Callable[[Any], str]) -> str:
        return render(v) if has_active_target(v, "floor") else "not set"

    def ceiling(v: Any, render: Callable[[Any], str]) -> str:
        return render(v) if has_active_target(v, "ceiling") else "not set"

    name = goals.get("goal_name")
    set_on = goals.get("goals_set_on")
    parts = [
        f"Current daily goals: {name}{f' (set {set_on})' if set_on else ''}"
        if name
        else "Current daily goals:"
    ]
    if goals.get("goal_note"):
        parts.append(f"Note: {goals['goal_note']}")
    parts.append(
        f"- Calories: {floor(goals.get('daily_calories'), lambda n: f'{js(n)} kcal')}"
    )
    parts.append(
        f"- Protein: {floor(goals.get('daily_protein_g'), lambda n: f'{js(n)}g')}"
    )
    parts.append(f"- Carbs: {floor(goals.get('daily_carbs_g'), lambda n: f'{js(n)}g')}")
    parts.append(f"- Fat: {floor(goals.get('daily_fat_g'), lambda n: f'{js(n)}g')}")
    parts.append(f"- Fiber: {floor(goals.get('daily_fiber_g'), lambda n: f'{js(n)}g')}")
    parts.append(
        f"- Sugar (total, max): {ceiling(goals.get('daily_sugar_g'), lambda n: f'{js(n)}g')}"
    )
    if alcohol:
        parts.append(
            f"- Alcohol (max): "
            f"{ceiling(goals.get('daily_alcohol_g'), lambda n: format_alcohol(n, alcohol))}"
        )
    parts.append(
        f"- Caffeine (max): {ceiling(goals.get('daily_caffeine_mg'), format_mg)}"
    )
    parts.append(
        f"- Water: {floor(goals.get('daily_water_ml'), lambda n: f'{js(n)} ml')}"
    )
    target = goals.get("target_weight_g")
    parts.append(
        "- Target weight: "
        + (
            weight.format_weight(target, weight_unit)  # pyright: ignore[reportArgumentType]
            if target is not None
            else "not set"
        )
    )
    return "\n".join(parts)


def alcohol_hidden_note(carried: bool, alcohol: str | None, subject: str) -> str:
    """``alcoholHiddenNote``: alcohol saved while tracking is off goes unseen."""
    if not carried or alcohol is not None:
        return ""
    return (
        f"\n\n({subject}, but alcohol tracking is off for this account so it is not "
        "shown. Turn it on with set_alcohol_tracking.)"
    )


# ---- reads


async def get_goals(actor: Actor, user_id: str) -> dict[str, Any] | None:
    """``getNutritionGoals``: the standing goals, or None."""
    async with run(actor) as tx:
        return await repository.goals_of(tx, user_id)


async def has_goals(actor: Actor, user_id: str) -> bool:
    return await get_goals(actor, user_id) is not None


async def goals_for_date(
    actor: Actor, user_id: str, date: str
) -> dict[str, Any] | None:
    """``getGoalsForDate``: the standing goals with the day's override over them."""
    async with run(actor) as tx:
        defaults = await repository.goals_of(tx, user_id)
        if not is_calendar_date(date):
            return resolve_goals_for_date(defaults, [], date)
        override = await repository.day_override(tx, user_id, date)
    found = [goal_day_from_row(override)] if override else []
    return resolve_goals_for_date(defaults, found, date)


async def goals_for_range(
    actor: Actor, user_id: str, start: str, end: str
) -> tuple[dict[str, Any] | None, GoalsByDate]:
    """``getGoalsForRange``: the standing goals, and the goals of any date in the
    range from one read of its overrides."""
    async with run(actor) as tx:
        defaults = await repository.goals_of(tx, user_id)
        if not is_calendar_date(start) or not is_calendar_date(end):
            return defaults, goals_resolver(defaults, [])
        overrides = await repository.day_overrides_between(tx, user_id, start, end)
    return defaults, goals_resolver(defaults, [goal_day_from_row(r) for r in overrides])


async def latest_weight(actor: Actor, user_id: str) -> dict[str, Any] | None:
    async with run(actor) as tx:
        return await repository.latest_weight(tx, user_id)


# ---- writes


def _stored_integer(value: float | None) -> int | None:
    return None if value is None else int(math_round(value))


async def upsert_goals(
    actor: Actor, user_id: str, fields: Mapping[str, Any]
) -> dict[str, Any]:
    """``upsertNutritionGoals``: the given fields (calories and water as whole
    numbers), on the person's row."""
    payload: dict[str, Any] = {
        "user_id": user_id,
        "updated_at": profile.js_iso(clock.now()),
    }
    for key, value in fields.items():
        if key in ("daily_calories", "daily_water_ml"):
            payload[key] = _stored_integer(value)
        else:
            payload[key] = value
    async with run(actor) as tx:
        return await repository.upsert_goals(tx, payload)


async def upsert_goal_days(
    actor: Actor,
    user_id: str,
    household_id: str,
    dates: Sequence[str],
    patch: Mapping[str, float | None],
) -> None:
    """``upsertGoalDays``: only the given targets, one statement per day; a day
    left with no target is removed."""
    for date in dates:
        if not is_calendar_date(date):
            raise ApiError(
                Code.invalid_input, f"upsert goal days: invalid calendar date {date}"
            )
    provided = [f for f in GOAL_DAY_FIELDS if f in patch]
    unique = list(dict.fromkeys(dates))
    if not provided or not unique:
        return
    async with run(actor) as tx:
        for date in unique:
            payload: dict[str, Any] = {
                "id": new_id(),
                "household_id": household_id,
                "user_id": user_id,
                "date": date,
                "updated_at": profile.js_iso(clock.now()),
            }
            for f in provided:
                v = patch[f]
                payload[f] = (
                    _stored_integer(v)
                    if f in ("daily_calories", "daily_water_ml")
                    else v
                )
            written = goal_day_from_row(
                await repository.upsert_day(tx, payload, provided)
            )
            if all(written[f] is None for f in GOAL_DAY_FIELDS):
                await repository.drop_empty_day(tx, user_id, household_id, date)


_CEILINGS = frozenset({"daily_sugar_g", "daily_alcohol_g", "daily_caffeine_mg"})
NO_TARGET_LEFT = "Set at least one daily target."


def _number(value: Any) -> float | None:
    return None if value is None else float(value)


def _as_stored(field: str, value: float | None) -> float | None:
    """What the store keeps of ``value``: calories and water as whole numbers
    (``toStoredInteger``), the target weight as its integer column rounds it."""
    if value is None:
        return None
    if field in ("daily_calories", "daily_water_ml"):
        return float(math_round(value))
    if field == "target_weight_g":
        return float(round(value))
    return float(value)


def changes_targets(stored: Row | None, patch: Mapping[str, Any]) -> bool:
    """``changesTargets``: a target sent differs from the stored one (or none was
    stored), after the store's own rounding."""
    return any(
        _as_stored(f, _number(patch[f])) != _number(stored.get(f) if stored else None)
        for f in (*GOAL_DAY_FIELDS, "target_weight_g")
        if f in patch
    )


def has_any_target(goals: Mapping[str, Any]) -> bool:
    """The web form's rule: some daily target is active (a floor of 0 is not)."""
    return any(
        has_active_target(
            _number(goals.get(f)), "ceiling" if f in _CEILINGS else "floor"
        )
        for f in GOAL_DAY_FIELDS
    )


async def update_standing_goals(
    actor: Actor, user_id: str, fields: Mapping[str, Any]
) -> dict[str, Any]:
    """A person changing their own standing goals (the web's Settings > Goals):
    the given fields only, labels cleaned, and today recorded as the day they were
    set when a target changed (``parseGoalsForm``'s ``changesTargets``). Refused
    when no daily target would be left: a goals row with nothing set makes the
    chat widgets render blank. Not an agent write, so no guard."""
    patch = dict(fields)
    for label in ("goal_name", "goal_note"):
        if label in patch:
            patch[label] = clean_goal_label(label, patch[label])
    async with run(actor):
        stored = await get_goals(actor, user_id)
        if not has_any_target({**(stored or {}), **patch}):
            raise ApiError(Code.invalid_input, NO_TARGET_LEFT)
        if changes_targets(stored, patch):
            tz = profile.timezone_of(await profile.get_profile(actor, user_id)) or "UTC"
            patch["goals_set_on"] = profile.today_in_tz(tz)
        return await upsert_goals(actor, user_id, patch)


async def goal_days(actor: Actor, user_id: str) -> list[dict[str, Any]]:
    """``getAllGoalDays``: every per-day override, oldest first."""
    async with run(actor) as tx:
        rows = await repository.all_days(tx, user_id)
    return [goal_day_from_row(r) for r in rows]


async def clear_own_days(
    actor: Actor, user_id: str, household_id: str, dates: Sequence[str]
) -> int:
    """A person removing their own overrides on ``dates`` (Settings > Goals,
    ``clearGoalDays``). Not an agent write, so no guard."""
    for date in dates:
        if not is_calendar_date(date):
            raise ApiError(Code.invalid_input, "Choose a valid day.")
    async with run(actor) as tx:
        found = await repository.day_rows(tx, user_id, household_id, dates)
        return await repository.remove_days(
            tx, user_id, household_id, [str(r["id"]) for r in found]
        )


_CLEARED_GOALS: dict[str, Any] = {
    **{f: None for f in GOAL_DAY_FIELDS},
    "target_weight_g": None,
    "goal_name": None,
    "goal_note": None,
    "goals_set_on": None,
}


async def clear_own_goals(actor: Actor, user_id: str, household_id: str) -> None:
    """A person clearing all their goals in one step (Settings > Goals > Clear
    all): every per-day override, then the standing targets, name and note."""
    async with run(actor) as tx:
        dates = await repository.all_day_dates(tx, user_id)
        found = await repository.day_rows(tx, user_id, household_id, dates)
        await repository.remove_days(
            tx, user_id, household_id, [str(r["id"]) for r in found]
        )
        if await repository.goals_of(tx, user_id) is not None:
            await upsert_goals(actor, user_id, _CLEARED_GOALS)


# ---- set_nutrition_goals


def clean_goal_label(field: str, value: str | None) -> str | None:
    """``cleanGoalLabel``: trimmed, blank is null, refused past its limit."""
    if value is None:
        return None
    text = js_trim(value)
    if text == "":
        return None
    limit = GOAL_NAME_MAX if field == "goal_name" else GOAL_NOTE_MAX
    if len(text) > limit:
        label = "Goal name" if field == "goal_name" else "Goal note"
        raise ApiError(
            Code.invalid_input, f"{label} must be at most {limit} characters."
        )
    return text


def _add_days(date: str, days: int) -> str:
    return iso_string(parse_date(f"{date}T00:00:00Z") + days * 86_400_000)[:10]


def goal_day_window(
    date: str | None, start: str | None, end: str | None
) -> tuple[list[str], str]:
    """``resolveGoalDayWindow``: the days a per-day write covers, and its label."""
    has_date, has_from, has_to = date is not None, start is not None, end is not None
    if has_date and (has_from or has_to):
        raise ApiError(Code.invalid_input, "Pass date or from and to, not both.")
    if has_from != has_to:
        raise ApiError(Code.invalid_input, "Pass both from and to for a date range.")
    first = start if has_from else date
    last = end if has_from else date
    assert first is not None  # noqa: S101
    assert last is not None  # noqa: S101
    if not is_calendar_date(first):
        raise ApiError(Code.invalid_input, f"Invalid calendar date: {first}")
    if not is_calendar_date(last):
        raise ApiError(Code.invalid_input, f"Invalid calendar date: {last}")
    if first > last:
        raise ApiError(Code.invalid_input, "from must be on or before to.")
    count = int(date_diff_days(first, last)) + 1  # both are calendar dates
    if count > MAX_GOAL_DAYS_PER_CALL:
        raise ApiError(
            Code.invalid_input,
            f"Date range may include at most {MAX_GOAL_DAYS_PER_CALL} days per call "
            f"({count} given).",
        )
    days = [_add_days(first, i) for i in range(count)]
    label = f"{first} only" if first == last else f"{first} to {last} ({count} days)"
    return days, label


def _overrides(count: int) -> str:
    return f"{count} per-day goal override{'' if count == 1 else 's'}"


def _emptied_by(existing: Sequence[Row], patch: Mapping[str, Any]) -> list[Row]:
    return [
        row
        for row in existing
        if all(
            (patch[f] if f in patch else row.get(f)) is None for f in GOAL_DAY_FIELDS
        )
    ]


def _nulled_by(existing: Sequence[Row], patch: Mapping[str, Any]) -> list[Row]:
    return [
        row
        for row in existing
        if any(
            f in patch and patch[f] is None and row.get(f) is not None
            for f in GOAL_DAY_FIELDS
        )
    ]


def _changed_by(row: Row, patch: Mapping[str, Any]) -> bool:
    for f in GOAL_DAY_FIELDS:
        if f not in patch:
            continue
        nxt, current = patch[f], row.get(f)
        if nxt is None or current is None:
            if nxt != current:
                return True
            continue
        if float(nxt) != float(current):
            return True
    return False


class _StepRefusedError(Exception):
    """A guarded step refused inside the clear-all transaction: raised so the
    transaction rolls back, and the call answers with the refusal."""

    def __init__(self, refused: Refused) -> None:
        super().__init__("set_nutrition_goals refused")
        self.refused = refused


@dataclass(frozen=True, slots=True)
class GoalsWrite:
    """The arguments of ``set_nutrition_goals``: a field absent from ``given`` was
    omitted; one present holds its value (``None`` clears it)."""

    given: Mapping[str, Any]
    unit: str | None
    date: str | None
    start: str | None
    end: str | None
    clear: bool | None


def _text_result(text: str, structured: dict[str, Any]) -> ToolResult:
    return ToolResult(
        content=[TextContent(type="text", text=text)], structured_content=structured
    )


def _structured(
    scope: str, days: list[str], goals: Row | None, unit: str, alcohol: str | None
) -> dict[str, Any]:
    target = goals.get("target_weight_g") if goals else None
    return {
        "scope": scope,
        "days": days,
        "goals": goals_payload_of(goals, alcohol),
        "target_weight": weight.from_grams(target, "lb" if unit == "lb" else "kg")
        if target is not None
        else None,
        "weight_unit": unit,
    }


async def set_goals(
    caller: ToolCaller,
    user_id: str,
    args: GoalsWrite,
    alcohol: str | None,
    household_id_of: Any,
) -> ToolResult:
    """``set_nutrition_goals``: the standing goals, a day or a range of days, or a
    clear of the overrides; every clear of what a person set goes through the
    guard (refused while a switch is off, recorded, undoable for 24 hours)."""
    actor = caller.actor
    given = args.given
    day_scoped = args.date is not None or args.start is not None or args.end is not None
    goal_name = (
        clean_goal_label("goal_name", given["goal_name"])
        if "goal_name" in given
        else None
    )
    goal_note = (
        clean_goal_label("goal_note", given["goal_note"])
        if "goal_note" in given
        else None
    )
    existing = await get_goals(actor, user_id)
    preferred = await profile.preferred_weight_unit(actor, user_id)
    household_id: str | None = (
        await household_id_of() if day_scoped or args.clear else None
    )
    display_unit = args.unit or preferred or "kg"

    target_weight_g: float | None = None
    if not day_scoped:
        if "target_weight" not in given:
            target_weight_g = existing.get("target_weight_g") if existing else None
        elif given["target_weight"] is None:
            target_weight_g = None
        else:
            write_unit = weight.pick_write_unit(args.unit, preferred)  # pyright: ignore[reportArgumentType]
            target_weight_g = weight.assert_plausible(
                weight.to_grams(given["target_weight"], write_unit), write_unit
            )

    async def override_ids(tx_household: str) -> list[str]:
        async with run(actor) as tx:
            dates = await repository.all_day_dates(tx, user_id)
            found = await repository.day_rows(tx, user_id, tx_household, dates)
        return [str(r["id"]) for r in found]

    async def clear_all(tx_household: str, *, joins: bool = False) -> Refused | Any:
        async def write(
            rec: SnapshotRecorder, _hh: str, _notify: Notify
        ) -> DestructiveWrite[int]:
            ids = await override_ids(tx_household)
            await rec.capture_by_ids("nutrition_goal_days", ids, "deleted")
            async with run(actor) as tx:
                removed = await repository.remove_days(tx, user_id, tx_household, ids)
            return DestructiveWrite(
                value=removed,
                summary=f"Cleared {_overrides(removed)} on every day",
                changed=removed > 0,
            )

        return await run_destructive(
            caller, "set_nutrition_goals", write, target=user_id, joins_open_run=joins
        )

    clear_household = household_id if args.clear is True and not day_scoped else None
    clear_all_undo = ""
    cleared_all = 0
    if clear_household is not None:
        writes_defaults = (
            any(f in given for f in GOAL_TARGET_ARGS)
            or "goal_name" in given
            or "goal_note" in given
        )
        if not writes_defaults:
            done = await clear_all(clear_household)
            if isinstance(done, Refused):
                return done.result
            defaults = existing or await get_goals(actor, user_id)
            text = (
                with_undo(f"Cleared {_overrides(done.value)} on every day.", done.undo)
                + "\n\n"
                + format_goals(defaults, display_unit, alcohol)
            )
            return _text_result(
                text, _structured("days", [], defaults, display_unit, alcohol)
            )

    if day_scoped and household_id is not None:
        days, label = goal_day_window(args.date, args.start, args.end)
        if "target_weight" in given:
            raise ApiError(
                Code.invalid_input,
                "target_weight applies to default goals only, not per-day overrides. "
                "Omit date, from and to to set it.",
            )
        if "goal_name" in given or "goal_note" in given:
            raise ApiError(
                Code.invalid_input,
                "goal_name and goal_note apply to default goals only, not per-day "
                "overrides. Omit date, from and to to set them.",
            )
        hh = household_id
        if args.clear:

            async def clear_days(
                rec: SnapshotRecorder, _hh: str, _notify: Notify
            ) -> DestructiveWrite[int]:
                async with run(actor) as tx:
                    found = await repository.day_rows(tx, user_id, hh, days)
                ids = [str(r["id"]) for r in found]
                await rec.capture_by_ids("nutrition_goal_days", ids, "deleted")
                async with run(actor) as tx:
                    removed = await repository.remove_days(tx, user_id, hh, ids)
                return DestructiveWrite(
                    value=removed,
                    summary=f"Cleared {_overrides(removed)} for {label}",
                    changed=removed > 0,
                )

            done = await run_destructive(
                caller, "set_nutrition_goals", clear_days, target=user_id
            )
            if isinstance(done, Refused):
                return done.result
            defaults = existing or await get_goals(actor, user_id)
            text = (
                with_undo(f"Cleared per-day goal overrides for {label}.", done.undo)
                + "\n\n"
                + format_goals(defaults, display_unit, alcohol)
            )
            return _text_result(
                text, _structured("days", days, defaults, display_unit, alcohol)
            )

        day_patch = {f: given[f] for f in GOAL_DAY_FIELDS if f in given}
        if not day_patch:
            raise ApiError(
                Code.invalid_input,
                "Pass at least one daily goal field to update, or clear: true to "
                "remove overrides.",
            )
        nulls_one = False
        if None in day_patch.values():
            async with run(actor) as tx:
                current = [
                    goal_day_from_row(r)
                    for r in await repository.day_rows(tx, user_id, hh, days)
                ]
            nulls_one = len(_nulled_by(current, day_patch)) > 0
        undo_note = ""
        if nulls_one:

            async def null_days(
                rec: SnapshotRecorder, _hh: str, _notify: Notify
            ) -> DestructiveWrite[None]:
                async with run(actor) as tx:
                    raw = await repository.day_rows(tx, user_id, hh, days)
                found = [{**goal_day_from_row(r), "id": str(r["id"])} for r in raw]
                emptied = _emptied_by(found, day_patch)
                gone = {row["id"] for row in emptied}
                rewritten = [
                    row
                    for row in found
                    if row["id"] not in gone and _changed_by(row, day_patch)
                ]
                await rec.capture_by_ids(
                    "nutrition_goal_days", [r["id"] for r in emptied], "deleted"
                )
                await rec.capture_by_ids(
                    "nutrition_goal_days", [r["id"] for r in rewritten], "updated"
                )
                await upsert_goal_days(actor, user_id, hh, days, day_patch)
                known = {row["id"] for row in found}
                async with run(actor) as tx:
                    after = await repository.day_rows(tx, user_id, hh, days)
                rec.inserted(
                    "nutrition_goal_days",
                    [str(r["id"]) for r in after if str(r["id"]) not in known],
                )
                parts = [
                    p
                    for p in (
                        f"removed {_overrides(len(emptied))}" if emptied else "",
                        f"rewrote {_overrides(len(rewritten))}" if rewritten else "",
                    )
                    if p
                ]
                return DestructiveWrite(
                    value=None,
                    summary=f"Cleared a goal target for {label}"
                    + (f": {', '.join(parts)}" if parts else ""),
                )

            done = await run_destructive(
                caller, "set_nutrition_goals", null_days, target=user_id
            )
            if isinstance(done, Refused):
                return done.result
            undo_note = done.undo
        else:
            await upsert_goal_days(actor, user_id, hh, days, day_patch)
        resolved = (
            await goals_for_date(actor, user_id, days[0]) if len(days) == 1 else None
        )
        note = alcohol_hidden_note(
            given.get("daily_alcohol_g") is not None, alcohol, "Alcohol target saved"
        )
        body = (
            format_goals(resolved, display_unit, alcohol)
            if resolved is not None
            else f"Updated {len(days)} day{'' if len(days) == 1 else 's'}."
        )
        text = f"{with_undo(f'Goals updated for {label}.', undo_note)}\n\n{body}{note}"
        return _text_result(
            text, _structured("days", days, resolved, display_unit, alcohol)
        )

    merged: dict[str, Any] = {
        f: given[f] if f in given else (existing.get(f) if existing else None)
        for f in GOAL_DAY_FIELDS
    }
    merged["target_weight_g"] = target_weight_g
    if "goal_name" in given:
        merged["goal_name"] = goal_name
    if "goal_note" in given:
        merged["goal_note"] = goal_note
    if any(f in given for f in GOAL_TARGET_ARGS):
        tz = profile.timezone_of(await profile.get_profile(actor, user_id)) or "UTC"
        merged["goals_set_on"] = profile.today_in_tz(tz)

    cleared: list[str] = []
    if existing is not None:
        cleared = [
            f
            for f in GOAL_DAY_FIELDS
            if f in given and given[f] is None and existing.get(f) is not None
        ]
        if (
            "target_weight" in given
            and given["target_weight"] is None
            and existing.get("target_weight_g") is not None
        ):
            cleared.append("target_weight")
        if (
            "goal_name" in given
            and goal_name is None
            and existing.get("goal_name") is not None
        ):
            cleared.append("goal_name")
        if (
            "goal_note" in given
            and goal_note is None
            and existing.get("goal_note") is not None
        ):
            cleared.append("goal_note")

    async def write_defaults(
        *, joins: bool = False
    ) -> Refused | tuple[dict[str, Any], str]:
        if not cleared:
            return await upsert_goals(actor, user_id, merged), ""

        async def write(
            rec: SnapshotRecorder, _hh: str, _notify: Notify
        ) -> DestructiveWrite[dict[str, Any]]:
            await rec.capture_by_keys(
                "nutrition_goals", [{"user_id": user_id}], "updated"
            )
            return DestructiveWrite(
                value=await upsert_goals(actor, user_id, merged),
                summary=f"Cleared {', '.join(cleared)} from the default goals",
            )

        done = await run_destructive(
            caller, "set_nutrition_goals", write, target=user_id, joins_open_run=joins
        )
        if isinstance(done, Refused):
            return done
        return done.value, done.undo

    if clear_household is not None:
        # Both parts run in one transaction, as TS's ``inTransaction``: a part the
        # switch refuses, or a write the database refuses, rolls the other back
        # with it, so a refused call changes nothing and records nothing. The
        # overrides' clear is its own entry (only when there are overrides), so
        # undoing it never touches the standing goals.
        try:
            async with run(actor):
                if await override_ids(clear_household):
                    swept = await clear_all(clear_household, joins=True)
                    if isinstance(swept, Refused):
                        raise _StepRefusedError(swept)
                    cleared_all = swept.value
                    clear_all_undo = swept.undo
                written = await write_defaults(joins=True)
                if isinstance(written, Refused):
                    raise _StepRefusedError(written)
        except _StepRefusedError as refused:
            return refused.refused.result
    else:
        written = await write_defaults()
        if isinstance(written, Refused):
            return written.result
    goals, undo_note = written

    note = alcohol_hidden_note(
        given.get("daily_alcohol_g") is not None, alcohol, "Alcohol target saved"
    )
    undo_all = " ".join(dict.fromkeys(u for u in (clear_all_undo, undo_note) if u))
    cleared_note = (
        f"Cleared {_overrides(cleared_all)} on every day. " if cleared_all > 0 else ""
    )
    text = (
        f"{cleared_note}{with_undo('Goals updated.', undo_all)}\n\n"
        f"{format_goals(goals, display_unit, alcohol)}{note}"
    )
    return _text_result(text, _structured("default", [], goals, display_unit, alcohol))


# ---- the export


async def goals_row(tx: Tx, user_id: str) -> Row | None:
    """The standing goals row, or None, for the export."""
    return await repository.goals_of(tx, user_id)


async def all_day_rows(tx: Tx, user_id: str) -> list[Row]:
    """Every per-day override as ``goalDayFromRow`` maps it, oldest first."""
    return [goal_day_from_row(r) for r in await repository.all_days(tx, user_id)]


# ---- the composite views' reads, in the caller's transaction


async def day_override_rows(
    tx: Tx, user_id: str, start: str, end: str
) -> list[dict[str, Any]]:
    """The person's per-day overrides from ``start`` to ``end``, as stored."""
    return await repository.day_overrides_between(tx, user_id, start, end)


async def latest_weight_row(tx: Tx, user_id: str) -> Row | None:
    """The person's newest weigh-in (``getLatestWeight``)."""
    return await repository.latest_weight(tx, user_id)
