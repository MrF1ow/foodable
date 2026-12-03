"""JavaScript's ``Date`` arithmetic and parsing, as Bun's JavaScriptCore does them.

A time value is a JavaScript number of milliseconds since the epoch, NaN when it is
invalid. Everything here works on those numbers, never on ``datetime`` (whose years
stop at 1 and 9999, where a ``Date`` runs to +-275760):

* ``utc`` is ``Date.UTC``: years 0-99 are 1900-1999, a month or day past its range
  rolls over, a field is truncated toward zero, and a result past 8.64e15 ms is NaN.
* ``make_date`` is the same without the 0-99 rule (the ISO parser's reading).
* ``fields`` is ``getUTCFullYear()`` and its siblings, ``iso_string`` is
  ``toISOString()`` (``+010000-01-01T…``; ``InvalidDateError`` for NaN).
* ``parse_ms`` is ``Date.parse`` for the forms a tool can send: JavaScriptCore's ISO
  reading (``YYYY[-MM[-DD]]``, ``T`` and a time, ``Z`` or an offset ``±hh:mm`` or
  ``±hhmm``; a date alone, or with ``Z``, is UTC, a date-time without an offset is
  local time; a day up to 31 rolls over; a date with ``Z`` and a year below 100 is
  read as 1950-2049, by the fallback parser; the wall clock is clipped to the time
  range only after its offset), then a few of its fallback forms. It answers
  ``None`` where Bun reads NaN, and also for an odd string Bun still reads that the api
  leaves alone (``12``, ``Sun Nov 01 2026``, a fallback year below 100), so the api never
  has a number where TypeScript has none.

"Local time" is this process's zone (``time.mktime``), as Bun reads it in its own.
"""

import math
import re
import time

from foodable_api.core.js_number import NAN, to_integer_or_infinity

MS_PER_DAY = 86_400_000
MAX_TIME = 8.64e15


class InvalidDateError(ValueError):
    """``RangeError: Invalid Date``: an invalid time value was printed."""

    def __init__(self) -> None:
        super().__init__("Invalid Date")


# ---- the calendar (proleptic Gregorian, any year)


def _days_from_civil(year: int, month: int, day: int) -> int:
    """Days since 1970-01-01 of a calendar date; ``month`` 1-12 (Hinnant)."""
    y = year - (month <= 2)
    era = y // 400
    yoe = y - era * 400
    mp = (month + 9) % 12
    doy = (153 * mp + 2) // 5 + day - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146_097 + doe - 719_468


def _civil_from_days(days: int) -> tuple[int, int, int]:
    """``(year, month 1-12, day)`` of a day number."""
    z = days + 719_468
    era = z // 146_097
    doe = z - era * 146_097
    yoe = (doe - doe // 1460 + doe // 36_524 - doe // 146_096) // 365
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    day = doy - (153 * mp + 2) // 5 + 1
    month = mp + 3 if mp < 10 else mp - 9
    return yoe + era * 400 + (month <= 2), month, day


def time_clip(value: float) -> float:
    """``TimeClip``: NaN past +-8.64e15 ms, else truncated."""
    if not math.isfinite(value) or abs(value) > MAX_TIME:
        return NAN
    return float(math.trunc(value)) + 0.0


def _unclipped(
    year: int, month: int, day: int, h: int, mi: int, s: int, milli: int
) -> float:
    days = _days_from_civil(year + month // 12, month % 12 + 1, 1) + day - 1
    return float(days * MS_PER_DAY + h * 3_600_000 + mi * 60_000 + s * 1000 + milli)


def make_date(
    year: float,
    month: float,
    day: float,
    hours: float = 0,
    minutes: float = 0,
    seconds: float = 0,
    ms: float = 0,
) -> float:
    """``MakeDate(MakeDay(year, month, day), MakeTime(...))``, clipped; ``month``
    counts from 0. No 0-99 rule: ``Date.UTC`` adds it (``utc``)."""
    parts = (year, month, day, hours, minutes, seconds, ms)
    if not all(math.isfinite(p) for p in parts):
        return NAN
    y, m, d, h, mi, s, milli = (int(to_integer_or_infinity(p)) for p in parts)
    whole_year = y + m // 12
    if abs(whole_year) > 400_000:
        # Far past the time range: no need to build the day.
        return NAN
    days = _days_from_civil(whole_year, m % 12 + 1, 1) + d - 1
    return time_clip(
        float(days * MS_PER_DAY + h * 3_600_000 + mi * 60_000 + s * 1000 + milli)
    )


def utc(
    year: float,
    month: float = 0,
    day: float = 1,
    hours: float = 0,
    minutes: float = 0,
    seconds: float = 0,
    ms: float = 0,
) -> float:
    """``Date.UTC(year, month, ...)``: ``month`` counts from 0, years 0-99 are 19xx."""
    if not math.isnan(year):
        whole = to_integer_or_infinity(year)
        if 0 <= whole <= 99:
            year = 1900 + whole
    return make_date(year, month, day, hours, minutes, seconds, ms)


def fields(value: float) -> tuple[int, int, int, int, int, int, int]:
    """``(year, month 1-12, day, hour, minute, second, ms)`` of a valid time value."""
    if math.isnan(value):
        raise InvalidDateError
    whole = int(value)
    days, rest = divmod(whole, MS_PER_DAY)
    year, month, day = _civil_from_days(days)
    hour, rest = divmod(rest, 3_600_000)
    minute, rest = divmod(rest, 60_000)
    second, milli = divmod(rest, 1000)
    return year, month, day, hour, minute, second, milli


def iso_string(value: float) -> str:
    """``new Date(value).toISOString()``."""
    year, month, day, hour, minute, second, milli = fields(value)
    if 0 <= year <= 9999:
        y = f"{year:04d}"
    else:
        y = f"{'-' if year < 0 else '+'}{abs(year):06d}"
    return (
        f"{y}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}.{milli:03d}Z"
    )


# ---- Date.parse

# The ISO form (ECMAScript's date-time string format, as JavaScriptCore takes it).
_ISO_DATE = re.compile(
    r"(?P<year>\d{4}|[+-]\d{6})(?:-(?P<month>\d{2})(?:-(?P<day>\d{2}))?)?"
    r"(?:(?P<dz>[Zz])|[Tt](?P<hour>\d{2}):(?P<minute>\d{2})"
    r"(?::(?P<second>\d{2})(?:\.(?P<fraction>\d+))?)?"
    r"(?P<zone>[Zz]|[+-]\d{2}:?\d{2})?)?",
    re.ASCII,
)
# A date and a time with one space between them ("2026-11-30 00:00"), which
# JavaScriptCore reads with its fallback parser: local time without an offset, UTC with
# ``Z`` or an offset (``±hhmm`` or ``±hh:mm``, right after the time), and any ASCII
# space, tab, line feed, form feed or return around it. Bun reads more around it (other
# separators and offsets, one-digit fields, Unicode spaces); the api leaves those None.
_SPACED_DATE_TIME = re.compile(
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2}) "
    r"(?P<hour>\d{2}):(?P<minute>\d{2})"
    r"(?::(?P<second>\d{2})(?:\.(?P<fraction>\d+))?)?"
    r"(?P<zone>[Zz]|[+-]\d{2}:?\d{2})?",
    re.ASCII,
)
_SPACED_PADDING = " \t\n\f\r"
# Then a few of its fallback forms, all local midnight: 2026/11/01, 11/01/2026,
# Nov 1, 2026 and 1 Nov 2026, with a month's name or the start of one.
_NUMERIC_YMD = re.compile(
    r"(?P<year>\d{4})[/-](?P<month>\d{1,2})[/-](?P<day>\d{1,2})", re.ASCII
)
_NUMERIC_MDY = re.compile(
    r"(?P<month>\d{1,2})/(?P<day>\d{1,2})/(?P<year>\d{4})", re.ASCII
)
# The separators between a month's name, the day and the year, as Bun 1.4.4 reads
# them (probed over every space-like code point): after a digit, the JS whitespace
# set less U+0085, U+180E, U+2028 and U+2029; after a month's name, those four too.
# Bun's fallback parser skips still more after a name (even "Jan#5, 2024"); the api
# leaves those None, a narrowing.
_JSC_SPACE = "[\t\n\v\f\r\x1c-\x1f \u00a0\u1680\u2000-\u200a\u202f\u205f\u3000\ufeff]"
_JSC_SPACE_AFTER_NAME = "[\t\n\v\f\r\x1c-\x1f \x85\u00a0\u1680\u180e\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"
_NAMED_MDY = re.compile(
    rf"(?P<name>[A-Za-z]{{3,}})\.?{_JSC_SPACE_AFTER_NAME}+(?P<day>\d{{1,2}})"
    rf"(?:,{_JSC_SPACE}*|{_JSC_SPACE}+)(?P<year>\d{{4}})",
    re.ASCII,
)
_NAMED_DMY = re.compile(
    rf"(?P<day>\d{{1,2}}){_JSC_SPACE}+(?P<name>[A-Za-z]{{3,}})\.?,?{_JSC_SPACE_AFTER_NAME}+"
    r"(?P<year>\d{4})",
    re.ASCII,
)
_MONTH_NAMES = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "sept",
    "october",
    "november",
    "december",
)
_MONTHS = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)


def local_ms(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, sec: int = 0
) -> int | None:
    """A wall clock read in this process's zone; ``None`` where ``mktime`` cannot."""
    try:
        seconds = time.mktime((year, month, day, hour, minute, sec, 0, 0, -1))
    except OverflowError, ValueError:
        return None
    return math.floor(seconds) * 1000


def _whole(value: float) -> int | None:
    return None if math.isnan(value) else int(value)


def _parse_iso(found: re.Match[str]) -> int | None:
    year_text = found["year"]
    if year_text == "-000000":
        return None
    year = int(year_text)
    month = int(found["month"] or 1)
    day = int(found["day"] or 1)
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    if found["hour"] is None:
        if found.groupdict().get("dz") and 0 <= year < 100:
            # A date with a zone but no time is JavaScriptCore's fallback reading,
            # which takes a year below 100 as 2000-2049 or 1950-1999.
            year += 2000 if year < 50 else 1900
        return _whole(make_date(year, month - 1, day))
    hour, minute = int(found["hour"]), int(found["minute"])
    second = int(found["second"] or 0)
    millis = int((found["fraction"] or "0")[:3].ljust(3, "0"))
    if minute > 59 or second > 59 or hour > 24:
        return None
    if hour == 24 and (minute or second or millis):
        return None
    zone = found["zone"]
    if zone is None:
        if not 1 <= year <= 9999:
            # mktime's years; Bun's local reading of others is left alone.
            return None
        day_ms = make_date(year, month - 1, day)
        if math.isnan(day_ms):
            return None
        y, mo, d, *_ = fields(day_ms)
        local = local_ms(y, mo, d, hour, minute, second)
        return None if local is None else local + millis
    if zone in ("Z", "z"):
        return _whole(make_date(year, month - 1, day, hour, minute, second, millis))
    # The wall clock is clipped only once the offset is applied.
    wall = _unclipped(year, month - 1, day, hour, minute, second, millis)
    zone_hour, zone_minute = int(zone[1:3]), int(zone[-2:])
    if zone_hour > 23 or zone_minute > 59:
        return None
    offset = (zone_hour * 60 + zone_minute) * 60_000
    return _whole(time_clip(wall - offset if zone[0] == "+" else wall + offset))


def _parse_fallback(value: str) -> int | None:
    for form in (_NUMERIC_YMD, _NUMERIC_MDY, _NAMED_MDY, _NAMED_DMY):
        found = form.fullmatch(value)
        if found is None:
            continue
        if found["year"].startswith("0"):
            # JavaScriptCore reads years below 100 as 19xx or 20xx: left alone.
            return None
        groups = found.groupdict()
        if "name" in groups:
            name = groups["name"].lower()
            # Bun takes any word that starts with a month's three letters ("Novx");
            # the api only a month's name or the start of one.
            if not any(full.startswith(name) for full in _MONTH_NAMES):
                return None
            month = _MONTHS.index(name[:3]) + 1
        else:
            month = int(found["month"])
        day = int(found["day"])
        if not (1 <= month <= 12 and 1 <= day <= 31):
            return None
        day_ms = make_date(int(found["year"]), month - 1, day)
        if math.isnan(day_ms):
            return None
        y, mo, d, *_ = fields(day_ms)
        return local_ms(y, mo, d)
    return None


def parse_ms(value: str) -> int | None:
    """``Date.parse(value)`` in ms, or ``None`` (see the module's docstring)."""
    iso = _ISO_DATE.fullmatch(value)
    if iso:
        return _parse_iso(iso)
    spaced = _SPACED_DATE_TIME.fullmatch(value.strip(_SPACED_PADDING))
    if spaced:
        # A year with a leading zero: JavaScriptCore reads one below 100 as 19xx or
        # 20xx, so all of them are left alone.
        return None if spaced["year"].startswith("0") else _parse_iso(spaced)
    return _parse_fallback(value)


def parse(value: str) -> float:
    """``Date.parse(value)``: NaN for ``None`` (see ``parse_ms``)."""
    found = parse_ms(value)
    return NAN if found is None else float(found)
