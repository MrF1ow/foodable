"""Time zones as the TypeScript server's ``Intl`` reads them.

**The data.** Bun 1.4.4 formats with its bundled ICU 78.3, whose zone data is IANA
tz ``2026a``. The api reads the same release: the ``tzdata`` package pinned at
``2026.1`` in ``pyproject.toml``. Importing this module points ``zoneinfo`` at that
package alone (``reset_tzpath`` to nothing), so the system's zone files, a newer or
older release on a dev machine or in the image, are never read. Every zone the api
uses goes through ``zone()``.

**The names** are ``Intl.DateTimeFormat``'s: every name ICU knows, in any letter case
(the tz names, less ``Factory``, which ICU refuses, plus two aliases ICU keeps after tz
dropped them), and an offset ``±HH``, ``±HHMM`` or ``±HH:MM`` (hours 00-23, minutes
00-59; ECMA-402).

**The wall clock** of an instant, ``wall_fields``, is ``formatToParts`` read back as
numbers: whole seconds (the milliseconds dropped), for any time value a ``Date`` holds,
the year as ICU prints it (unpadded; an era year at or before year 0).
Years outside 100-9900, which ``datetime`` cannot hold whole, are read 400 years
(one Gregorian cycle, 146097 days) nearer, where the zone's rule is the same. A NaN
time value raises what ``Intl`` raises.
"""

import math
import re
import zoneinfo
from datetime import date, datetime, timedelta, timezone, tzinfo
from functools import cache
from zoneinfo import ZoneInfo

import tzdata

from foodable_api.core import js_date
from foodable_api.core.js_text import js_trim

# The tz release of Bun's ICU, and of the tzdata package the api reads.
TZ_VERSION = "2026a"

zoneinfo.reset_tzpath(to=())
ZoneInfo.clear_cache()

if tzdata.IANA_VERSION != TZ_VERSION:  # pragma: no cover - a packaging mistake
    raise RuntimeError(
        f"tzdata {tzdata.IANA_VERSION} is installed; the api reads {TZ_VERSION}, "
        "the release Bun's ICU formats with (pyproject.toml pins it)"
    )

# Names ICU knows that the tz release no longer lists, by the zone they follow.
_ICU_ALIASES = {
    "Canada/East-Saskatchewan": "America/Regina",
    "US/Pacific-New": "America/Los_Angeles",
}
# Names the tz release lists that ICU refuses.
_NOT_IN_ICU = frozenset({"Factory"})

# An offset zone as ``Intl`` takes one (ECMA-402): ``±HH``, ``±HHMM`` or ``±HH:MM``,
# hours 00-23, minutes 00-59; no seconds, no single-digit hour, ASCII signs only.
_OFFSET_ZONE = re.compile(r"([+-])([01]\d|2[0-3])(?::?([0-5]\d))?", re.ASCII)

_CYCLE_S = 146_097 * 86_400
_CYCLE_YEARS = 400


class IntlRangeError(ValueError):
    """``RangeError`` from ``Intl.DateTimeFormat`` (an invalid date)."""


@cache
def _zone_names() -> dict[str, str]:
    """Every name ``Intl`` takes, by its lower-case spelling, to the tz name read."""
    names = {
        name.lower(): name
        for name in zoneinfo.available_timezones()
        if name not in _NOT_IN_ICU
    }
    for alias, target in _ICU_ALIASES.items():
        names[alias.lower()] = target
    return names


def zone(tz: str) -> tzinfo:
    """The zone ``tz`` names; ``ValueError`` when ``Intl`` would refuse it."""
    offset = _OFFSET_ZONE.fullmatch(tz)
    if offset is not None:
        sign, hours, minutes = offset.groups()
        delta = timedelta(hours=int(hours), minutes=int(minutes or 0))
        return timezone(-delta if sign == "-" else delta)
    name = _zone_names().get(tz.lower())
    if name is None:
        raise ValueError(f"Invalid time zone specified: {tz}")
    return ZoneInfo(name)


def validate_tz(tz: str) -> bool:
    """``validateTz``: whether ``new Intl.DateTimeFormat(…, {timeZone: tz})`` takes it."""
    try:
        zone(tz)
    except ValueError:
        return False
    return True


def wall_fields(
    ms: float, tz: str, method: str = "formatToParts"
) -> tuple[int, int, int, int, int, int]:
    """``(year, month, day, hour, minute, second)`` of the wall clock in ``tz`` at
    time value ``ms``; ``method`` names the ``Intl`` call in the NaN error. A time
    value past +-8.64e15 is NaN too, as ``new Date(ms)`` clips it."""
    if math.isnan(js_date.time_clip(ms)):
        raise IntlRangeError(f"date value is not finite in DateTimeFormat {method}()")
    seconds = math.floor(ms / 1000)
    year = js_date.fields(seconds * 1000.0)[0]
    cycles = 0
    if year > 9900:
        cycles = -math.ceil((year - 9900) / _CYCLE_YEARS)
    elif year < 100:
        cycles = math.ceil((100 - year) / _CYCLE_YEARS)
    local = datetime.fromtimestamp(seconds + cycles * _CYCLE_S, zone(tz))
    year = local.year - cycles * _CYCLE_YEARS
    return (
        # The Gregorian calendar's era year, as ICU prints it: year 0 is 1 (BC).
        year if year > 0 else 1 - year,
        local.month,
        local.day,
        local.hour,
        local.minute,
        local.second,
    )


def wall_as_utc(ms: float, tz: str) -> float:
    """``wallAsUtc``: the wall clock at ``ms``, read as if it were UTC."""
    y, mo, d, h, mi, s = wall_fields(ms, tz)
    return js_date.utc(y, mo - 1, d, h, mi, s)


def local_date(ms: float, tz: str, method: str = "format") -> str:
    """``dateInTz``: the local calendar date as ``en-CA`` writes it, ``YYYY-MM-DD``
    with the year unpadded (``897-12-03``)."""
    y, mo, d, *_ = wall_fields(ms, tz, method)
    return f"{y}-{mo:02d}-{d:02d}"


_DATE_PARAM = re.compile(r"^\d{4}-\d{2}-\d{2}$", re.ASCII)


def today_date_param(raw: str | None, today: str) -> str:
    """``parseTodayDateParam``: the day asked for, else ``today`` (no date, not a
    real one, or one outside 1970-2999)."""
    s = js_trim(raw or "")
    if not s or not _DATE_PARAM.match(s):
        return today
    y, m, d = (int(p) for p in s.split("-"))
    if y < 1970 or y > 2999:
        return today
    try:
        date(y, m, d)
    except ValueError:
        return today
    return s
