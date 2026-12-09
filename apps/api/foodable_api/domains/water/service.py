"""Logging, reading and deleting water (``db/nutrition.ts``, ``mcp/tools/water.ts``).

A write without an ``idempotency_key`` gets one derived from its content, so the
same call replayed returns the first entry instead of a second one. Days are the
person's local days (``profile.service``).
"""

import hashlib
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
from foodable_api.core.js_number import number_to_string
from foodable_api.core.js_text import to_usv
from foodable_api.core.notify import Notify
from foodable_api.domains.profile import service as profile
from foodable_api.domains.water import repository

type Entry = dict[str, Any]


def derive_idempotency_key(parts: list[str | float | None]) -> str:
    """``auto:`` and the sha256 of the parts joined by NUL (a missing one is empty, a
    number as ``String(n)``), hashed as ``Bun.CryptoHasher`` hashes a JS string: its
    UTF-8, a lone surrogate as U+FFFD."""
    joined = "\0".join(
        "" if p is None else p if isinstance(p, str) else number_to_string(p)
        for p in parts
    )
    return "auto:" + hashlib.sha256(to_usv(joined).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Logged:
    entry: Entry
    deduplicated: bool


async def insert_water(
    actor: Actor,
    user_id: str,
    amount_ml: int,
    logged_at: str | None,
    notes: str | None,
    idempotency_key: str | None,
) -> Logged:
    stamped = logged_at if logged_at is not None else profile.js_iso(clock.now())
    key = idempotency_key or derive_idempotency_key(
        [user_id, amount_ml, notes, stamped]
    )
    async with run(actor) as tx:
        existing = await repository.by_key(tx, user_id, key)
        if existing is not None:
            return Logged(existing, True)
        row = {
            "id": new_id(),
            "user_id": user_id,
            "amount_ml": amount_ml,
            "logged_at": stamped,
            "notes": notes,
            "idempotency_key": key,
        }
        try:
            async with tx.connection.transaction():
                return Logged(await repository.insert(tx, row), False)
        except DatabaseError as error:
            # A concurrent write with the same key won the unique index: answer
            # with its entry, as insertWater does.
            if not isinstance(error.__cause__, pg_errors.UniqueViolation):
                raise
            raced = await repository.by_key(
                tx, user_id, key, "resolve idempotent water"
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
    """One page of a range (``/api/v1/water/entries``): ``next_cursor`` is set when
    more entries follow."""

    entries: list[Entry]
    next_cursor: str | None
    total_ml: int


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
            total_ml=await repository.total_in_window(tx, user_id, lower, upper),
        )


async def delete_water(actor: Actor, user_id: str, entry_id: str) -> bool:
    async with run(actor) as tx:
        return await repository.delete(tx, user_id, entry_id)


def _line(e: Entry) -> str:
    notes = f" ({e['notes']})" if e.get("notes") else ""
    return f"- {e['amount_ml']} ml at {e['logged_at']}{notes} [id: {e['id']}]"


def _entries_word(n: int) -> str:
    return f"{n} entr{'y' if n == 1 else 'ies'}"


def logged_text(logged: Logged, note: str) -> str:
    entry = logged.entry
    prefix = (
        "Already logged (idempotent retry)" if logged.deduplicated else "Water logged"
    )
    notes = f" ({entry['notes']})" if entry.get("notes") else ""
    return (
        f"{prefix}: {entry['amount_ml']} ml at {entry['logged_at']}{notes}"
        f" [id: {entry['id']}]{note}"
    )


async def water_text(
    actor: Actor,
    user_id: str,
    date: str | None,
    start: str | None,
    end: str | None,
) -> str:
    """``get_water``'s answer: a day's total and entries, or a range by day."""
    tz = await profile.user_timezone(actor, user_id)
    today = profile.today_in_tz(tz)
    first, last, single = profile.resolve_date_window(date, start, end, today)
    entries = await entries_between(actor, user_id, first, last, tz)
    if not entries:
        if single:
            return (
                "No water logged today."
                if first == today
                else f"No water logged on {first}."
            )
        return f"No water found between {first} and {last}."
    if single:
        total = sum(int(e["amount_ml"]) for e in entries)
        label = "Total" if first == today else f"Total on {first}"
        lines = "\n".join(_line(e) for e in entries)
        return f"{label}: {total} ml ({_entries_word(len(entries))})\n\n{lines}"
    by_date: dict[str, list[Entry]] = {}
    for e in entries:
        day = profile.date_in_tz(profile.parse_instant(e["logged_at"]), tz)
        by_date.setdefault(day, []).append(e)
    sections: list[str] = []
    for day in sorted(by_date):
        day_entries = by_date[day]
        total = sum(int(e["amount_ml"]) for e in day_entries)
        header = f"## {day} ({total} ml, {_entries_word(len(day_entries))})"
        sections.append(header + "\n" + "\n".join(_line(e) for e in day_entries))
    return "\n\n".join(sections)


async def delete_water_as_agent(
    caller: ToolCaller, user_id: str, entry_id: str
) -> ToolResult | str:
    """``delete_water`` behind the guard: refused when the household's or the
    person's switch is off, undoable for 24 hours when it deletes something."""

    async def write(
        rec: SnapshotRecorder, _household_id: str, _notify: Notify
    ) -> DestructiveWrite[bool]:
        await rec.capture_by_ids("water_log", [entry_id], "deleted")
        deleted = await delete_water(caller.actor, user_id, entry_id)
        return DestructiveWrite(
            value=deleted, summary=f"Deleted water entry {entry_id}", changed=deleted
        )

    done = await run_destructive(caller, "delete_water", write, target=user_id)
    if isinstance(done, Refused):
        return done.result
    text = (
        f"Water entry {entry_id} deleted."
        if done.value
        else f"No water entry found with id {entry_id}."
    )
    return with_undo(text, done.undo)


async def all_entries(tx: Tx, user_id: str) -> list[Entry]:
    """Every entry the person logged, oldest first, for the export."""
    return await repository.all_entries(tx, user_id)


# ---- the composite views' reads, in the caller's transaction


async def entries_in_window(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[dict[str, Any]]:
    """Entries with ``start <= logged_at < end``, oldest first."""
    return await repository.in_window(tx, user_id, start_iso, end_iso)


async def entry_times_between(
    tx: Tx, user_id: str, start_iso: str, end_iso: str
) -> list[str]:
    """When each of a person's water entries in ``[start, end)`` was logged."""
    return await repository.logged_at_between(tx, user_id, start_iso, end_iso)
