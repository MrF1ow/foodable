"""The P2 recorder's normalization, ported: what a replay is compared in.

A port of ``apps/server/tests/parity/normalize.ts`` and the parts of ``goldens.ts`` a
replay needs (``normalizeRows``, ``sortRows``, ``normalizeCall``). Only ids and clock
values are rewritten, exactly as the recorder rewrote them, so a golden and a replay of
the same answer are equal and a real difference never is:

* an id a recorded call minted becomes ``{{id:<call>/<n>}}`` (``core/ids.new_id``'s
  uuid5 of ``"<index>#<n>"``) or ``{{id:<call>/db<k>}}`` (the ``clock.sql`` default's
  md5 of ``"<index>#<k>"``), named by the minting call's stable id (``MintedIds``);
  any other id the seed does not hold becomes ``{{id:N}}``, N by first sight;
* an ISO timestamp becomes ``{{ts:±Nd HH:MM:SS|<form>}}``;
* a date becomes ``{{date:±N}}``, a month and day ``{{md:±N|<form>}}``;
* a content hash in an ``auto:``/``import:`` key stays as it is in a call
  (``raw_digests``: the recording ran at the replay's frozen instant) and becomes
  ``{{digest}}`` in the masks rows are sorted by; the HMAC of an export link becomes
  ``{{hmac}}``. A mask writes an id ``{{id}}`` unless a recorded call minted it,
  so rows that differ only in minted ids sort one way.

The arithmetic is JavaScript's: ``Date.parse`` and ``Date.UTC`` are ``core/js_date``
(a day up to 31 rolls over, an offset past 23:59 is NaN, a NaN day count is written
``-NaN``), the household's wall clock is ``core/tz`` (the tz release Bun's ICU reads),
and strings sort by UTF-16 code units as JavaScript's ``<`` sorts them. The regular
expressions are JavaScript's: ``re.ASCII`` keeps ``\\d`` and ``\\b`` to the ASCII
meaning they have there. ``js_json`` is ``JSON.stringify`` without spaces (a whole
float is written as an integer), which ``sortRows`` sorts rows by.
"""

import hashlib
import json
import math
import re
import uuid
from collections.abc import Sequence
from typing import Any, cast

from foodable_api.core import js_date
from foodable_api.core import tz as tz_names
from foodable_api.core.ids import PARITY_ID_NAMESPACE
from foodable_api.core.js_number import math_round, number_to_string

HOUSEHOLD_TZ = "America/New_York"

_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII
)
SEED_PREFIX = "00000000-0000-4000-8000-"
_TIMESTAMP = re.compile(
    r"(\d{4}-\d{2}-\d{2})([T ])(\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(Z|[+-]\d{2}(?::?\d{2})?)",
    re.ASCII,
)
_CLOCK = re.compile(r"^\d{2}:\d{2}(:\d{2})?(?:\.(\d+))?\Z", re.ASCII)
_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b", re.ASCII)
_MONTHS = (
    "Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|"
    "Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
)
_MONTH_NAMES = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
]
_FULL_MONTH_NAMES = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]
_MONTH_DAY = re.compile(rf"\b({_MONTHS}) (\d{{1,2}})\b", re.ASCII)
_DAY_MONTH = re.compile(rf"\b(\d{{1,2}}) ({_MONTHS})\b", re.ASCII)
_EXPORT_LINK = re.compile(
    r"\be1\.([0-9a-f-]{36})\.(\d{9,11})\.[0-9a-f]{64}\b", re.ASCII
)
_CONTENT_KEY = re.compile(r"\b(auto|import):[0-9a-f]{64}", re.ASCII)
# Dates written in the app's source as examples in a message: text, not clock values.
_SOURCE_TEXT = (
    "A plan date must be a day like 2026-11-12.",
    'with an offset such as "2026-01-05T08:30:00+02:00".',
)
_KEPT = re.compile("\u0000(\\d+)\u0000")

_DAY_MS = 86_400_000


def js_order(text: str) -> bytes:
    """A sort key that orders strings as JavaScript's ``<`` does: by UTF-16 code
    unit, so a character past U+FFFF sorts before U+E000-U+FFFF, not after."""
    return text.encode("utf-16-be", "surrogatepass")


def js_iso_ms(text: str) -> int:
    """``Date.parse`` of an ISO instant, in epoch milliseconds."""
    found = js_date.parse_ms(text)
    if found is None:
        raise ValueError(f"not an instant: {text}")
    return found


def local_date(ms: float) -> str:
    """``localDate``: ``YYYY-MM-DD`` of an instant in the household's zone."""
    return tz_names.local_date(ms, HOUSEHOLD_TZ, "formatToParts")


def _utc_day_ms(day: str) -> float:
    """``Date.parse(`${day}T00:00:00Z`)``: NaN when it reads none."""
    return js_date.parse(f"{day}T00:00:00Z")


def _signed(n: float, unit: str) -> str:
    """``${n >= 0 ? "+" : "-"}${Math.abs(n)}``: NaN is ``-NaN``."""
    return f"{'+' if n >= 0 else '-'}{number_to_string(abs(n))}{unit}"


# How many ids a call is searched for at first, and at most (each search doubles it).
_MINTED_START = 8
_MINTED_CAP = 4096
_NAMESPACE = uuid.UUID(PARITY_ID_NAMESPACE)


def _md5_id(name: str) -> str:
    h = hashlib.md5(name.encode(), usedforsecurity=False).hexdigest()
    v = f"{h[:12]}0{h[13:]}"
    return f"{v[:8]}-{v[8:12]}-{v[12:16]}-{v[16:20]}-{v[20:]}"


class MintedIds:
    """``mintedIds``: which recorded call minted an id. ``call_ids[i]`` is the stable
    id (``<tool>#<k>``) of the call at index i of ``calls.ts``. An id's version says
    which seam made it: 5 is ``new_id`` (n from 0), 0 the SQL default (k from 1)."""

    def __init__(self, call_ids: Sequence[str]) -> None:
        self._calls = list(call_ids)
        self._depth = {"5": 0, "0": 0}
        self._found: dict[str, dict[str, tuple[int, str]]] = {"5": {}, "0": {}}

    def _grow(self, version: str, to: int) -> None:
        found = self._found[version]
        for i, call in enumerate(self._calls):
            for n in range(self._depth[version], to):
                if version == "5":
                    found[str(uuid.uuid5(_NAMESPACE, f"{i}#{n}"))] = (i, f"{call}/{n}")
                else:
                    found[_md5_id(f"{i}#{n + 1}")] = (i, f"{call}/db{n + 1}")
        self._depth[version] = to

    def label(self, found: str, up_to: int) -> str | None:
        version = found[14]
        if version not in self._found:
            return None
        if self._depth[version] == 0:
            self._grow(version, _MINTED_START)
        hit = self._found[version].get(found)
        while hit is None and self._depth[version] < _MINTED_CAP:
            self._grow(version, self._depth[version] * 2)
            hit = self._found[version].get(found)
        return hit[1] if hit is not None and hit[0] <= up_to else None


class Normalizer:
    """One run of ``makeNormalizer``."""

    def __init__(
        self,
        instant: str,
        number_ids: bool = True,
        *,
        minted: MintedIds | None = None,
        up_to: int = 0,
        raw_digests: bool = False,
    ) -> None:
        self.instant = instant
        self.number_ids = number_ids
        self.minted = minted
        self.up_to = up_to
        self.raw_digests = raw_digests
        self.ids: dict[str, int] = {}
        self._base_date = local_date(js_iso_ms(instant))
        self._base_day = _utc_day_ms(self._base_date)

    # -- the clock ---------------------------------------------------------------

    def _local_offset_minutes(self, at: float) -> float:
        whole = math.floor(at / 1000) * 1000
        wall = tz_names.wall_as_utc(whole, HOUSEHOLD_TZ)
        return math_round((wall - whole) / 60_000)

    def _zone_form(self, zone: str, at: float) -> str:
        if zone == "Z":
            return "Z"
        style = "hh" if len(zone) == 3 else "hh:mm" if ":" in zone else "hhmm"
        digits = zone[1:].replace(":", "")
        minutes = (-1 if zone[0] == "-" else 1) * (
            int(digits[:2]) * 60 + int(digits[2:] or "0")
        )
        if minutes != 0 and minutes == self._local_offset_minutes(at):
            return f"[local {style}]"
        return zone

    def _stamp(self, at: float, form: str | None = None) -> str:
        local = local_date(at)
        days = math_round((_utc_day_ms(local) - self._base_day) / _DAY_MS)
        _, _, _, hour, minute, second = tz_names.wall_fields(at, HOUSEHOLD_TZ, "format")
        clock = f"{hour:02d}:{minute:02d}:{second:02d}"
        ms = int(at) % 1000
        fraction = f".{ms:03d}" if ms else ""
        return f"{{{{ts:{_signed(days, 'd')} {clock}{fraction}{f'|{form}' if form else ''}}}}}"

    def _month_day_offset(self, month: str, day: int) -> float:
        m = _MONTH_NAMES.index(month[:3])
        year = int(self._base_date[:4])
        best = math.inf
        for y in (year - 1, year, year + 1):
            at = js_date.utc(y, m, day)
            off = math_round((at - self._base_day) / _DAY_MS)
            if abs(off) < abs(best):
                best = off
        return best

    # -- rewriting ---------------------------------------------------------------

    def _timestamp(self, found: re.Match[str]) -> str:
        day, sep, time, zone = found.groups()
        clock = f"{time}:00" if len(time) == 5 else time
        if zone == "Z":
            zoned = "Z"
        elif len(zone) == 3:
            zoned = f"{zone}:00"
        elif len(zone) == 5:
            zoned = f"{zone[:3]}:{zone[3:]}"
        else:
            zoned = zone
        at = js_date.parse(f"{day}T{clock}{zoned}")
        if math.isnan(at):
            return found.group(0)
        parts = _CLOCK.match(time)
        assert parts is not None
        seconds, fraction = parts.groups()
        form = (
            f"YYYY-MM-DD{sep}HH:MM{':SS' if seconds else ''}"
            f"{'.' + 'f' * len(fraction) if fraction else ''}"
            f"{self._zone_form(zone, at)}"
        )
        return self._stamp(at, form)

    def text(self, raw: str) -> str:
        kept: list[str] = []
        out = raw
        for phrase in _SOURCE_TEXT:
            if phrase in out:
                out = out.replace(phrase, f"\u0000{len(kept)}\u0000")
                kept.append(phrase)
        if not self.raw_digests:
            out = _CONTENT_KEY.sub(lambda m: f"{m.group(1)}:{{{{digest}}}}", out)
        out = _EXPORT_LINK.sub(
            lambda m: (
                f"e1.{m.group(1)}.{self._stamp(int(m.group(2)) * 1000)}.{{{{hmac}}}}"
            ),
            out,
        )
        out = _TIMESTAMP.sub(self._timestamp, out)
        out = _MONTH_DAY.sub(
            lambda m: (
                f"{{{{md:{_signed(self._month_day_offset(m.group(1), int(m.group(2))), '')}"
                f"|{_month_form(m.group(1))} {_day_form(m.group(2))}}}}}"
            ),
            out,
        )
        out = _DAY_MONTH.sub(
            lambda m: (
                f"{{{{md:{_signed(self._month_day_offset(m.group(2), int(m.group(1))), '')}"
                f"|{_day_form(m.group(1))} {_month_form(m.group(2))}}}}}"
            ),
            out,
        )
        out = _DATE.sub(self._date, out)
        out = _UUID.sub(self._id, out)
        return _KEPT.sub(lambda m: kept[int(m.group(1))], out)

    def _date(self, found: re.Match[str]) -> str:
        at = _utc_day_ms(found.group(1))
        if math.isnan(at):
            return found.group(0)
        return (
            f"{{{{date:{_signed(math_round((at - self._base_day) / _DAY_MS), '')}}}}}"
        )

    def _id(self, found: re.Match[str]) -> str:
        value = found.group(0)
        if value.startswith(SEED_PREFIX):
            return value
        if self.minted is not None:
            label = self.minted.label(value, self.up_to)
            if label is not None:
                return f"{{{{id:{label}}}}}"
        if not self.number_ids:
            return "{{id}}"
        n = self.ids.get(value)
        if n is None:
            n = len(self.ids) + 1
            self.ids[value] = n
        return f"{{{{id:{n}}}}}"

    def value(self, raw: Any) -> Any:
        if isinstance(raw, str):
            return self.text(raw)
        if isinstance(raw, list):
            return [self.value(v) for v in cast(list[Any], raw)]
        if isinstance(raw, dict):
            items = sorted(
                cast(dict[str, Any], raw).items(), key=lambda kv: js_order(kv[0])
            )
            return {self.text(k): self.value(v) for k, v in items}
        return raw


def _month_form(word: str) -> str:
    m = _MONTH_NAMES.index(word[:3])
    if len(word) == 3:
        return "Mon"
    return "Month" if word == _FULL_MONTH_NAMES[m] else word


def _day_form(day: str) -> str:
    return "DD" if len(day) == 2 and day.startswith("0") else "D"


def make_normalizer(
    instant: str,
    *,
    number_ids: bool = True,
    minted: MintedIds | None = None,
    up_to: int = 0,
    raw_digests: bool = False,
) -> Normalizer:
    return Normalizer(
        instant, number_ids, minted=minted, up_to=up_to, raw_digests=raw_digests
    )


# -- JSON.stringify -------------------------------------------------------------

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def js_number(value: float) -> str:
    """A number as ``JSON.stringify`` writes it: ``String(n)``, ``null`` when it is
    not finite."""
    if isinstance(value, bool):
        raise TypeError("not a number")
    as_double = float(value) if isinstance(value, int) else value
    if not math.isfinite(as_double):
        return "null"
    return number_to_string(as_double)


def _js_string(text: str) -> str:
    """A string as ``JSON.stringify`` writes it (a lone surrogate escaped)."""
    return _LONE_SURROGATE.sub(
        lambda m: f"\\u{ord(m.group(0)):04x}", json.dumps(text, ensure_ascii=False)
    )


def js_json(value: Any) -> str:
    """``JSON.stringify(value)``: no spaces, keys in their own order."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int | float):
        return js_number(value)
    if isinstance(value, str):
        return _js_string(value)
    if isinstance(value, list):
        return "[" + ",".join(js_json(v) for v in cast(list[Any], value)) + "]"
    if isinstance(value, dict):
        items = cast(dict[str, Any], value).items()
        return "{" + ",".join(f"{_js_string(k)}:{js_json(v)}" for k, v in items) + "}"
    raise TypeError(f"not JSON: {type(value).__name__}")


def sort_keys(value: Any) -> Any:
    if isinstance(value, list):
        return [sort_keys(v) for v in cast(list[Any], value)]
    if isinstance(value, dict):
        items = sorted(
            cast(dict[str, Any], value).items(), key=lambda kv: js_order(kv[0])
        )
        return {k: sort_keys(v) for k, v in items}
    return value


def _sort_rows(
    instant: str, rows: list[Any], minted: MintedIds | None, up_to: int
) -> list[Any]:
    """``sortRows``: by the masked row, a minted id labelled as the golden labels it."""
    mask = make_normalizer(instant, number_ids=False, minted=minted, up_to=up_to)
    keyed = [(js_order(js_json(sort_keys(mask.value(r)))), r) for r in rows]
    keyed.sort(key=lambda pair: pair[0])
    return [r for _, r in keyed]


def zip_entries(archive: bytes) -> list[dict[str, str]]:
    """``zipEntries``: the entries of a store-only ZIP, name and text."""
    out: list[dict[str, str]] = []
    at = 0
    while (
        at + 30 <= len(archive)
        and int.from_bytes(archive[at : at + 4], "little") == 0x04034B50
    ):
        size = int.from_bytes(archive[at + 18 : at + 22], "little")
        name_length = int.from_bytes(archive[at + 26 : at + 28], "little")
        extra_length = int.from_bytes(archive[at + 28 : at + 30], "little")
        start = at + 30 + name_length + extra_length
        out.append(
            {
                "name": archive[at + 30 : at + 30 + name_length].decode(
                    "utf-8", "replace"
                ),
                "text": archive[start : start + size].decode("utf-8", "replace"),
            }
        )
        at = start + size
    return out


def _unpack_archives(diff: dict[str, list[Any]]) -> dict[str, list[Any]]:
    """``unpackArchives``: a stored archive as its files (inserted and deleted)."""

    def unpack(rows: list[Any]) -> list[Any]:
        out: list[Any] = []
        for row in rows:
            rest = {
                k: v for k, v in cast(dict[str, Any], row).items() if k != "archive_hex"
            }
            rest["files"] = zip_entries(bytes.fromhex(str(row.get("archive_hex"))))
            out.append(rest)
        return out

    return {
        op: unpack(rows) if op in ("inserted", "deleted") else rows
        for op, rows in diff.items()
    }


def normalize_rows(
    changed: dict[str, dict[str, list[Any]]], n: Normalizer, instant: str
) -> dict[str, Any]:
    """``normalizeRows``: each table's rows sorted by content, then normalized by ``n``;
    ``export_archives`` rows unpacked into their files first."""
    rows: dict[str, Any] = {}
    for table, raw in changed.items():
        diff = _unpack_archives(raw) if table == "export_archives" else raw
        out: dict[str, Any] = {}
        for op in ("inserted", "updated", "deleted"):
            if op in diff:
                out[op] = _sort_rows(instant, diff[op], n.minted, n.up_to)
        rows[table] = out
    return cast(dict[str, Any], n.value(rows))


def stable_call_ids(tools: Sequence[str]) -> list[str]:
    """``stableCallIds``: ``<tool>#<k>``, the k-th call of the tool, by index."""
    seen: dict[str, int] = {}
    out: list[str] = []
    for tool in tools:
        seen[tool] = seen.get(tool, 0) + 1
        out.append(f"{tool}#{seen[tool]}")
    return out


def normalize_call(
    instant: str,
    args: Any,
    outcome: Any,
    changed: dict[str, dict[str, list[Any]]],
    *,
    minted: MintedIds,
    index: int,
) -> tuple[Any, Any, dict[str, Any]]:
    """One call, as ``normalizeCall``: an id an earlier call (or this one) minted is
    named by that call, any other numbered over args, outcome, then rows; derived
    keys keep their digests."""
    n = make_normalizer(instant, minted=minted, up_to=index, raw_digests=True)
    return n.value(args), n.value(outcome), normalize_rows(changed, n, instant)
