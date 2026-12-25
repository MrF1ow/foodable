"""A person's settings, and the clock and calendar they read their days in.

Two halves, both ports of the Bun server:

* **The calendar** (``domain/tz.ts``, ``meal-write.ts`` ``resolveWriteTimestamp``,
  ``shared.ts`` ``formatClockLine``): which local day an instant falls on, where a
  local day starts, and how a ``logged_at`` a caller typed is placed on the
  timeline. Every write tool that takes ``logged_at`` (water, weight, and later
  meals) and every read that groups by day uses these, so one string means one
  instant on both servers. ``Intl`` reads a zone name in any letter case, so a zone
  is looked up case-insensitively here too.
* **The profile** (``db/profiles.ts``): one ``profiles`` row per person, created on
  the first setting saved. A missing row or column reads as each setting's default.

Text the agent reads is the TypeScript server's, byte for byte.
"""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Any, Literal

from foodable_api.core import clock, js_date
from foodable_api.core import tz as tz_names
from foodable_api.core.actor import Actor, UserActor
from foodable_api.core.db import Tx, run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.ids import is_pg_uuid
from foodable_api.core.js_number import string_to_number
from foodable_api.core.js_text import js_trim, json_stringify
from foodable_api.domains.profile import repository

type WeightUnit = Literal["kg", "lb"]
type DrinkUnit = Literal["us", "uk"]
type Profile = dict[str, Any]

WEIGHT_UNITS: tuple[WeightUnit, ...] = ("kg", "lb")
DRINK_UNITS: tuple[DrinkUnit, ...] = ("us", "uk")
HIDEABLE_NUTRIENTS = ("fiber", "sugar", "caffeine")
THEMES = ("light", "dark")

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# ---------------------------------------------------------------- the calendar
#
# Instants are JavaScript time values (ms since the epoch, ``core/js_date``), so a
# date the TS server reads past year 9999 reads the same here; ``js_iso`` and the
# readers also take a ``datetime``. Zones are ``core/tz``'s: Intl's names, read from
# the tz release Bun's ICU uses.

_WEEKDAYS = (
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
)

type Instant = datetime | float

zone = tz_names.zone
validate_tz = tz_names.validate_tz


def _js_errors_as_invalid_input[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """A ``RangeError`` the TS server throws (``Invalid Date``, ``date value is not
    finite in DateTimeFormat …``) is the call's error text there; here it is an
    ``invalid_input`` with the same text (422 over REST, never a 500)."""

    @wraps(fn)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except (js_date.InvalidDateError, tz_names.IntlRangeError) as error:
            raise ApiError(Code.invalid_input, str(error)) from error

    return wrapped


def to_ms(at: Instant) -> float:
    if isinstance(at, datetime):
        return float((at - _EPOCH) // timedelta(milliseconds=1))
    return at


def from_ms(ms: float) -> datetime:
    return _EPOCH + timedelta(milliseconds=ms)


def parse_instant(text: str) -> datetime:
    """An instant as Postgres writes it (``2026-11-30T13:59:00+00:00``)."""
    return datetime.fromisoformat(text)


@_js_errors_as_invalid_input
def js_iso(at: Instant) -> str:
    """``Date.prototype.toISOString``: UTC, milliseconds, ``Z`` (``+010000-…`` past
    year 9999)."""
    return js_date.iso_string(to_ms(at))


def date_in_tz(at: Instant, tz: str) -> str:
    """``dateInTz``: the local calendar date (``YYYY-MM-DD``, the year unpadded as
    ``Intl`` writes it)."""
    return tz_names.local_date(to_ms(at), tz)


def today_in_tz(tz: str) -> str:
    return date_in_tz(clock.now(), tz)


def format_local_date_time(at: Instant, tz: str) -> str:
    """The local wall clock, ``YYYY-MM-DD HH:mm:ss``."""
    y, mo, d, h, mi, s = tz_names.wall_fields(to_ms(at), tz)
    return f"{y}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}"


def weekday_in_tz(at: Instant, tz: str) -> str:
    y, mo, d, *_ = tz_names.wall_fields(to_ms(at), tz, "format")
    day = js_date.make_date(y, mo - 1, d) // js_date.MS_PER_DAY
    # 1970-01-01 was a Thursday.
    return _WEEKDAYS[int(day + 4) % 7]


def format_clock_line(tz: str) -> str:
    """What time it is for a person, as ``get_current_time`` and ``get_profile``
    say it."""
    now = clock.now()
    return (
        f"Local time now: {weekday_in_tz(now, tz)} {format_local_date_time(now, tz)} "
        f"({tz}). UTC now: {js_iso(now)}."
    )


@dataclass(frozen=True, slots=True)
class Placed:
    instant: float
    gap: bool
    ambiguous: bool


def zoned_wall_clock_to_utc(
    y: float, mo: float, d: float, hh: float, mi: float, se: float, tz: str
) -> Placed:
    """The instant of a local wall clock, by the two-candidate rule of ``tz.ts``: a
    time a spring-forward skips takes the later candidate, a time a fall-back repeats
    the earlier one. The fields go through ``Date.UTC`` as there (years 0-99 are
    19xx, a month or day past its range rolls over)."""
    want = js_date.utc(y, mo - 1, d, hh, mi, se)
    c1 = want - (tz_names.wall_as_utc(want, tz) - want)
    c2 = want - (tz_names.wall_as_utc(c1, tz) - c1)
    candidates = [c1] if c1 == c2 else [c1, c2]
    valid = [c for c in candidates if tz_names.wall_as_utc(c, tz) == want]
    if not valid:
        return Placed(max(c1, c2), gap=True, ambiguous=False)
    if len(valid) > 1:
        return Placed(min(valid), gap=False, ambiguous=True)
    return Placed(valid[0], gap=False, ambiguous=False)


def _split_date(date: str) -> tuple[float, float, float]:
    """``splitDate``: ``date.split("-").map(Number)``, refused unless three parts
    whose sum is a number."""
    parts = [string_to_number(p) for p in date.split("-")]
    if len(parts) < 3 or math.isnan(parts[0] + parts[1] + parts[2]):
        raise ApiError(Code.invalid_input, f"Invalid date string: {date}")
    return parts[0], parts[1], parts[2]


@_js_errors_as_invalid_input
def zoned_day_start_utc(date: str, tz: str) -> float:
    """The instant local midnight starts ``date`` in ``tz``."""
    y, m, d = _split_date(date)
    return zoned_wall_clock_to_utc(y, m, d, 0, 0, 0, tz).instant


@_js_errors_as_invalid_input
def zoned_hour_utc(date: str, tz: str, hour: int) -> float:
    y, m, d = _split_date(date)
    return zoned_wall_clock_to_utc(y, m, d, hour, 0, 0, tz).instant


@_js_errors_as_invalid_input
def zoned_next_day_start_utc(date: str, tz: str) -> float:
    """The exclusive end of ``date``: midnight of the day after, in ``tz``. As in
    ``tz.ts``, the next day is ``toISOString().slice(0, 10)``, so past year 9999 it
    is ``+010000-01`` and refused as a date string."""
    y, m, d = _split_date(date)
    start = js_date.utc(y, m - 1, d)
    if math.isnan(start):
        raise js_date.InvalidDateError
    year, month, day, *_ = js_date.fields(start)
    after = js_date.make_date(year, month - 1, day + 1)
    return zoned_day_start_utc(js_date.iso_string(after)[:10], tz)


# ---- logged_at: where a time a caller typed lands on the timeline

_BARE_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})", re.ASCII)
_LOCAL_DATETIME = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?", re.ASCII
)
_OFFSET_DATETIME = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})",
    re.ASCII,
)

LOGGED_AT_FIX = (
    'Use "YYYY-MM-DD" for a date with no known time, "YYYY-MM-DDTHH:mm" for a local '
    'time, or a full ISO 8601 string with an offset such as "2026-01-05T08:30:00+02:00".'
)

_FAILURES = {
    "missing": "no value was given",
    "bare_date_not_a_calendar_date": (
        "that calendar date does not exist (a day/month swap is the usual cause)"
    ),
    "local_time_does_not_exist": "that local date or time does not exist",
    "offset_date_not_a_calendar_date": "that calendar date does not exist",
    "unrecognized_format": "unrecognized format",
    "unparseable": "could not be parsed",
}


def _real_calendar_date(y: int, mo: int, d: int) -> bool:
    """``isRealCalendarDate``: ``Date.UTC`` gives the same date back (so a year 0-99,
    which it reads as 19xx, is not one)."""
    if mo < 1 or mo > 12 or d < 1 or d > 31:
        return False
    probe = js_date.utc(y, mo - 1, d)
    if math.isnan(probe):
        return False
    return js_date.fields(probe)[:3] == (y, mo, d)


@dataclass(frozen=True, slots=True)
class ParsedLoggedAt:
    # A time value (ms since the epoch).
    instant: float
    # A date with no time, anchored at local noon.
    from_bare_date: bool
    # The zone placed it: a bare date or an offset-less local time.
    used_profile_timezone: bool
    local_date: str | None


class LoggedAtError(ApiError):
    """A ``logged_at`` that cannot be placed, or is in the future."""

    def __init__(self, message: str, used_profile_timezone: bool) -> None:
        super().__init__(Code.invalid_input, message)
        self.used_profile_timezone = used_profile_timezone


@_js_errors_as_invalid_input
def parse_logged_at(raw: str | None, tz: str) -> ParsedLoggedAt | str:
    """Where ``raw`` lands, or why it cannot (a ``_FAILURES`` key)."""
    if raw is None or js_trim(raw) == "":
        return "missing"
    text = js_trim(raw)
    local_date: str | None = None
    from_bare_date = False
    if bare := _BARE_DATE.fullmatch(text):
        y, mo, d = (int(bare.group(i)) for i in range(1, 4))
        if not _real_calendar_date(y, mo, d):
            return "bare_date_not_a_calendar_date"
        instant = zoned_hour_utc(text, tz, 12)
        from_bare_date = True
        local_date = text
    elif local := _LOCAL_DATETIME.fullmatch(text):
        y, mo, d, hh, mi = (int(local.group(i)) for i in range(1, 6))
        se = int(local.group(6) or 0)
        if not _real_calendar_date(y, mo, d) or hh > 23 or mi > 59 or se > 59:
            return "local_time_does_not_exist"
        instant = zoned_wall_clock_to_utc(y, mo, d, hh, mi, se, tz).instant
        local_date = f"{local.group(1)}-{local.group(2)}-{local.group(3)}"
    elif offset := _OFFSET_DATETIME.fullmatch(text):
        y, mo, d = (int(offset.group(i)) for i in range(1, 4))
        if not _real_calendar_date(y, mo, d):
            return "offset_date_not_a_calendar_date"
        # ``new Date(text)``: an offset past 23:59 or a fraction with no seconds is
        # NaN there.
        instant = js_date.parse(text)
    else:
        return "unrecognized_format"
    if math.isnan(instant):
        return "unparseable"
    if local_date is not None and date_in_tz(instant, tz) != local_date:
        return "local_date_absent_in_zone"
    return ParsedLoggedAt(
        instant=instant,
        from_bare_date=from_bare_date,
        used_profile_timezone=local_date is not None,
        local_date=local_date,
    )


def logged_at_failure_reason(reason: str, tz: str) -> str:
    if reason == "local_date_absent_in_zone":
        return f"that local date does not exist in timezone {tz}"
    return _FAILURES[reason]


def js_string(text: str) -> str:
    """``JSON.stringify`` of a string."""
    return json_stringify(text)


FUTURE_MEAL_DAYS = 365
"""How far ahead a meal may be logged: the person's today plus this many days."""


def _date_key(date: str) -> tuple[int, int, int]:
    y, m, d = (int(p) for p in date.split("-"))
    return y, m, d


def shift_date(date: str, days: int) -> str:
    """``YYYY-MM-DD`` moved by whole days (``shiftLocalDate``'s arithmetic)."""
    y, m, d = _date_key(date)
    return js_date.iso_string(js_date.utc(y, m - 1, d) + days * js_date.MS_PER_DAY)[:10]


def beyond_future_meal_limit(parsed: ParsedLoggedAt, tz: str, now_ms: float) -> bool:
    """Whether a placed ``logged_at`` falls on a local calendar day after the last
    one a meal may be logged on (the person's today plus ``FUTURE_MEAL_DAYS``): the
    one rule behind meal writes and bulk import."""
    local = parsed.local_date or date_in_tz(parsed.instant, tz)
    last = shift_date(date_in_tz(now_ms, tz), FUTURE_MEAL_DAYS)
    return _date_key(local) > _date_key(last)


def resolve_write_logged_at(
    raw: str,
    tz: str,
    now_ms: int,
    tolerance_ms: int = 5 * 60 * 1000,
    *,
    allow_future: bool = False,
) -> ParsedLoggedAt:
    """``logged_at`` for a manual write: placed, and not in the future (a bare date
    may be today; a time may run up to five minutes ahead of the clock). A meal
    write passes ``allow_future``: any past day, and any future day up to
    ``FUTURE_MEAL_DAYS`` after the person's today, by local calendar day; water and
    weight never do."""
    parsed = parse_logged_at(raw, tz)
    if isinstance(parsed, str):
        raise LoggedAtError(
            f"logged_at is invalid ({js_string(raw)}): "
            f"{logged_at_failure_reason(parsed, tz)}. {LOGGED_AT_FIX}",
            False,
        )
    if allow_future:
        if beyond_future_meal_limit(parsed, tz, now_ms):
            raise LoggedAtError(
                f"logged_at is more than a year ahead ({raw}). Meals can be logged "
                "up to a year ahead.",
                parsed.used_profile_timezone,
            )
        return parsed
    if parsed.from_bare_date and parsed.local_date is not None:
        future = parsed.local_date > date_in_tz(now_ms, tz)
    else:
        future = to_ms(parsed.instant) > now_ms + tolerance_ms
    if future:
        raise LoggedAtError(
            f"logged_at is in the future ({raw}). Log the time the entry was "
            "actually recorded.",
            parsed.used_profile_timezone,
        )
    return parsed


MEAL_RANGE_MAX_DAYS = 62
"""The most days one log with a Through day may cover, both ends counted."""

_THROUGH_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)


@dataclass(frozen=True, slots=True)
class RangeDay:
    day: str
    """The local calendar day, ``YYYY-MM-DD``."""
    logged_at: str
    """When that day's copy is logged, as an ISO instant."""


def range_days(first_ms: float, through: str, tz: str, today: str) -> list[RangeDay]:
    """The days of a log that starts at ``first_ms`` and runs through the local day
    ``through``, both ends included, each at the first day's local wall-clock time
    (a time a daylight-saving change skips moves forward to the next valid one, an
    ambiguous one takes the first). ``today`` is the person's local today.

    Refused as invalid input, naming ``through``, when it is not a ``YYYY-MM-DD``
    date, is before the first day, is more than ``FUTURE_MEAL_DAYS`` after
    ``today`` or leaves more than ``MEAL_RANGE_MAX_DAYS`` days."""
    text = js_trim(through)
    parts = _THROUGH_DATE.fullmatch(text)
    if parts is None or not _real_calendar_date(*_date_key(text)):
        raise ApiError(Code.invalid_input, "through must be a date (YYYY-MM-DD).")
    first = date_in_tz(first_ms, tz)
    if _date_key(text) < _date_key(first):
        raise ApiError(
            Code.invalid_input, f"through must not be before the day ({first})."
        )
    if _date_key(text) > _date_key(shift_date(today, FUTURE_MEAL_DAYS)):
        raise ApiError(
            Code.invalid_input,
            f"through is more than a year ahead ({text}). Meals can be logged up "
            "to a year ahead.",
        )
    y, mo, d = _date_key(first)
    ty, tmo, td = _date_key(text)
    span = (
        js_date.utc(ty, tmo - 1, td) - js_date.utc(y, mo - 1, d)
    ) / js_date.MS_PER_DAY + 1
    if span > MEAL_RANGE_MAX_DAYS:
        raise ApiError(
            Code.invalid_input,
            f"through must be within {MEAL_RANGE_MAX_DAYS} days of the day "
            f"({first} to {text} is {int(span)} days).",
        )
    _, _, _, hour, minute, second = tz_names.wall_fields(first_ms, tz)
    days = [RangeDay(first, js_iso(first_ms))]
    for step in range(1, int(span)):
        day = shift_date(first, step)
        dy, dm, dd = _date_key(day)
        placed = zoned_wall_clock_to_utc(dy, dm, dd, hour, minute, second, tz)
        days.append(RangeDay(day, js_iso(placed.instant)))
    return days


NO_TIMEZONE_NOTE = (
    "\n\nNote: this account has no timezone set, so today's date is being read in "
    "UTC — set one with set_timezone."
)


def _unset_tz_note(value: str) -> str:
    return (
        f"{js_string(value)} carries no UTC offset and this account has no timezone "
        "set, so it was read as UTC. Set one with set_timezone."
    )


async def resolve_write_timestamp(
    actor: Actor, user_id: str, raw: str | None, *, allow_future: bool = False
) -> tuple[str | None, str]:
    """``(iso, note)`` for a write's ``logged_at``: the ISO instant (``None`` when
    omitted: the writer stamps now), and a note for the tool's text when the
    person has no timezone. ``allow_future`` is the meal writes' (see
    ``resolve_write_logged_at``)."""
    tz = timezone_of(await get_profile(actor, user_id))
    if raw is None:
        return None, NO_TIMEZONE_NOTE if tz is None else ""
    try:
        resolved = resolve_write_logged_at(
            raw, tz or "UTC", clock.now_ms(), allow_future=allow_future
        )
    except LoggedAtError as error:
        if error.used_profile_timezone and tz is None:
            raise ApiError(
                Code.invalid_input, f"{error.detail} {_unset_tz_note(raw)}"
            ) from error
        raise
    note = (
        f"\n\nNote: {_unset_tz_note(raw)} Then re-check this entry."
        if resolved.used_profile_timezone and tz is None
        else ""
    )
    return js_iso(resolved.instant), note


def resolve_date_window(
    date: str | None, start: str | None, end: str | None, today: str
) -> tuple[str, str, bool]:
    """``(start, end, single)`` from ``date`` or ``from``/``to`` (``resolveDateWindow``)."""
    has_date, has_from, has_to = bool(date), bool(start), bool(end)
    if has_date and (has_from or has_to):
        raise ApiError(Code.invalid_input, "Pass date or from/to, not both.")
    if has_from != has_to:
        raise ApiError(Code.invalid_input, "Pass both from and to for a date range.")
    if start and end:
        return start, end, False
    day = date if date is not None else today
    return day, day, True


# ----------------------------------------------------------------- the profile


def timezone_of(profile: Profile | None) -> str | None:
    value = profile.get("timezone") if profile else None
    return str(value) if value is not None else None


def weight_unit_of(profile: Profile | None) -> WeightUnit | None:
    value = profile.get("preferred_weight_unit") if profile else None
    return value if value in WEIGHT_UNITS else None


def widgets_enabled_of(profile: Profile | None) -> bool:
    value = profile.get("widgets_enabled") if profile else None
    return True if value is None else bool(value)


def show_ai_of(profile: Profile | None) -> bool:
    """Whether the person shows the agent icon: off until they turn it on, and off
    for a person with no profile row."""
    return profile is not None and profile.get("show_ai") is True


def alcohol_enabled_of(profile: Profile | None) -> bool:
    value = profile.get("alcohol_tracking_enabled") if profile else None
    return bool(value) if value is not None else False


def drink_unit_of(profile: Profile | None) -> DrinkUnit | None:
    value = profile.get("preferred_drink_unit") if profile else None
    return value if value in DRINK_UNITS else None


def drink_unit_label(unit: DrinkUnit) -> str:
    return "US standard drinks (14 g each)" if unit == "us" else "UK units (7.9 g each)"


async def get_profile(actor: Actor, user_id: str) -> Profile | None:
    """The person's row as the caller sees it, or ``None``."""
    async with run(actor) as tx:
        return await repository.get_profile(tx, user_id)


async def shows_ai(tx: Tx, user_id: str | None) -> bool:
    """Whether this viewer's pages carry the agent icon: their own Show AI switch.
    A viewer with no profile row, and the household's token (no ``user_id``), count as
    off. One statement, in the caller's transaction."""
    if user_id is None or not is_pg_uuid(user_id):
        return False
    return await repository.get_show_ai(tx, user_id) is True


async def user_timezone(actor: Actor, user_id: str) -> str:
    """The zone a person's days are read in: theirs, else UTC."""
    return timezone_of(await get_profile(actor, user_id)) or "UTC"


async def preferred_weight_unit(actor: Actor, user_id: str) -> WeightUnit | None:
    return weight_unit_of(await get_profile(actor, user_id))


async def update_profile(actor: Actor, user_id: str, patch: dict[str, Any]) -> Profile:
    """Save the given settings (a ``None`` value clears one); creates the row.

    Show AI is the one setting only its own person writes: the signed-in person for
    their own profile. Another member, an admin, the household's token and background
    work are refused, whoever the ``user_id`` names."""
    if "show_ai" in patch and not (
        isinstance(actor, UserActor) and actor.user_id == user_id
    ):
        raise ApiError(Code.forbidden, "Only you can change Show AI for yourself.")
    async with run(actor) as tx:
        return await repository.upsert_profile(tx, user_id, patch, js_iso(clock.now()))


async def set_nutrient_hidden(
    actor: Actor, user_id: str, nutrient: str, hidden: bool
) -> Profile:
    """One Nutrients shown switch (Settings > Nutrients): hides or shows
    ``nutrient`` for the person, merged into what is stored."""
    if nutrient not in HIDEABLE_NUTRIENTS:
        raise ApiError(Code.invalid_input, "Choose fiber, sugar or caffeine.")
    async with run(actor) as tx:
        return await repository.set_nutrient_hidden(
            tx, user_id, nutrient, hidden, js_iso(clock.now())
        )


# ---- the texts the tools answer with


def profile_text(profile: Profile | None) -> str:
    tz = timezone_of(profile)
    unit = weight_unit_of(profile)
    saved_drink = drink_unit_of(profile)
    lines = [
        (
            "Timezone: not set (defaulting to UTC). "
            f"{format_clock_line('UTC')} Call set_timezone to configure one so "
            "'today' matches the user's local calendar day."
        )
        if tz is None
        else f"Timezone: {tz}. {format_clock_line(tz)}",
        f"Weight unit: {unit}."
        if unit
        else (
            "Weight unit: not set. Weights display in kg by default, and logging "
            "requires an explicit unit ('kg' or 'lb')."
        ),
        "Widgets: enabled. Supported tools show a visual widget alongside their text."
        if widgets_enabled_of(profile)
        else "Widgets: disabled. Supported tools return text and data only.",
        (
            "Alcohol tracking: enabled, displayed in grams alongside "
            f"{drink_unit_label(saved_drink or 'us')}"
            f"{'' if saved_drink else ' (the default — no preference saved)'}."
        )
        if alcohol_enabled_of(profile)
        else (
            "Alcohol tracking: disabled, so alcohol is hidden from meals, goals and "
            "progress. Alcohol already stored is kept, and anything logged with "
            "alcohol_g while it is off is still stored. The exception is the file "
            "importer, which skips a file's alcohol column while tracking is off and "
            "will not backfill it on a later re-import — so enable tracking before "
            "importing an export whose alcohol the user wants to keep. Enable it with "
            "set_alcohol_tracking."
        ),
    ]
    return "\n".join(lines)


def current_time_text(profile: Profile | None) -> str:
    tz = timezone_of(profile)
    unset = (
        ""
        if tz is not None
        else (
            " No timezone is set for this account, so this is UTC and may not be the "
            "user's actual local time — offer set_timezone."
        )
    )
    return f"{format_clock_line(tz or 'UTC')}{unset}"


def invalid_timezone(tz: str) -> ApiError:
    return ApiError(
        Code.invalid_input,
        f"Invalid timezone: {tz}. Use an IANA identifier like "
        "'America/Los_Angeles' or 'Europe/London'.",
    )


async def set_timezone(actor: Actor, user_id: str, tz: str) -> str:
    if not validate_tz(tz):
        raise invalid_timezone(tz)
    await update_profile(actor, user_id, {"timezone": tz})
    return f"Timezone set to {tz}. Local today is {today_in_tz(tz)}."


async def set_weight_unit(actor: Actor, user_id: str, unit: WeightUnit | None) -> str:
    profile = await update_profile(actor, user_id, {"preferred_weight_unit": unit})
    saved = profile.get("preferred_weight_unit")
    if saved:
        return f"Preferred weight unit set to {saved}."
    return (
        "Preferred weight unit cleared. Logging will require an explicit unit until "
        "you set one, and weights display in kg."
    )


async def set_widget_display(actor: Actor, user_id: str, enabled: bool) -> str:
    profile = await update_profile(actor, user_id, {"widgets_enabled": enabled})
    if profile.get("widgets_enabled"):
        return (
            "Widgets enabled. Supported tools will show a visual widget alongside "
            "their text in new conversations."
        )
    return (
        "Widgets disabled. Supported tools will return text and data only, with no "
        "widget, in new conversations."
    )


async def set_alcohol_tracking(
    actor: Actor, user_id: str, enabled: bool, drink_unit: DrinkUnit | None
) -> str:
    patch: dict[str, Any] = {"alcohol_tracking_enabled": enabled}
    # Left as it is when omitted: switching off and on keeps the unit.
    if drink_unit is not None:
        patch["preferred_drink_unit"] = drink_unit
    profile = await update_profile(actor, user_id, patch)
    unit = drink_unit_of(profile) or "us"
    if profile.get("alcohol_tracking_enabled"):
        return (
            f"Alcohol tracking enabled, shown in grams alongside "
            f"{drink_unit_label(unit)}. It appears in meals, goals and daily progress "
            "from your next tool call — no need to start a new chat."
        )
    return (
        "Alcohol tracking disabled, effective immediately. Alcohol is no longer shown "
        "in meals, goals or progress; anything already logged is kept and reappears "
        "if you turn it back on."
    )


# ---- the web's reads and writes

# Settings that cannot be cleared: a null for one of them is refused.
_REQUIRED = frozenset(
    {
        "timezone",
        "widgets_enabled",
        "alcohol_tracking_enabled",
        "hidden_nutrients",
        "show_ai",
    }
)


def profile_out(user_id: str, profile: Profile | None) -> dict[str, Any]:
    """A person's settings as ``/api/v1`` gives them, defaults filled in."""
    hidden = profile.get("hidden_nutrients") if profile else None
    theme = profile.get("theme") if profile else None
    return {
        "user_id": user_id,
        "timezone": timezone_of(profile),
        "preferred_weight_unit": weight_unit_of(profile),
        "widgets_enabled": widgets_enabled_of(profile),
        "alcohol_tracking_enabled": alcohol_enabled_of(profile),
        "preferred_drink_unit": drink_unit_of(profile),
        "hidden_nutrients": [n for n in HIDEABLE_NUTRIENTS if n in (hidden or [])],
        "theme": theme if theme in THEMES else None,
        "show_ai": show_ai_of(profile),
    }


async def update_settings(actor: Actor, user_id: str, patch: dict[str, Any]) -> Profile:
    """The web's settings write: the same checks the tools make, then one save."""
    for name, value in patch.items():
        if value is None and name in _REQUIRED:
            raise ApiError(Code.invalid_input, f"{name} cannot be cleared.")
    tz = patch.get("timezone")
    if tz is not None and not validate_tz(tz):
        raise invalid_timezone(tz)
    if "hidden_nutrients" in patch:
        patch = {
            **patch,
            "hidden_nutrients": [
                n for n in HIDEABLE_NUTRIENTS if n in patch["hidden_nutrients"]
            ],
        }
    if not patch:
        return await get_profile(actor, user_id) or {}
    return await update_profile(actor, user_id, patch)


async def profile_row(tx: Tx, user_id: str) -> dict[str, Any] | None:
    """The person's profile row, or None, for the export."""
    return await repository.get_profile(tx, user_id)
