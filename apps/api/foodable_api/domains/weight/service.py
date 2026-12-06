"""Logging, reading, changing and deleting weigh-ins (``db/nutrition.ts``,
``domain/units.ts``, ``weight-write.ts``, ``mcp/tools/weight.ts``).

Weight is stored as whole grams and shown in the person's unit, rounded to one
decimal. A write takes the unit it is given, else the person's preference, and
never guesses one; a weight outside 20-500 kg is refused as a typo.
"""

import math
import re
from dataclasses import dataclass
from typing import Any

from fastmcp.tools.base import ToolResult
from psycopg import errors as pg_errors

from foodable_api.core import clock
from foodable_api.core.actor import Actor
from foodable_api.core.db import DatabaseError, Tx, decode_cursor, encode_cursor, run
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
from foodable_api.core.js_number import math_round, number_to_string
from foodable_api.core.notify import Notify
from foodable_api.domains.profile import service as profile
from foodable_api.domains.profile.service import WeightUnit
from foodable_api.domains.water.service import derive_idempotency_key
from foodable_api.domains.weight import repository

type Entry = dict[str, Any]

GRAMS_PER_KG = 1000
GRAMS_PER_LB = 453.59237
MIN_PLAUSIBLE_WEIGHT_G = 20_000
MAX_PLAUSIBLE_WEIGHT_G = 500_000

NO_UNIT = (
    "No weight unit given and no preference set. Pass unit ('kg' or 'lb'), "
    "or set a default first with set_weight_unit."
)
ENTRY_NOT_FOUND = "Failed to update weight: entry not found"


# ---- units (domain/units.ts)


# JavaScript's arithmetic: a weight is a double, so 1e308 kg is Infinity grams and
# prints as "Infinity kg", and 1e21 prints as "1e+21".


def to_grams(value: float, unit: WeightUnit) -> float:
    """``toGrams``: a value that is not finite is refused; its grams may still
    overflow to Infinity, which ``assert_plausible`` refuses."""
    if not math.isfinite(value):
        raise ApiError(
            Code.invalid_input, f"Invalid weight value: {number_to_string(value)}"
        )
    return math_round(value * (GRAMS_PER_KG if unit == "kg" else GRAMS_PER_LB))


def from_grams(grams: float, unit: WeightUnit) -> float:
    value = grams / (GRAMS_PER_KG if unit == "kg" else GRAMS_PER_LB)
    return math_round(value * 10) / 10


def format_weight(grams: float, unit: WeightUnit) -> str:
    return f"{number_to_string(from_grams(grams, unit))} {unit}"


def is_plausible_grams(grams: float) -> bool:
    return MIN_PLAUSIBLE_WEIGHT_G <= grams <= MAX_PLAUSIBLE_WEIGHT_G


def pick_write_unit(
    explicit: WeightUnit | None, preference: WeightUnit | None
) -> WeightUnit:
    unit = explicit or preference
    if unit is None:
        raise ApiError(Code.invalid_input, NO_UNIT)
    return unit


def assert_plausible(grams: float, unit: WeightUnit) -> int:
    """``grams`` as the whole grams a row stores, or the refusal of a typo."""
    if is_plausible_grams(grams):
        return int(grams)
    other: WeightUnit = "lb" if unit == "kg" else "kg"
    as_other = to_grams(from_grams(grams, unit), other)
    hint = (
        f" If you meant {number_to_string(from_grams(grams, unit))} {other}, "
        f"pass unit: '{other}'."
        if is_plausible_grams(as_other)
        else ""
    )
    raise ApiError(
        Code.invalid_input,
        f"{format_weight(grams, unit)} is outside the plausible body-weight range "
        f"(20\u2013500 kg / 44\u20131102 lb). Double-check the number and unit.{hint}",
    )


async def write_unit(
    actor: Actor, user_id: str, explicit: WeightUnit | None
) -> WeightUnit:
    """The unit a write's number is in: the given one, else the preference."""
    if explicit is not None:
        return explicit
    return pick_write_unit(None, await profile.preferred_weight_unit(actor, user_id))


async def display_unit(actor: Actor, user_id: str) -> WeightUnit:
    return await profile.preferred_weight_unit(actor, user_id) or "kg"


# ---- notes (normalize.ts)

_UNICODE_CODEPOINT = re.compile(r"\\u\{([0-9a-fA-F]+)\}")
_UNICODE_UNIT = re.compile(r"\\u([0-9a-fA-F]{4})")
_HEX_BYTE = re.compile(r"\\x([0-9a-fA-F]{2})")


def _codepoint(match: re.Match[str]) -> str:
    code = int(match.group(1), 16)
    return match.group(0) if code > 0x10FFFF else chr(code)


def _utf16(text: str) -> str:
    """Join UTF-16 surrogate pairs that ``\\uXXXX`` decoding left apart."""
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def decode_escape_sequences(text: str) -> str:
    """``decodeEscapeSequences``: literal ``\\u{…}``, ``\\uXXXX`` and ``\\xXX``
    become the characters they name; text without a backslash is untouched."""
    if "\\" not in text:
        return text
    text = _UNICODE_CODEPOINT.sub(_codepoint, text)
    text = _UNICODE_UNIT.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = _HEX_BYTE.sub(lambda m: chr(int(m.group(1), 16)), text)
    return _utf16(text)


# ---- the log


@dataclass(frozen=True, slots=True)
class Logged:
    entry: Entry
    deduplicated: bool


async def insert_weight(
    actor: Actor,
    user_id: str,
    weight_g: int,
    logged_at: str | None,
    notes: str | None,
    idempotency_key: str | None,
) -> Logged:
    stamped = logged_at if logged_at is not None else profile.js_iso(clock.now())
    key = idempotency_key or derive_idempotency_key([user_id, weight_g, notes, stamped])
    async with run(actor) as tx:
        existing = await repository.by_key(tx, user_id, key)
        if existing is not None:
            return Logged(existing, True)
        row = {
            "id": new_id(),
            "user_id": user_id,
            "weight_g": weight_g,
            "logged_at": stamped,
            "notes": notes,
            "idempotency_key": key,
        }
        try:
            async with tx.connection.transaction():
                return Logged(await repository.insert(tx, row), False)
        except DatabaseError as error:
            # A concurrent write with the same key won the unique index: answer
            # with its entry, as insertWeight does.
            if not isinstance(error.__cause__, pg_errors.UniqueViolation):
                raise
            raced = await repository.by_key(
                tx, user_id, key, "resolve idempotent weight"
            )
            if raced is None:
                raise
            return Logged(raced, True)


async def entries_between(
    actor: Actor, user_id: str, start: str, end: str, tz: str
) -> list[Entry]:
    """Entries from the start of local day ``start`` to the end of ``end``."""
    lower = profile.js_iso(profile.zoned_day_start_utc(start, tz))
    upper = profile.js_iso(profile.zoned_next_day_start_utc(end, tz))
    async with run(actor) as tx:
        return await repository.in_window(tx, user_id, lower, upper)


@dataclass(frozen=True, slots=True)
class Page:
    """One page of a range (``/api/v1/weight/entries``): ``next_cursor`` is set when
    more entries follow."""

    entries: list[Entry]
    next_cursor: str | None


async def entries_page(
    actor: Actor,
    user_id: str,
    start: str,
    end: str,
    tz: str,
    *,
    limit: int,
    cursor: str | None,
) -> Page:
    """Entries of local days ``start`` to ``end``, ``limit`` at a time; a cursor
    that is not one this api gave is refused."""
    try:
        after = decode_cursor(cursor) if cursor is not None else None
    except ValueError as error:
        raise ApiError(Code.invalid_input, "That cursor is not valid.") from error
    lower = profile.js_iso(profile.zoned_day_start_utc(start, tz))
    upper = profile.js_iso(profile.zoned_next_day_start_utc(end, tz))
    async with run(actor) as tx:
        found = await repository.page_in_window(
            tx, user_id, lower, upper, after, limit + 1
        )
        more = len(found) > limit
        entries = found[:limit]
        last = entries[-1] if more else None
        return Page(
            entries=entries,
            next_cursor=(
                encode_cursor(str(last["logged_at"]), str(last["id"]))
                if last is not None
                else None
            ),
        )


async def update_weight(
    actor: Actor, user_id: str, entry_id: str, patch: dict[str, Any]
) -> Entry:
    """Set ``weight_g``, ``logged_at`` and ``notes`` where given; refused when the
    person has no entry with the id."""
    if "notes" in patch and patch["notes"] is not None:
        patch = {**patch, "notes": decode_escape_sequences(patch["notes"])}
    async with run(actor) as tx:
        found = (
            await repository.update(tx, user_id, entry_id, patch)
            if patch
            else await repository.by_id(tx, user_id, entry_id)
        )
    if found is None:
        raise ApiError(Code.not_found, ENTRY_NOT_FOUND)
    return found


async def delete_weight(actor: Actor, user_id: str, entry_id: str) -> bool:
    async with run(actor) as tx:
        return await repository.delete(tx, user_id, entry_id)


# ---- what the agent reads


def entry_line(e: Entry, unit: WeightUnit) -> str:
    """``formatWeightEntry``."""
    notes = f" ({e['notes']})" if e.get("notes") else ""
    return (
        f"- {format_weight(e['weight_g'], unit)} at {e['logged_at']}{notes}"
        f" [id: {e['id']}]"
    )


def logged_text(logged: Logged, unit: WeightUnit, note: str) -> str:
    entry = logged.entry
    prefix = (
        "Already logged (idempotent retry)" if logged.deduplicated else "Weight logged"
    )
    notes = f" ({entry['notes']})" if entry.get("notes") else ""
    return (
        f"{prefix}: {format_weight(entry['weight_g'], unit)} at {entry['logged_at']}"
        f"{notes} [id: {entry['id']}]{note}"
    )


def updated_text(entry: Entry, unit: WeightUnit, note: str) -> str:
    return f"Weight updated:\n{entry_line(entry, unit)}{note}"


async def weight_text(
    actor: Actor,
    user_id: str,
    date: str | None,
    start: str | None,
    end: str | None,
) -> str:
    """``get_weight``'s answer: a day's entries, or a range by day with each
    day's average."""
    tz = await profile.user_timezone(actor, user_id)
    unit = await display_unit(actor, user_id)
    today = profile.today_in_tz(tz)
    first, last, single = profile.resolve_date_window(date, start, end, today)
    entries = await entries_between(actor, user_id, first, last, tz)
    if not entries:
        if single:
            return (
                "No weight logged today."
                if first == today
                else f"No weight logged on {first}."
            )
        return f"No weight found between {first} and {last}."
    if single:
        label = "Today" if first == today else first
        n = len(entries)
        lines = "\n".join(entry_line(e, unit) for e in entries)
        return f"{label} ({n} entr{'y' if n == 1 else 'ies'}):\n\n{lines}"
    by_date: dict[str, list[Entry]] = {}
    for e in entries:
        day = profile.date_in_tz(profile.parse_instant(e["logged_at"]), tz)
        by_date.setdefault(day, []).append(e)
    sections: list[str] = []
    for day in sorted(by_date):
        day_entries = by_date[day]
        n = len(day_entries)
        if n == 1:
            header = f"## {day}"
        else:
            avg = sum(int(e["weight_g"]) for e in day_entries) / n
            header = f"## {day} (avg {format_weight(avg, unit)}, {n} entries)"
        lines = "\n".join(entry_line(e, unit) for e in day_entries)
        sections.append(f"{header}\n{lines}")
    return "\n\n".join(sections)


async def delete_weight_as_agent(
    caller: ToolCaller, user_id: str, entry_id: str
) -> ToolResult | str:
    """``delete_weight`` behind the guard: refused when the household's or the
    person's switch is off, undoable for 24 hours when it deletes something."""

    async def write(
        rec: SnapshotRecorder, _household_id: str, _notify: Notify
    ) -> DestructiveWrite[bool]:
        await rec.capture_by_ids("weight_log", [entry_id], "deleted")
        deleted = await delete_weight(caller.actor, user_id, entry_id)
        return DestructiveWrite(
            value=deleted, summary=f"Deleted weight entry {entry_id}", changed=deleted
        )

    done = await run_destructive(caller, "delete_weight", write, target=user_id)
    if isinstance(done, Refused):
        return done.result
    text = (
        f"Weight entry {entry_id} deleted."
        if done.value
        else f"No weight entry found with id {entry_id}."
    )
    return with_undo(text, done.undo)


async def all_entries(tx: Tx, user_id: str) -> list[Entry]:
    """Every weigh-in the person logged, oldest first, for the export."""
    return await repository.all_entries(tx, user_id)


# ---- the composite views' reads, in the caller's transaction


async def weigh_ins_in_window(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[dict[str, Any]]:
    """Weigh-ins with ``start <= logged_at < end``, oldest first."""
    return await repository.in_window(tx, user_id, start_iso, end_iso)
