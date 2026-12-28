"""The destructive guard: agent deletes recorded, refused or undone.

A port of ``apps/server/src/domain/agent-actions.ts``, ``db/agent-actions.ts`` and the
``runDestructive`` half of ``mcp/shared.ts``, with the same rules, texts and stored
rows, so the TypeScript server and the api can run side by side on one database and an
action either one recorded can be undone by the other.

An agent may delete, clear or overwrite without asking first. The price is that every
such change is recorded, with the rows as they were, and can be undone for 24 hours.
``run_destructive`` is the one way a destructive tool writes: it resolves the person the
agent acts for, refuses a write aimed at someone else's entries, and runs
``with_agent_action``, which in one transaction

1. refuses when the household's switch is Off, when the person's role does not allow
   the tool's action (``TOOL_ACTIONS`` + ``can``), or when the person's own switch is
   Off, in that order, before the write runs;
2. runs the write with a ``SnapshotRecorder``: the write names the rows it is about to
   change (``capture_by_ids``, ``capture_cascade`` and the rest), as they are;
3. reads every updated and inserted row again as the write left it (the after-image)
   and the stock movements the write itself wrote (the ledger);
4. inserts the ``agent_actions`` row with ``undo_expires_at = now + 24h``.

A write that raises rolls all of it back; one that says it changed nothing
(``DestructiveWrite.changed = False``) is rolled back too, so no entry is left behind.
The notifications the write queued are sent only after the commit.

``undo_agent_action`` replays a snapshot, all or nothing: ``deleted`` rows go back
parents first, ``updated`` rows get back only the columns the action changed (and only
while they still hold what the write left), ``inserted`` rows are removed children
first while nothing points at them, and the stock ledger gets the opposite of the
movements the action wrote. It runs as the member the agent acted as (or as the
household for the household token), whoever clicked Undo, so the tables whose policy is
"your own rows" take their rows back. Anything that has moved on since is a conflict
the household is told about in plain words.

Table and column names in SQL come only from ``AGENT_TABLES`` and the catalog, never
from a snapshot, and are quoted with ``psycopg.sql.Identifier``.
"""

import json
import logging
import math
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any, Literal, LiteralString, cast

from fastmcp.tools.base import ToolResult
from psycopg import errors as pg_errors
from psycopg import sql
from psycopg.types.json import Jsonb

from foodable_api.core import clock, recipe_follow
from foodable_api.core.actor import Actor, HouseholdActor, SystemActor, UserActor
from foodable_api.core.db import (
    OpenTransactionError,
    Tx,
    advisory_xact_lock_shared,
    error_message,
    in_transaction,
    run,
    top_level_only,
)
from foodable_api.core.errors import tool_error
from foodable_api.core.ids import new_id
from foodable_api.core.js_number import js_json, math_round
from foodable_api.core.js_text import js_trim, to_usv
from foodable_api.core.notify import Notify, NotifyQueue, notifier_for
from foodable_api.core.permissions import TOOL_ACTIONS, Denied, Target, can

logger = logging.getLogger("foodable.guard")

AGENT_UNDO_TTL = timedelta(hours=24)
SUMMARY_MAX = 300
RECIPE_DRAFT_DAYS = 7

type TableScope = Literal["household", "member"]
type SnapshotOp = Literal["deleted", "updated", "inserted"]
type Row = dict[str, Any]
type RowKey = dict[str, str]


@dataclass(frozen=True, slots=True)
class TableSpec:
    key: tuple[str, ...]
    scope: TableScope


# The tables an undo may touch, the columns that identify one of their rows, and whose
# rows they are. The order is the undo order: a table comes after every table it has a
# foreign key to (a test checks it against the catalog), so rows are put back parents
# first and removed children first. ``AGENT_TABLES`` in ``domain/agent-actions.ts`` also
# listed the two plan tables, which are gone.
AGENT_TABLES: Mapping[str, TableSpec] = MappingProxyType(
    {
        "households": TableSpec(("id",), "household"),
        "grocery_stores": TableSpec(("id",), "household"),
        "foods": TableSpec(("id",), "household"),
        "grocery_sections": TableSpec(("id",), "household"),
        "fridge_locations": TableSpec(("id",), "household"),
        "fridge_items": TableSpec(("id",), "household"),
        "grocery_lines": TableSpec(("id",), "household"),
        "stock_movements": TableSpec(("id",), "household"),
        "recipes": TableSpec(("id",), "household"),
        "recipe_ingredients": TableSpec(("id",), "household"),
        "recipe_imports": TableSpec(("recipe_id",), "household"),
        "recipe_portions": TableSpec(("recipe_id", "user_id"), "member"),
        "recipe_variant_overrides": TableSpec(("id",), "member"),
        "meals": TableSpec(("id",), "member"),
        "meal_items": TableSpec(("id",), "member"),
        "water_log": TableSpec(("id",), "member"),
        "weight_log": TableSpec(("id",), "member"),
        "store_rules": TableSpec(("id",), "household"),
        "person_rules": TableSpec(("id",), "member"),
        "member_allergens": TableSpec(("id",), "member"),
        "member_dislikes": TableSpec(("id",), "member"),
        "food_barcodes": TableSpec(("household_id", "barcode"), "household"),
        "food_aliases": TableSpec(("household_id", "alias"), "household"),
        "notice_dismissals": TableSpec(("id",), "household"),
        "notifications": TableSpec(("id",), "household"),
        "nutrition_goals": TableSpec(("user_id",), "member"),
        "nutrition_goal_days": TableSpec(("id",), "member"),
    }
)

AGENT_SNAPSHOT_TABLES: tuple[str, ...] = tuple(AGENT_TABLES)

# Tables that were once undoable and are dropped. A snapshot stored before the drop can
# still name them (a recipe delete that cascaded into its plans); reading one skips
# those changes, so the recipe and its ingredients still come back, without the plans.
# Any other table off ``AGENT_TABLES`` still makes the snapshot unreadable.
RETIRED_TABLES: frozenset[str] = frozenset({"recipe_plans", "plan_rules"})

# A column that moves on every edit and says nothing about the data: never compared,
# never restored, so an unrelated edit since cannot block an undo.
BOOKKEEPING_COLUMNS: tuple[str, ...] = ("updated_at",)

_OPS: tuple[str, ...] = ("deleted", "updated", "inserted")

# What the switches are called on Settings > AI connections.
AGENT_DESTRUCTIVE_SETTING = "Any agent can delete"
AGENT_PERSONAL_SETTING = "Your agents can delete"

AGENT_ACTIONS_OFF_TEXT = (
    f"{AGENT_DESTRUCTIVE_SETTING} is Off in Settings \u203a AI connections. "
    "Ask the household owner to turn it on for everyone's agents, or make this change "
    "in the app. Nothing was changed."
)
AGENT_PERSON_OFF_TEXT = (
    f"{AGENT_PERSONAL_SETTING} is Off in Settings \u203a AI connections for the person you "
    "act for. Ask them to turn it on there, or make this change in the app. "
    "Nothing was changed."
)
# Analytics bucket for a call the guard refused.
AGENT_ACTIONS_OFF_CATEGORY = "agent_actions_disabled"
AGENT_UNDO_HINT = (
    "The household can undo this for 24 hours in Settings \u203a AI connections."
)
NOT_UNDOABLE_TEXT = (
    "This change can't be undone, but it is recorded in Settings \u203a AI connections."
)
# What an undo answers, by status (``undoAgentAction``); "undone" is followed by the
# action's summary.
UNDO_TEXTS: Mapping[str, str] = MappingProxyType(
    {
        "not_found": "That change was not found.",
        "already_undone": "That change was already undone.",
        "expired": "The 24 hours to undo that change have passed.",
        "not_undoable": "That change can't be undone.",
        "undone": "Undone: ",
    }
)
AGENTS_DESTRUCTIVE_ALLOWED_KEY = "agents.destructive_allowed"

type RefusalReason = Literal["household_off", "person_off", "not_permitted"]

_REFUSAL_MESSAGES: Mapping[str, str] = MappingProxyType(
    {
        "household_off": (
            "The household owner has turned destructive agent changes off for "
            "everyone's agents: "
            f"Settings \u203a AI connections \u203a {AGENT_DESTRUCTIVE_SETTING} is Off. "
            "Nothing was changed. Tell the person to ask the household owner to turn "
            "it on, or to make this change in the app."
        ),
        "person_off": (
            "The person you act for has not let their agents delete: "
            f"Settings \u203a AI connections \u203a {AGENT_PERSONAL_SETTING} is Off. "
            "Nothing was changed. Tell the person to turn it on if they want you to do "
            "this, or to make this change in the app."
        ),
    }
)


class AgentActionsDisabledError(Exception):
    """The guard refused: the household's switch, the role, or the person's switch."""

    code = "agent_actions_disabled"

    def __init__(
        self, reason: RefusalReason = "household_off", detail: str | None = None
    ) -> None:
        self.reason: RefusalReason = reason
        if reason == "not_permitted":
            message = (
                "An agent can do no more than the person it acts for can in the app. "
                f"{detail or 'Their role does not allow that.'} "
                "Nothing was changed. Tell the person to make this change in the app, "
                "or to ask the household owner or an admin."
            )
        else:
            message = _REFUSAL_MESSAGES[reason]
        super().__init__(message)
        self.message = message


def agent_refusal_text(err: AgentActionsDisabledError) -> str:
    """What a refused call tells the agent: the cause, and the switch that would
    change it; a role that may not is told so instead."""
    match err.reason:
        case "household_off":
            return AGENT_ACTIONS_OFF_TEXT
        case "person_off":
            return AGENT_PERSON_OFF_TEXT
        case "not_permitted":
            return err.message


def other_person_refusal_text(name: str | None, shared_connection: bool = False) -> str:
    """What a write aimed at another person's entries is told."""
    who = js_trim(name) if name and js_trim(name) else "the other person"
    return (
        "An agent can only add, change or delete the entries of the person it acts "
        f"for. Nothing was changed. Ask {who} to do it, or their agent."
        + (
            " On the household's shared connection that person is the household owner."
            if shared_connection
            else ""
        )
    )


def with_undo(text: str, undo: str) -> str:
    """The tool's text, then the undo sentence when there is one."""
    return f"{text} {undo}" if undo else text


def destructive_outcome(result: object) -> tuple[bool, str | None]:
    """``(success, error_category)`` for a destructive tool: a refusal is a failure."""
    if isinstance(result, ToolResult) and getattr(result, "is_error", False):
        return False, AGENT_ACTIONS_OFF_CATEGORY
    return True, None


_UNCAPTURED_LABELS: Mapping[str, str] = MappingProxyType(
    {"recipe_favourites": "favourites"}
)


def uncaptured_note(uncaptured: Sequence[str]) -> str:
    """What undo will not bring back, for a summary; empty when nothing."""
    if not uncaptured:
        return ""
    labels = [_UNCAPTURED_LABELS.get(t, t.replace("_", " ")) for t in uncaptured]
    verb = "are" if len(labels) > 1 or labels[0].endswith("s") else "is"
    return f" ({' and '.join(labels)} {verb} not restored by undo)"


# ---------------------------------------------------------------------------
# Snapshots


@dataclass(slots=True)
class Change:
    table: str
    op: SnapshotOp
    # The whole row before the change for deleted and updated; the key columns alone
    # for inserted.
    row: Row
    # For updated and inserted: the row as the write left it.
    after: Row | None = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table, "op": self.op, "row": self.row}
        if self.after is not None:
            out["after"] = self.after
        return out


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    """A stock movement the action itself wrote; undo writes the opposite."""

    id: str
    food_id: str
    fridge_item_id: str | None
    delta: float
    unit: str

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "food_id": self.food_id,
            "fridge_item_id": self.fridge_item_id,
            "delta": self.delta,
            "unit": self.unit,
        }


@dataclass(slots=True)
class Snapshot:
    changes: list[Change]
    ledger: list[LedgerEntry] = field(default_factory=lambda: [])

    def to_json(self) -> dict[str, Any]:
        """The stored shape, as the TypeScript guard writes it."""
        out: dict[str, Any] = {"v": 1, "changes": [c.to_json() for c in self.changes]}
        if self.ledger:
            out["ledger"] = [e.to_json() for e in self.ledger]
        return out


def is_agent_table(value: object) -> bool:
    return isinstance(value, str) and value in AGENT_TABLES


def _assert_table(table: object) -> str:
    if not is_agent_table(table):
        raise TypeError(f"{table} is not an undoable table")
    return cast(str, table)


def key_columns(table: str) -> tuple[str, ...]:
    return AGENT_TABLES[_assert_table(table)].key


def _has_key(table: str, row: Mapping[str, Any]) -> bool:
    return all(
        isinstance(row.get(c), str) and row.get(c) != "" for c in key_columns(table)
    )


def agent_row_key(table: str, row: Mapping[str, Any]) -> RowKey:
    """The key columns of a row; raises when one is missing."""
    _assert_table(table)
    key: RowKey = {}
    for column in key_columns(table):
        value = row.get(column)
        if not isinstance(value, str) or value == "":
            raise TypeError(f"A {table} snapshot row needs its key column {column}")
        key[column] = value
    return key


def key_string(table: str, key: Mapping[str, Any]) -> str:
    return json.dumps([key.get(c) for c in key_columns(table)])


def _checked_key(table: str, key: Mapping[str, Any]) -> RowKey:
    columns = key_columns(table)
    for name in key:
        if name not in columns:
            raise TypeError(
                f"{name} is not a key column of {table} ({', '.join(columns)})"
            )
    return agent_row_key(table, key)


def _id_only(table: str, how: str) -> None:
    columns = key_columns(table)
    if columns != ("id",):
        raise TypeError(
            f"{table} is keyed by {', '.join(columns)}, not by id: use {how}"
        )


def _json_default(value: object) -> object:
    if isinstance(value, datetime):
        return _iso_ms(value)
    return str(value)


def _json_row(row: Mapping[str, Any]) -> Row:
    """A deep copy through JSON, as ``JSON.parse(JSON.stringify(row))``."""
    return cast(Row, json.loads(json.dumps(row, default=_json_default)))


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def parse_snapshot(raw: object) -> Snapshot | None:
    """A snapshot from storage, or None when it is missing or not one of ours: a row
    off the table list, an unknown op or a row without its key columns. A change on a
    retired table (``RETIRED_TABLES``) is left out, not refused; a snapshot left with
    no change at all (an ``unplan_recipe`` from before the drop) has nothing to put
    back, so it is None too (no snapshot is stored with zero changes)."""
    if not isinstance(raw, dict):
        return None
    value = cast(dict[str, Any], raw)
    changes_raw = value.get("changes")
    if value.get("v") != 1 or not isinstance(changes_raw, list):
        return None
    changes: list[Change] = []
    retired = 0
    for item in cast(list[Any], changes_raw):
        if not isinstance(item, dict):
            return None
        entry = cast(dict[str, Any], item)
        table = entry.get("table")
        op = entry.get("op")
        row = entry.get("row")
        if isinstance(table, str) and table in RETIRED_TABLES:
            retired += 1
            continue
        if not is_agent_table(table) or not isinstance(op, str) or op not in _OPS:
            return None
        table = cast(str, table)
        if not isinstance(row, dict) or not _has_key(table, cast(Row, row)):
            return None
        change = Change(table, cast(SnapshotOp, op), cast(Row, row))
        if "after" in entry:
            after = entry["after"]
            if not isinstance(after, dict) or not _has_key(table, cast(Row, after)):
                return None
            change.after = cast(Row, after)
        changes.append(change)
    if retired and not changes:
        return None
    snapshot = Snapshot(changes)
    if "ledger" in value:
        ledger = _parse_ledger(value["ledger"])
        if ledger is None:
            return None
        snapshot.ledger = ledger
    return snapshot


def _parse_ledger(raw: object) -> list[LedgerEntry] | None:
    if not isinstance(raw, list):
        return None
    entries: list[LedgerEntry] = []
    for item in cast(list[Any], raw):
        if not isinstance(item, dict):
            return None
        e = cast(dict[str, Any], item)
        delta = e.get("delta")
        item_id = e.get("fridge_item_id")
        if (
            not isinstance(e.get("id"), str)
            or not isinstance(e.get("food_id"), str)
            or (item_id is not None and not isinstance(item_id, str))
            or not _is_number(delta)
            or not math.isfinite(cast(float, delta))
            or not isinstance(e.get("unit"), str)
        ):
            return None
        entries.append(
            LedgerEntry(
                id=e["id"],
                food_id=e["food_id"],
                fridge_item_id=item_id,
                delta=cast(float, delta),
                unit=e["unit"],
            )
        )
    return entries


# ---------------------------------------------------------------------------
# Records


@dataclass(frozen=True, slots=True)
class GuardActor:
    """Who an action is recorded for (``AgentActionActor``)."""

    household_id: str
    # The user the agent acted as; None for the household token.
    member_id: str | None
    # What the agent connected through: "household token" or a client name.
    connection: str
    # The person the agent acts for: member_id, or the owner for the household token.
    person_id: str
    role: str

    @property
    def db_actor(self) -> UserActor | HouseholdActor:
        """The actor the guard's transaction runs as (the tool call's own)."""
        if self.member_id is not None:
            return UserActor(self.member_id, self.household_id)
        return HouseholdActor(self.household_id)


@dataclass(frozen=True, slots=True)
class AgentActionRecord:
    id: str
    household_id: str
    member_id: str | None
    connection: str
    tool: str
    summary: str
    destructive: bool
    snapshot: Snapshot | None
    undoable: bool
    created_at: str
    undo_expires_at: str
    undone_at: str | None
    undone_by: str | None


@dataclass(frozen=True, slots=True)
class AgentActionEntry:
    """The record as the activity list shows it: no snapshot, plus ``can_undo``."""

    id: str
    household_id: str
    member_id: str | None
    connection: str
    tool: str
    summary: str
    created_at: str
    undo_expires_at: str
    undone_at: str | None
    can_undo: bool


def _iso_ms(at: datetime) -> str:
    """``Date.prototype.toISOString``: UTC, milliseconds, ``Z``."""
    utc = at.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _parse_instant(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _ms(value: object) -> float:
    """A timestamp as whole milliseconds (``Date.parse``); NaN when it is not one."""
    at = _parse_instant(value)
    if at is None:
        return math.nan
    return float((at - _EPOCH) // timedelta(milliseconds=1))


def _stored_summary(text: str) -> str:
    """What TS stores for ``text.trim().slice(0, SUMMARY_MAX)``: JS whitespace, a cut
    after ``SUMMARY_MAX`` UTF-16 units, and a surrogate the cut (or the text) left alone
    becomes U+FFFD, as Bun.sql writes it to Postgres."""
    units = js_trim(text).encode("utf-16-le", "surrogatepass")[: SUMMARY_MAX * 2]
    return to_usv(units.decode("utf-16-le", "surrogatepass"))


def _truncate_ms(at: datetime) -> datetime:
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


def _iso(value: object) -> str:
    at = _parse_instant(value)
    if at is None:
        raise ValueError(f"not a timestamp: {value!r}")
    return _iso_ms(at)


def agent_action_entry(record: AgentActionRecord, now: datetime) -> AgentActionEntry:
    return AgentActionEntry(
        id=record.id,
        household_id=record.household_id,
        member_id=record.member_id,
        connection=record.connection,
        tool=record.tool,
        summary=record.summary,
        created_at=record.created_at,
        undo_expires_at=record.undo_expires_at,
        undone_at=record.undone_at,
        can_undo=(
            record.undoable
            and record.snapshot is not None
            and record.undone_at is None
            and _ms(now) < _ms(record.undo_expires_at)
        ),
    )


def agent_undo_hint(entry: AgentActionEntry) -> str:
    return AGENT_UNDO_HINT if entry.can_undo else ""


def agent_action_from_row(row: Mapping[str, Any]) -> AgentActionRecord:
    """A database row to the record; the snapshot is kept only when it is valid."""

    def id_or_none(value: object) -> str | None:
        return None if value is None else str(value)

    return AgentActionRecord(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        member_id=id_or_none(row.get("member_id")),
        connection=str(row["connection"]),
        tool=str(row["tool"]),
        summary=str(row["summary"]),
        destructive=row.get("destructive") is not False,
        snapshot=parse_snapshot(row.get("snapshot")),
        undoable=row.get("undoable") is not False,
        created_at=_iso(row["created_at"]),
        undo_expires_at=_iso(row["undo_expires_at"]),
        undone_at=None if row.get("undone_at") is None else _iso(row["undone_at"]),
        undone_by=id_or_none(row.get("undone_by")),
    )


# ---------------------------------------------------------------------------
# Undo conflicts


@dataclass(frozen=True, slots=True)
class RowReference:
    """How many rows of ``table`` point at a row."""

    table: str
    count: int


type ConflictKind = Literal[
    "unique",
    "missing_reference",
    "in_use",
    "gone",
    "changed",
    "used",
    "refused",
    "forbidden",
]


@dataclass(frozen=True, slots=True)
class Conflict:
    kind: ConflictKind
    referenced_table: str | None = None
    by: tuple[RowReference, ...] = ()


TABLE_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "households": "household",
        "stock_movements": "stock movement",
        "recipe_imports": "recipe import",
        "recipe_portions": "recipe portion",
        "food_barcodes": "barcode",
        "food_aliases": "food alias",
        "notice_dismissals": "dismissed notice",
        "notifications": "notification",
        "nutrition_goals": "nutrition goal",
        "nutrition_goal_days": "nutrition goal day",
        "foods": "food",
        "grocery_stores": "grocery store",
        "grocery_sections": "grocery section",
        "grocery_lines": "grocery line",
        "fridge_locations": "fridge location",
        "fridge_items": "fridge item",
        "recipes": "recipe",
        "recipe_ingredients": "recipe ingredient",
        "recipe_variant_overrides": "recipe version change",
        "meals": "meal",
        "meal_items": "meal item",
        "water_log": "water entry",
        "weight_log": "weight entry",
        "store_rules": "store rule",
        "person_rules": "person rule",
        "member_allergens": "allergen",
        "member_dislikes": "dislike",
    }
)

_NAME_KEYS = ("name", "display_name", "description", "label", "body", "allergen")


def _table_label(table: str) -> str:
    return TABLE_LABELS[table] if table in TABLE_LABELS else table.replace("_", " ")


def _counted(label: str, count: int) -> str:
    if count == 1:
        return f"1 {label}"
    plural = f"{label[:-1]}ies" if label.endswith("y") else f"{label}s"
    return f"{count} {plural}"


def _row_name(row: Mapping[str, Any]) -> str | None:
    for key in _NAME_KEYS:
        value = row.get(key)
        if isinstance(value, str) and js_trim(value):
            return js_trim(value)
    return None


def describe_undo_conflict(
    conflict: Conflict, table: str, row: Mapping[str, Any]
) -> str:
    """Plain words for a put-back that cannot happen."""
    label = TABLE_LABELS[table]
    name = _row_name(row)
    match conflict.kind:
        case "unique":
            return (
                f"A {label} named {name} already exists."
                if name
                else f"A {label} like this already exists."
            )
        case "missing_reference":
            referenced = conflict.referenced_table
            if referenced == "foods":
                return (
                    f"The food {name} was merged, archived or deleted since."
                    if name
                    else "The food was merged, archived or deleted since."
                )
            if referenced is not None and referenced in TABLE_LABELS:
                what = TABLE_LABELS[referenced]
            elif referenced == "users":
                what = "member"
            else:
                what = "item"
            return f"The {what} this {label} belonged to was deleted since."
        case "in_use":
            by = conflict.by
            if not by:
                return (
                    f"The {label} {name} is used by something else now, so it can't be removed."
                    if name
                    else f"This {label} is used by something else now, so it can't be removed."
                )
            what = " and ".join(_counted(_table_label(r.table), r.count) for r in by)
            total = sum(r.count for r in by)  # js: int sum
            subject = f"The {label} {name}" if name else f"This {label}"
            return (
                f"{subject} is used by {what} now; "
                f"change or remove {'it' if total == 1 else 'them'} first, or keep the {label}."
            )
        case "changed":
            return (
                f"The {label} {name} was changed since, so its earlier values can't be put back."
                if name
                else f"This {label} was changed since, so its earlier values can't be put back."
            )
        case "used":
            return (
                f"The {label} {name} was used since, so its earlier values can't be put back."
                if name
                else f"This {label} was used since, so its earlier values can't be put back."
            )
        case "refused":
            return (
                f"The {label} {name} can't be put back as it was: the database no longer accepts it."
                if name
                else f"This {label} can't be put back as it was: the database no longer accepts it."
            )
        case "forbidden":
            return (
                f"The {label} {name} can't be put back from here: the database doesn't let this account write it."
                if name
                else f"This {label} can't be put back from here: the database doesn't let this account write it."
            )
        case "gone":
            return (
                f"The {label} {name} was removed since, so its earlier values can't be put back."
                if name
                else f"This {label} was removed since, so its earlier values can't be put back."
            )


class AgentUndoConflictError(Exception):
    """A row cannot go back as it was; rolls the whole undo back."""

    def __init__(self, conflict: Conflict, table: str, row: Mapping[str, Any]) -> None:
        self.conflict = conflict
        self.table = table
        self.row = dict(row)
        super().__init__(describe_undo_conflict(conflict, table, row))


class GuardDatabaseError(RuntimeError):
    """A database failure the guard does not turn into a conflict (``pgError``)."""


def _db_error(context: str, err: Exception) -> GuardDatabaseError:
    return GuardDatabaseError(f"Failed to {context}: {error_message(err)}")


# ---------------------------------------------------------------------------
# Comparing rows


def _canonical_float(value: float) -> str:
    if not math.isfinite(value):
        return "null"
    if value == int(value) and abs(value) < 1e21:
        return str(int(value))
    return repr(value)


def canonical(value: object) -> str:
    """Rows compared as JSON: key order and number formatting do not matter."""
    if isinstance(value, list):
        return "[" + ",".join(canonical(v) for v in cast(list[Any], value)) + "]"
    if isinstance(value, dict):
        items = sorted(cast(dict[str, Any], value).items())
        return "{" + ",".join(f"{json.dumps(k)}:{canonical(v)}" for k, v in items) + "}"
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _canonical_float(value)
    return json.dumps(value, default=_json_default)


@dataclass(frozen=True, slots=True)
class KeyChange:
    key: str
    before: Any
    after: Any
    had_before: bool
    had_after: bool


@dataclass(frozen=True, slots=True)
class ValueChange:
    column: str
    before: Any
    after: Any


@dataclass(frozen=True, slots=True)
class KeysChange:
    """A jsonb object column where only these keys changed."""

    column: str
    keys: tuple[KeyChange, ...]


type ColumnChange = ValueChange | KeysChange


def changed_columns(
    table: str, before: Mapping[str, Any], after: Mapping[str, Any]
) -> list[ColumnChange]:
    """The columns where the before-image and the after-image differ, key and
    bookkeeping columns left out; an object column key by key."""
    keys = set(key_columns(table))
    names = sorted(set(before) | set(after))
    changes: list[ColumnChange] = []
    for column in names:
        if column in keys or column in BOOKKEEPING_COLUMNS:
            continue
        was = before.get(column)
        now = after.get(column)
        if canonical(was) == canonical(now):
            continue
        if isinstance(was, dict) and isinstance(now, dict):
            was_d = cast(dict[str, Any], was)
            now_d = cast(dict[str, Any], now)
            changed: list[KeyChange] = []
            for key in sorted(set(was_d) | set(now_d)):
                had_before = key in was_d
                had_after = key in now_d
                if had_before == had_after and canonical(was_d.get(key)) == canonical(
                    now_d.get(key)
                ):
                    continue
                changed.append(
                    KeyChange(
                        key, was_d.get(key), now_d.get(key), had_before, had_after
                    )
                )
            changes.append(KeysChange(column, tuple(changed)))
        else:
            changes.append(ValueChange(column, was, now))
    return changes


def _still_as_the_write_left_it(
    current: Mapping[str, Any], changes: Sequence[ColumnChange]
) -> bool:
    for change in changes:
        now = current.get(change.column)
        if isinstance(change, ValueChange):
            if canonical(now) != canonical(change.after):
                return False
            continue
        if not isinstance(now, dict):
            return False
        now_d = cast(dict[str, Any], now)
        for key in change.keys:
            has = key.key in now_d
            if has != key.had_after:
                return False
            if has and canonical(now_d[key.key]) != canonical(key.after):
                return False
    return True


@dataclass(frozen=True, slots=True)
class JsonPatch:
    set: dict[str, Any]
    remove: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RestorePatch:
    """Whole columns to write, and for an object column the keys to set and remove."""

    set: dict[str, Any]
    json: dict[str, JsonPatch]


def restore_patch(changes: Sequence[ColumnChange]) -> RestorePatch:
    whole: dict[str, Any] = {}
    keyed: dict[str, JsonPatch] = {}
    for change in changes:
        if isinstance(change, ValueChange):
            whole[change.column] = change.before
            continue
        to_set: dict[str, Any] = {}
        to_remove: list[str] = []
        for key in change.keys:
            if key.had_before:
                to_set[key.key] = key.before
            else:
                to_remove.append(key.key)
        keyed[change.column] = JsonPatch(to_set, tuple(to_remove))
    return RestorePatch(whole, keyed)


def _without_bookkeeping(row: Mapping[str, Any]) -> Row:
    return {k: v for k, v in row.items() if k not in BOOKKEEPING_COLUMNS}


# A food's stored fallback: the product or the Open Food Facts row its numbers are read
# from when it has none of its own. The three columns are one unit and derived, from the
# products filed under the food and from the Open Food Facts copy, so a new product, a
# sync or an archive moves them without anyone editing the food. An undo puts them back
# together or leaves all three, never a mix (``_put_back_fallbacks``), and a row it
# removes need not match them.
_DERIVED_COLUMNS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {"foods": ("fallback_product_id", "fallback_off_code", "fallback_off")}
)


# What names a stored fallback: the product, or the Open Food Facts code. The document
# beside a code is the copy's row as the sync last read it, so it moves while the pick
# stays the same.
_PICK_COLUMNS = ("fallback_product_id", "fallback_off_code")


# The numbers a food needs before it reads its own (``foods.service.MACRO_KEYS``).
_FOOD_MACROS = ("calories", "protein_g", "carbs_g", "fat_g")


def _has_four_macros(food: Mapping[str, Any]) -> bool:
    return all(food.get(c) is not None for c in _FOOD_MACROS)


def _without_derived(table: str, row: Mapping[str, Any]) -> Row:
    kept = _without_bookkeeping(row)
    for column in _DERIVED_COLUMNS.get(table, ()):
        kept.pop(column, None)
    return kept


def _unchanged_since(
    table: str, current: Mapping[str, Any], after: Mapping[str, Any]
) -> bool:
    return canonical(_without_derived(table, current)) == canonical(
        _without_derived(table, after)
    )


def _split_derived(
    table: str, changed: Sequence[ColumnChange]
) -> tuple[list[ColumnChange], bool]:
    """The changed columns that are the action's own, and whether any of the derived
    ones moved (``_DERIVED_COLUMNS``): those are put back as one unit, apart."""
    derived = _DERIVED_COLUMNS.get(table, ())
    own = [c for c in changed if c.column not in derived]
    return own, len(own) != len(changed)


def order_for_undo(changes: Sequence[Change]) -> list[Change]:
    """``deleted`` rows parents first, then ``updated`` ones, then ``inserted`` ones
    children first, whatever order a tool recorded them in; inside one table the
    recorded order is kept (and reversed for removals)."""

    def rank(change: Change) -> int:
        return AGENT_SNAPSHOT_TABLES.index(change.table)

    indexed = list(enumerate(changes))

    def only(op: str) -> list[tuple[int, Change]]:
        return [(i, c) for i, c in indexed if c.op == op]

    return [
        *(c for _, c in sorted(only("deleted"), key=lambda e: (rank(e[1]), e[0]))),
        *(c for _, c in sorted(only("updated"), key=lambda e: (rank(e[1]), e[0]))),
        *(c for _, c in sorted(only("inserted"), key=lambda e: (-rank(e[1]), -e[0]))),
    ]


# ---------------------------------------------------------------------------
# SQL over the undoable tables


def _table_sql(table: str) -> sql.Composed:
    """The table identifier, looked up in ``AGENT_TABLES`` and quoted."""
    return sql.SQL("public.{}").format(sql.Identifier(_assert_table(table)))


def _key_match(table: str, left: str, right: str) -> sql.Composable:
    return sql.SQL(" and ").join(
        sql.SQL("{}.{} = {}.{}").format(
            sql.Identifier(left),
            sql.Identifier(c),
            sql.Identifier(right),
            sql.Identifier(c),
        )
        for c in key_columns(table)
    )


_UNIQUE_VIOLATION = "23505"
_FOREIGN_KEY_VIOLATION = "23503"
_INSUFFICIENT_PRIVILEGE = "42501"
_AUDIT_LINK_TABLE = "stock_movements"


def _sqlstate(err: BaseException) -> str | None:
    return getattr(err, "sqlstate", None)


def _referenced_table(err: BaseException) -> str | None:
    diag = getattr(err, "diag", None)
    detail = getattr(diag, "message_detail", None) or ""
    found = re.search(r'is not present in table "([^"]+)"', detail)
    return found.group(1) if found else None


def _integrity_conflict(
    err: BaseException,
    table: str,
    row: Mapping[str, Any],
    blocked: Literal["put", "remove"],
) -> AgentUndoConflictError | None:
    """Every integrity error (class 23) says the table no longer takes the row as it
    was; insufficient privilege (42501) says it will not take it from this account."""
    code = _sqlstate(err)
    if code == _INSUFFICIENT_PRIVILEGE:
        return AgentUndoConflictError(Conflict("forbidden"), table, row)
    if code is None or not code.startswith("23"):
        return None
    if blocked == "put" and code == _UNIQUE_VIOLATION:
        return AgentUndoConflictError(Conflict("unique"), table, row)
    if code == _FOREIGN_KEY_VIOLATION:
        conflict = (
            Conflict("missing_reference", referenced_table=_referenced_table(err))
            if blocked == "put"
            else Conflict("in_use")
        )
        return AgentUndoConflictError(conflict, table, row)
    return AgentUndoConflictError(Conflict("refused"), table, row)


def _not_allowed(
    err: BaseException, table: str, row: Mapping[str, Any]
) -> AgentUndoConflictError | None:
    if _sqlstate(err) == _INSUFFICIENT_PRIVILEGE:
        return AgentUndoConflictError(Conflict("forbidden"), table, row)
    return None


async def read_rows(
    tx: Tx, table: str, keys: Sequence[Mapping[str, str]], *, lock: bool = False
) -> list[Row]:
    """The rows with these keys as they are now; keys with no row are left out. With
    ``lock`` they are held (``for update``) until the transaction ends."""
    if not keys:
        return []
    query = sql.SQL(
        "select t.* from {table} t join jsonb_populate_recordset(null::{table}, %s::jsonb) k "
        "on {match}"
    ).format(table=_table_sql(table), match=_key_match(table, "t", "k"))
    if lock:
        query = sql.SQL("{} for update of t").format(query)
    try:
        return await tx.rows(query, (Jsonb([dict(k) for k in keys]),))
    except pg_errors.Error as err:
        conflict = _not_allowed(err, table, keys[0]) if lock else None
        raise (conflict or _db_error("read rows for an agent action", err)) from err


async def _writable_columns(tx: Tx, table: str) -> list[tuple[str, bool]]:
    """The columns a statement may write: those the table has now, not generated."""
    found = await tx.rows(
        "select column_name, udt_name from information_schema.columns "
        "where table_schema = 'public' and table_name = %s "
        "and is_generated = 'NEVER' and coalesce(identity_generation, '') <> 'ALWAYS' "
        "order by ordinal_position",
        (_assert_table(table),),
    )
    return [(str(r["column_name"]), r["udt_name"] == "jsonb") for r in found]


async def _insert_row(tx: Tx, table: str, row: Mapping[str, Any]) -> None:
    """Puts a row back, writing only the columns the snapshot row has."""
    try:
        columns = [c for c, _ in await _writable_columns(tx, table) if c in row]
        await tx.execute(
            sql.SQL(
                "insert into {table} ({cols}) select {vals} "
                "from jsonb_populate_record(null::{table}, %s::jsonb) r"
            ).format(
                table=_table_sql(table),
                cols=sql.SQL(", ").join(sql.Identifier(c) for c in columns),
                vals=sql.SQL(", ").join(
                    sql.SQL("r.{}").format(sql.Identifier(c)) for c in columns
                ),
            ),
            (Jsonb(js_json(dict(row))),),
        )
    except pg_errors.Error as err:
        raise (
            _integrity_conflict(err, table, row, "put")
            or _db_error("put a row back", err)
        ) from err


async def _replace_columns(
    tx: Tx, table: str, key: Mapping[str, str], patch: RestorePatch
) -> bool:
    """Writes the patch over the row with this key and nothing else; False when that
    row is gone. A jsonb column is patched key by key, in the database."""
    try:
        keys = key_columns(table)
        writable = dict(await _writable_columns(tx, table))
        whole = [
            (c, v) for c, v in patch.set.items() if c in writable and c not in keys
        ]
        keyed = [
            (c, p)
            for c, p in patch.json.items()
            if writable.get(c) is True and c not in keys
        ]
        if not whole and not keyed:
            return len(await read_rows(tx, table, [key])) > 0
        sets: list[sql.Composable] = [
            sql.SQL("{c} = r.{c}").format(c=sql.Identifier(c)) for c, _ in whole
        ]
        for i, (c, _) in enumerate(keyed):
            sets.append(
                sql.SQL(
                    "{c} = (coalesce(t.{c}, '{{}}'::jsonb) - coalesce(array("
                    "select jsonb_array_elements_text(pp.p -> {i} -> 'remove')), "
                    "'{{}}'::text[])) || coalesce(pp.p -> {i} -> 'set', '{{}}'::jsonb)"
                ).format(c=sql.Identifier(c), i=sql.Literal(i))
            )
        record = {**dict(key), **dict(whole)}
        changes = [{"set": p.set, "remove": list(p.remove)} for _, p in keyed]
        updated = await tx.rows(
            sql.SQL(
                "update {table} as t set {sets} "
                "from jsonb_populate_record(null::{table}, %s::jsonb) as r, "
                "(select %s::jsonb as p) as pp "
                "where {match} returning t.{first}"
            ).format(
                table=_table_sql(table),
                sets=sql.SQL(", ").join(sets),
                match=_key_match(table, "t", "r"),
                first=sql.Identifier(keys[0]),
            ),
            (Jsonb(js_json(record)), Jsonb(js_json(changes))),
        )
        return len(updated) > 0
    except AgentUndoConflictError:
        raise
    except pg_errors.Error as err:
        raise (
            _integrity_conflict(err, table, key, "put")
            or _db_error("restore a row", err)
        ) from err


async def _delete_row(tx: Tx, table: str, key: Mapping[str, str]) -> None:
    try:
        await tx.execute(
            sql.SQL(
                "delete from {table} as t using "
                "jsonb_populate_record(null::{table}, %s::jsonb) as k where {match}"
            ).format(table=_table_sql(table), match=_key_match(table, "t", "k")),
            (Jsonb(dict(key)),),
        )
    except pg_errors.Error as err:
        raise (
            _integrity_conflict(err, table, key, "remove")
            or _db_error("remove a row", err)
        ) from err


@dataclass(frozen=True, slots=True)
class _ForeignKey:
    child_schema: str
    child_table: str
    child_cols: tuple[str, ...]
    parent_cols: tuple[str, ...]
    # confdeltype: a no action, r restrict, c cascade, n set null, d set default.
    delete_type: str


async def _foreign_keys_into(tx: Tx, table: str) -> list[_ForeignKey]:
    found = await tx.rows(
        "select ns.nspname::text as child_schema, cl.relname::text as child_table, "
        "(select array_agg(a.attname::text order by k.ord) "
        " from unnest(c.conkey) with ordinality as k(attnum, ord) "
        " join pg_attribute a on a.attrelid = c.conrelid and a.attnum = k.attnum) "
        " as child_cols, "
        "(select array_agg(a.attname::text order by k.ord) "
        " from unnest(c.confkey) with ordinality as k(attnum, ord) "
        " join pg_attribute a on a.attrelid = c.confrelid and a.attnum = k.attnum) "
        " as parent_cols, "
        "c.confdeltype::text as delete_type "
        "from pg_constraint c "
        "join pg_class cl on cl.oid = c.conrelid "
        "join pg_namespace ns on ns.oid = cl.relnamespace "
        "where c.contype = 'f' and c.confrelid = %s::regclass "
        "order by cl.relname, c.conname",
        (f'public."{_assert_table(table)}"',),
    )
    return [
        _ForeignKey(
            str(r["child_schema"]),
            str(r["child_table"]),
            tuple(r["child_cols"]),
            tuple(r["parent_cols"]),
            str(r["delete_type"]),
        )
        for r in found
    ]


def _fk_match(fk: _ForeignKey, child: str, parent: str) -> sql.Composable:
    return sql.SQL(" and ").join(
        sql.SQL("{}.{} = {}.{}").format(
            sql.Identifier(child),
            sql.Identifier(c),
            sql.Identifier(parent),
            sql.Identifier(fk.parent_cols[i]),
        )
        for i, c in enumerate(fk.child_cols)
    )


async def _referencing_rows(
    tx: Tx, table: str, key: Mapping[str, str]
) -> list[RowReference]:
    """The rows, by table, that point at this row; the row is locked while counted.
    Only the stock ledger's audit links and a food's stored fallback product, which
    just clear themselves, are let go."""
    try:
        parents = await read_rows(tx, table, [key], lock=True)
        if not parents:
            return []
        parent = parents[0]
        counts: dict[str, int] = {}
        for fk in await _foreign_keys_into(tx, table):
            clears = fk.delete_type in ("n", "d")
            if (
                clears
                and fk.child_schema == "public"
                and fk.child_table == _AUDIT_LINK_TABLE
            ):
                continue
            # A food's stored fallback product clears itself, and the refresh after
            # the undo chooses another (``_DERIVED_COLUMNS``).
            if (
                clears
                and fk.child_schema == "public"
                and fk.child_table == table == "foods"
                and fk.child_cols == _DERIVED_COLUMNS["foods"][:1]
            ):
                continue
            found = await tx.rows(
                sql.SQL(
                    "select count(*)::int as n from {child} c where ({cols}) = ("
                    "select {pcols} from jsonb_populate_record(null::{table}, %s::jsonb) p)"
                ).format(
                    child=sql.SQL("{}.{}").format(
                        sql.Identifier(fk.child_schema), sql.Identifier(fk.child_table)
                    ),
                    cols=sql.SQL(", ").join(sql.Identifier(c) for c in fk.child_cols),
                    pcols=sql.SQL(", ").join(
                        sql.SQL("p.{}").format(sql.Identifier(c))
                        for c in fk.parent_cols
                    ),
                    table=_table_sql(table),
                ),
                (Jsonb(parent),),
            )
            n = int(found[0]["n"]) if found else 0
            if n > 0:
                counts[fk.child_table] = counts.get(fk.child_table, 0) + n
        return [RowReference(t, n) for t, n in counts.items()]
    except AgentUndoConflictError:
        raise
    except pg_errors.Error as err:
        raise (
            _not_allowed(err, table, key)
            or _db_error("find the rows that point at a row", err)
        ) from err


@dataclass(frozen=True, slots=True)
class _CascadeRow:
    table: str
    op: Literal["deleted", "updated"]
    row: Row


@dataclass(frozen=True, slots=True)
class CascadeReport:
    """What ``capture_cascade`` recorded, and the tables it could not."""

    captured: int
    uncaptured: tuple[str, ...]


async def _cascade_rows(
    tx: Tx, table: str, keys: Sequence[Mapping[str, str]]
) -> tuple[list[_CascadeRow], list[str]]:
    """What deleting these rows would cascade into (deleted) or clear (updated)."""
    try:
        parents = await read_rows(tx, table, keys)
        reached: dict[str, _CascadeRow] = {}
        uncaptured: set[str] = set()

        def id_of(name: str, row: Mapping[str, Any]) -> str:
            return f"{name}:{key_string(name, agent_row_key(name, row))}"

        roots = {id_of(table, row) for row in parents}
        frontier: list[tuple[str, list[Row]]] = [(table, parents)]
        while frontier:
            following: list[tuple[str, list[Row]]] = []
            for parent_table, parent_rows in frontier:
                if not parent_rows:
                    continue
                for fk in await _foreign_keys_into(tx, parent_table):
                    # A delete the key refuses is the write's own error.
                    if fk.delete_type in ("a", "r"):
                        continue
                    child = fk.child_table
                    if fk.child_schema != "public" or not is_agent_table(child):
                        uncaptured.add(child)
                        continue
                    op: Literal["deleted", "updated"] = (
                        "deleted" if fk.delete_type == "c" else "updated"
                    )
                    found = await tx.rows(
                        sql.SQL(
                            "select c.* from {child} c join "
                            "jsonb_populate_recordset(null::{parent}, %s::jsonb) p "
                            "on {match}"
                        ).format(
                            child=_table_sql(child),
                            parent=_table_sql(parent_table),
                            match=_fk_match(fk, "c", "p"),
                        ),
                        (Jsonb(parent_rows),),
                    )
                    cascading: list[Row] = []
                    for row in found:
                        rid = id_of(child, row)
                        if rid in roots:
                            continue
                        known = reached.get(rid)
                        # A row both cleared and deleted is deleted.
                        if known and (known.op == "deleted" or op == "updated"):
                            continue
                        reached[rid] = _CascadeRow(child, op, row)
                        if op == "deleted":
                            cascading.append(row)
                    if cascading:
                        following.append((child, cascading))
            frontier = following
        return list(reached.values()), sorted(uncaptured)
    except pg_errors.Error as err:
        raise _db_error("find the rows a delete would take with it", err) from err


async def _act_as(tx: Tx, household_id: str, member_id: str | None) -> None:
    """From here on the transaction runs as this member, or as the household."""
    del household_id  # already set for this transaction
    try:
        await tx.execute(
            "select set_config('request.jwt.claim.sub', %s, true)", (member_id or "",)
        )
    except pg_errors.Error as err:
        raise _db_error("act as the member the agent acted as", err) from err


async def _movements_written_here(tx: Tx, ids: Sequence[str]) -> set[str]:
    """Of these stock movement ids, the ones this transaction wrote (``xmin``)."""
    if not ids:
        return set()
    try:
        found = await tx.rows(
            "select id from public.stock_movements where id = any(%s::uuid[]) "
            "and xmin::text = (pg_current_xact_id()::xid)::text",
            (list(ids),),
        )
    except pg_errors.Error as err:
        raise _db_error("read the movements this action wrote", err) from err
    return {str(r["id"]) for r in found}


@dataclass(frozen=True, slots=True)
class _Movement:
    id: str
    food_id: str
    fridge_item_id: str | None
    delta: float
    unit: str
    created_at: str


async def _list_movements(
    tx: Tx, household_id: str, food_id: str, since: str | None = None
) -> list[_Movement]:
    """A food's stock movements, newest first (``listMovements``)."""
    query = (
        "select id, food_id, fridge_item_id, delta, unit, created_at "
        "from public.stock_movements where household_id = %s and food_id = %s "
    )
    params: list[Any] = [household_id, food_id]
    if since is not None:
        query += "and created_at >= %s::timestamptz "
        params.append(since)
    query += "order by created_at desc"
    try:
        found = await tx.rows(cast(Any, query), params)
    except pg_errors.Error as err:
        raise _db_error("list stock movements", err) from err
    return [
        _Movement(
            str(r["id"]),
            str(r["food_id"]),
            None if r.get("fridge_item_id") is None else str(r["fridge_item_id"]),
            r["delta"],
            str(r["unit"]),
            str(r["created_at"]),
        )
        for r in found
    ]


# ---------------------------------------------------------------------------
# Recording


class _LedgerWatch:
    """The movements each food had when the write began, and the items it created."""

    def __init__(self, household_id: str) -> None:
        self.household_id = household_id
        self.before: dict[str, set[str]] = {}
        # Foods of recorded fridge rows that have no baseline yet.
        self.need: set[str] = set()
        self.inserted: set[str] = set()


class SnapshotRecorder:
    """What a destructive write is handed to name the rows it changes.

    Call the ``capture_*`` methods before the write: they read the rows as they are.
    ``deleted``/``updated`` take rows the write already read itself. A row recorded
    twice with the same op keeps its first before-image.
    """

    def __init__(self, tx: Tx, household_id: str) -> None:
        self.tx = tx
        self.changes: list[Change] = []
        self._seen: set[str] = set()
        self._watch = _LedgerWatch(household_id)

    def _push(
        self, table: str, op: SnapshotOp, rows: Iterable[Mapping[str, Any]]
    ) -> int:
        _assert_table(table)
        added = 0
        for row in rows:
            key = agent_row_key(table, row)
            rid = f"{op}:{table}:{key_string(table, key)}"
            if rid in self._seen:
                continue
            self._seen.add(rid)
            self.changes.append(Change(table, op, _json_row(row)))
            added += 1
            if table == "fridge_items" and op != "inserted":
                food = row.get("food_id")
                if isinstance(food, str) and food not in self._watch.before:
                    self._watch.need.add(food)
        return added

    async def _baseline(self, rows: Iterable[Mapping[str, Any]]) -> None:
        for row in rows:
            food = row.get("food_id")
            if not isinstance(food, str) or food in self._watch.before:
                continue
            movements = await _list_movements(self.tx, self._watch.household_id, food)
            self._watch.before[food] = {m.id for m in movements}
            self._watch.need.discard(food)

    def _inserted_rows(self, table: str, keys: Sequence[Mapping[str, Any]]) -> None:
        checked = [_checked_key(table, k) for k in keys]
        self._push(table, "inserted", checked)
        if table == "fridge_items":
            for key in checked:
                self._watch.inserted.add(key["id"])

    async def _capture_found(
        self,
        table: str,
        keys: Sequence[Mapping[str, Any]],
        op: Literal["deleted", "updated"],
    ) -> list[Row]:
        unique: dict[str, RowKey] = {}
        for key in keys:
            checked = _checked_key(table, key)
            unique[key_string(table, checked)] = checked
        if not unique:
            return []
        found = await read_rows(self.tx, table, list(unique.values()))
        self._push(table, op, found)
        if table == "fridge_items":
            await self._baseline(found)
        return found

    def deleted(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """These rows were deleted: pass them as they were before the delete."""
        self._push(table, "deleted", rows)

    def updated(self, table: str, before_rows: Sequence[Mapping[str, Any]]) -> None:
        """These rows were changed: pass them as they were before the change."""
        self._push(table, "updated", before_rows)

    def inserted(self, table: str, ids: Sequence[str]) -> None:
        """These rows were created by this action (tables keyed by ``id``)."""
        _assert_table(table)
        _id_only(table, "inserted_keys")
        self._inserted_rows(table, [{"id": i} for i in ids])

    def inserted_keys(self, table: str, keys: Sequence[Mapping[str, Any]]) -> None:
        _assert_table(table)
        self._inserted_rows(table, keys)

    async def capture_by_ids(
        self, table: str, ids: Sequence[str], op: Literal["deleted", "updated"]
    ) -> int:
        """Reads the rows with these ids as they are now and records them; returns
        how many it found (an id with no row is skipped). Before the write."""
        _assert_table(table)
        _id_only(table, "capture_by_keys")
        return len(await self._capture_found(table, [{"id": i} for i in ids], op))

    async def capture_by_keys(
        self,
        table: str,
        keys: Sequence[Mapping[str, Any]],
        op: Literal["deleted", "updated"],
    ) -> int:
        _assert_table(table)
        return len(await self._capture_found(table, keys, op))

    async def capture_cascade(
        self, table: str, keys: Sequence[Mapping[str, Any]]
    ) -> CascadeReport:
        """Records these rows as deleted, and every row their delete would take with
        it (deleted) or clear (updated), among the rows this session can see.
        ``uncaptured`` names the tables undo cannot restore: say so in the summary."""
        _assert_table(table)
        roots = await self._capture_found(table, keys, "deleted")
        if not roots:
            return CascadeReport(0, ())
        reached, uncaptured = await _cascade_rows(
            self.tx, table, [agent_row_key(table, r) for r in roots]
        )
        captured = len(roots)
        for item in reached:
            captured += self._push(item.table, item.op, [item.row])
            if item.table == "fridge_items" and item.op == "deleted":
                await self._baseline([item.row])
        return CascadeReport(captured, tuple(uncaptured))

    async def _record_after_images(self) -> None:
        """Every updated and inserted row as the write left it."""
        for table in AGENT_SNAPSHOT_TABLES:
            for op in ("updated", "inserted"):
                wanted = [c for c in self.changes if c.table == table and c.op == op]
                if not wanted:
                    continue
                found = await read_rows(
                    self.tx, table, [agent_row_key(table, c.row) for c in wanted]
                )
                by_key = {key_string(table, agent_row_key(table, r)): r for r in found}
                for change in wanted:
                    after = by_key.get(
                        key_string(table, agent_row_key(table, change.row))
                    )
                    if after is not None:
                        change.after = _json_row(after)
                    elif op == "updated":
                        raise TypeError(
                            f"A {table} row was recorded as updated but the write "
                            "removed it: record it as deleted"
                        )

    async def _collect_ledger(self) -> list[LedgerEntry]:
        """The stock movements the write added."""
        watch = self._watch
        if watch.need:
            raise TypeError(
                "A fridge item was recorded with deleted() or updated() before the "
                "write: use capture_by_ids or capture_by_keys, so its stock movements "
                "can be told from the ones the write adds"
            )
        entries: dict[str, LedgerEntry] = {}

        def add(m: _Movement) -> None:
            entries[m.id] = LedgerEntry(
                m.id, m.food_id, m.fridge_item_id, m.delta, m.unit
            )

        for food, ids in watch.before.items():
            for movement in await _list_movements(self.tx, watch.household_id, food):
                if movement.id not in ids:
                    add(movement)
        if watch.inserted:
            items = await read_rows(
                self.tx, "fridge_items", [{"id": i} for i in watch.inserted]
            )
            foods = dict.fromkeys(
                i["food_id"] for i in items if isinstance(i.get("food_id"), str)
            )
            for food in foods:
                for movement in await _list_movements(
                    self.tx, watch.household_id, food
                ):
                    if (
                        movement.fridge_item_id
                        and movement.fridge_item_id in watch.inserted
                    ):
                        add(movement)
        if not entries:
            return []
        own = await _movements_written_here(self.tx, list(entries))
        return [e for e in entries.values() if e.id in own]


async def agent_refusal(
    tx: Tx, household_id: str, person_id: str, role: str, tool: str
) -> AgentActionsDisabledError | None:
    """What the guard would say for this tool: the household's switch first, then the
    person's role, then their own switch; None when it would let the write run."""
    prefs = await tx.maybe_one(
        "select household_preferences as prefs from public.households where id = %s",
        (household_id,),
        "load agents switch",
    )
    raw = prefs["prefs"] if prefs else None
    if (
        isinstance(raw, dict)
        and cast(dict[str, Any], raw).get(AGENTS_DESTRUCTIVE_ALLOWED_KEY) is False
    ):
        return AgentActionsDisabledError("household_off")
    action = TOOL_ACTIONS.get(tool)
    if action is None:
        return AgentActionsDisabledError(
            "not_permitted", "That tool has no permission rule."
        )
    allowed = can(person_id, role, action)
    if isinstance(allowed, Denied):
        return AgentActionsDisabledError("not_permitted", allowed.reason)
    switch = await tx.maybe_one(
        "select agents_can_delete as allowed from public.household_members "
        "where household_id = %s and user_id = %s",
        (household_id, person_id),
        "load member agents switch",
    )
    # No membership row, or anything but a stored true: off.
    if not switch or switch["allowed"] is not True:
        return AgentActionsDisabledError("person_off")
    return None


async def with_agent_action[T](
    actor: GuardActor,
    tool: str,
    summary: str | Callable[[T], str],
    write: Callable[[SnapshotRecorder], Awaitable[T]],
    *,
    undoable: bool = True,
    now: datetime | None = None,
) -> tuple[T, AgentActionEntry]:
    """The guard every destructive agent write goes through (``withAgentAction``).

    In one transaction, as ``actor.db_actor``: the switches and the role are read
    (inside the transaction, so a switch turned Off a moment ago is seen) and refuse
    with ``AgentActionsDisabledError`` before the write runs; then the write, the
    after-images, the ledger and the ``agent_actions`` row. When ``write`` raises,
    nothing is written and nothing is recorded."""
    at = _truncate_ms(now or clock.now())
    async with run(actor.db_actor) as tx:
        refusal = await agent_refusal(
            tx, actor.household_id, actor.person_id, actor.role, tool
        )
        if refusal is not None:
            raise refusal
        recorder = SnapshotRecorder(tx, actor.household_id)
        result = await write(recorder)
        keep = undoable and len(recorder.changes) > 0
        ledger: list[LedgerEntry] = []
        if keep:
            # The guard's own finishing steps, kept off the recorder a write is given.
            await recorder._record_after_images()  # pyright: ignore[reportPrivateUsage]
            ledger = await recorder._collect_ledger()  # pyright: ignore[reportPrivateUsage]
        text = _stored_summary(summary(result) if callable(summary) else summary)
        snapshot = Snapshot(recorder.changes, ledger) if keep else None
        record = AgentActionRecord(
            id=new_id(),
            household_id=actor.household_id,
            member_id=actor.member_id,
            connection=actor.connection,
            tool=tool,
            summary=text or tool,
            destructive=True,
            snapshot=snapshot,
            undoable=keep,
            created_at=_iso_ms(at),
            undo_expires_at=_iso_ms(at + AGENT_UNDO_TTL),
            undone_at=None,
            undone_by=None,
        )
        try:
            await tx.execute(
                "insert into public.agent_actions (id, household_id, member_id, "
                "connection, tool, summary, destructive, snapshot, undoable, created_at, "
                "undo_expires_at, undone_at, undone_by) values (%s, %s, %s, %s, %s, %s, "
                "%s, %s::jsonb, %s, %s::timestamptz, %s::timestamptz, %s::timestamptz, %s)",
                (
                    record.id,
                    record.household_id,
                    record.member_id,
                    record.connection,
                    record.tool,
                    record.summary,
                    record.destructive,
                    Jsonb(js_json(snapshot.to_json())) if snapshot else None,
                    record.undoable,
                    record.created_at,
                    record.undo_expires_at,
                    None,
                    None,
                ),
            )
        except pg_errors.Error as err:
            raise _db_error("record an agent action", err) from err
    return result, agent_action_entry(record, at)


# ---------------------------------------------------------------------------
# run_destructive: the tool-facing guard


@dataclass(frozen=True, slots=True)
class ToolCaller:
    """Who called a tool: their actor, and the OAuth client the token was issued to."""

    actor: UserActor | HouseholdActor
    client: str | None = None

    @property
    def connection(self) -> str:
        """What the household's activity list calls this agent."""
        if isinstance(self.actor, HouseholdActor):
            return "household token"
        return self.client or "OAuth app"


@dataclass(frozen=True, slots=True)
class DestructiveWrite[T]:
    value: T
    # One line for the household's activity list.
    summary: str
    # False when the write changed nothing: no action is recorded, nothing said
    # about undo.
    changed: bool = True


@dataclass(frozen=True, slots=True)
class Refused:
    """The tool's whole result: an error that names the setting or the person."""

    result: ToolResult
    refused: Literal[True] = True


@dataclass(frozen=True, slots=True)
class Done[T]:
    value: T
    # The sentence to append to the tool's text; empty when nothing was recorded.
    undo: str
    refused: Literal[False] = False


type DestructiveRun[T] = Refused | Done[T]

type DestructiveWriteFn[T] = Callable[
    [SnapshotRecorder, str, Notify], Awaitable[DestructiveWrite[T]]
]


class NotAMemberError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("not a household member")


@dataclass(frozen=True, slots=True)
class Person:
    user_id: str
    role: str
    household_id: str


async def acting_person(actor: UserActor | HouseholdActor) -> Person:
    """Who the agent acts for: the signed-in member, or the owner for the household
    token. Their role caps what the agent may do."""
    async with run(actor) as tx:
        if isinstance(actor, HouseholdActor):
            owners = await tx.rows(
                "select user_id, role from public.household_members "
                "where household_id = %s and role = 'owner' order by display_name asc",
                (actor.household_id,),
            )
            if not owners:
                raise NotAMemberError
            return Person(str(owners[0]["user_id"]), "owner", actor.household_id)
        member = await tx.maybe_one(
            "select household_id, user_id, role from public.household_members "
            "where user_id = %s",
            (actor.user_id,),
            "load household membership",
        )
    if member is None:
        raise NotAMemberError
    return Person(
        str(member["user_id"]), str(member["role"]), str(member["household_id"])
    )


async def _display_name(actor: Actor, user_id: str, household_id: str) -> str | None:
    async with run(actor) as tx:
        found = await tx.rows(
            "select display_name from public.household_members "
            "where user_id::text = lower(%s) and household_id = %s",
            (user_id, household_id),
        )
    return (
        None
        if not found or found[0]["display_name"] is None
        else str(found[0]["display_name"])
    )


class _NothingChangedError(Exception):
    def __init__(self, value: object) -> None:
        super().__init__("nothing changed")
        self.value = value


async def run_destructive[T](
    caller: ToolCaller,
    tool: str,
    write: DestructiveWriteFn[T],
    *,
    target: str | None = None,
    others_action: str | None = None,
    joins_open_run: bool = False,
) -> DestructiveRun[T]:
    """Runs a destructive write through the household's agent-action guard.

    ``target`` is the person whose entries the call changes, when the tool resolves
    one: the call is refused when that is not the person the agent acts for, unless
    ``can`` grants ``others_action`` aimed at them. The write gets a ``notify`` that
    queues the household's event notifications; they are sent only after the guard's
    transaction has committed, so a write that is refused, raises or changes nothing
    sends none. It is refused inside an open ``run`` (``OpenTransactionError``): a
    nested call would join that transaction and flush before it commits.

    ``joins_open_run`` is the exception, for a tool whose guarded steps must commit
    or roll back together (TS's ``inTransaction`` around ``runDestructive``): the
    write and its record join the caller's open ``run`` and commit with it, and the
    caller rolls them back by raising, for a ``Refused`` step too. Such a write may
    not notify (``OpenTransactionError``): its events would go out before the
    caller commits. A step that changed nothing still records nothing."""
    if not joins_open_run:
        top_level_only(
            "run_destructive",
            "the write and its record would join the caller's transaction, and the "
            "notifications would go out before it commits.",
        )
    elif not in_transaction():
        raise OpenTransactionError(
            "run_destructive(joins_open_run=True) was called outside an open run(): "
            "open the caller's run first."
        )
    person = await acting_person(caller.actor)
    household_id = person.household_id
    if (
        target is not None
        and target.lower() != person.user_id.lower()
        and not (
            others_action is not None
            and can(
                person.user_id, person.role, others_action, Target(user_id=target)
            ).ok
        )
    ):
        name = await _display_name(caller.actor, target, household_id)
        return Refused(
            tool_error(
                other_person_refusal_text(
                    name, isinstance(caller.actor, HouseholdActor)
                )
            )
        )
    actor = GuardActor(
        household_id=household_id,
        member_id=caller.actor.user_id if isinstance(caller.actor, UserActor) else None,
        connection=caller.connection,
        person_id=person.user_id,
        role=person.role,
    )
    queue = NotifyQueue(notifier_for(caller.actor, household_id, person.user_id))

    async def guarded(rec: SnapshotRecorder) -> DestructiveWrite[T]:
        done = await write(rec, household_id, queue.notify)
        if joins_open_run and queue.held:
            raise OpenTransactionError(
                "run_destructive(joins_open_run=True): a write that joins the "
                "caller's run may not queue notifications; they would go out "
                "before the caller commits."
            )
        # Raising rolls the transaction back: a call that changed nothing leaves no
        # entry behind.
        if not done.changed:
            raise _NothingChangedError(done.value)
        return done

    try:
        done, entry = await with_agent_action(actor, tool, lambda d: d.summary, guarded)
    except _NothingChangedError as nothing:
        queue.discard()
        return Done(cast(T, nothing.value), "")
    except AgentActionsDisabledError as err:
        queue.discard()
        return Refused(tool_error(agent_refusal_text(err)))
    except BaseException:
        queue.discard()
        raise
    # The guard's transaction has committed.
    await queue.flush()
    return Done(done.value, agent_undo_hint(entry) or NOT_UNDOABLE_TEXT)


async def agent_may_run(actor: UserActor | HouseholdActor, tool: str) -> bool:
    """Whether the guard would let this person's agent run ``tool`` now."""
    person = await acting_person(actor)
    async with run(actor) as tx:
        refusal = await agent_refusal(
            tx, person.household_id, person.user_id, person.role, tool
        )
    return refusal is None


# ---------------------------------------------------------------------------
# Undo

type UndoStatus = Literal[
    "undone", "already_undone", "expired", "not_found", "not_undoable", "conflict"
]


@dataclass(frozen=True, slots=True)
class UndoResult:
    status: UndoStatus
    message: str


class _UndoRefusedError(Exception):
    def __init__(self, result: UndoResult) -> None:
        super().__init__(result.message)
        self.result = result


@dataclass(frozen=True, slots=True)
class RecipeProblem:
    code: str
    ingredient_id: str | None
    line: int | None
    message: str

    @property
    def key(self) -> str:
        return f"{self.code}:{self.ingredient_id or ''}:{self.line if self.line is not None else ''}"


@dataclass(frozen=True, slots=True)
class RecipeState:
    """A recipe as it is now, with the problems the recipe check finds in it."""

    name: str
    verification: str
    problems: tuple[RecipeProblem, ...]

    @property
    def is_draft(self) -> bool:
        return self.verification == "unverified"


type RecipeCheck = Callable[[Tx, str, str], Awaitable[RecipeState | None]]

_recipe_check: RecipeCheck | None = None


def install_recipe_check(check: RecipeCheck | None) -> None:
    """The recipes domain hands over its check (``verifyRecipe``) here.

    An undo that writes a recipe's row, ingredients or import row needs it to refuse
    one that would break a saved recipe or make it a draft again. Until the recipes
    domain is ported such an undo raises ``RecipeCheckUnavailableError`` rather than
    skip the check."""
    global _recipe_check
    _recipe_check = check


class RecipeCheckUnavailableError(RuntimeError):
    def __init__(self) -> None:
        super().__init__(
            "This change touches a recipe, and the recipe check is not installed: "
            "undo it from the app for now."
        )


@dataclass(slots=True)
class _Undoer:
    tx: Tx
    record: AgentActionRecord
    user_id: str
    now: datetime
    # A fridge item this undo put back, by food: the item a movement can name.
    restored_items: dict[str, str] = field(default_factory=lambda: {})
    # Foods the rows this undo wrote name, with the table of the first.
    food_refs: dict[str, str] = field(default_factory=lambda: {})
    # The food rows whose stored fallback this undo may put back, once every row is
    # back: ``(row key, the food as the action found it, the fallback columns it
    # left)``, the last ``None`` when the action never moved them (a merge moves them
    # only in the follow-up after it commits).
    fallbacks: list[tuple[Mapping[str, str], Row, Row | None]] = field(
        default_factory=lambda: []
    )


# Used with ``fullmatch`` only: Python's ``$`` also matches before a final newline.
_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I | re.A
)


async def undo_agent_action(
    household_id: str, user_id: str, action_id: str, *, now: datetime | None = None
) -> UndoResult:
    """Puts an action's rows back, all or nothing (``undoAgentAction``).

    ``user_id`` is who clicked Undo: the owner, or the member the agent acted as. The
    transaction starts as them; once that is settled, the put-back runs as the member
    the agent acted as (or the household). It is refused inside an open ``run``
    (``OpenTransactionError``): joined to the caller's transaction, a conflict could
    not roll back the rows already put back, and the caller's run would go on as the
    member the agent acted as."""
    top_level_only(
        "undo_agent_action",
        "a conflict could not roll back the rows already put back, and the caller's "
        "transaction would go on as the member the agent acted as.",
    )
    at = now or clock.now()
    undone: UndoResult
    foods_put_back: list[str]
    recipes_put_back: list[str]
    try:
        async with run(UserActor(user_id, household_id)) as tx:
            record = (
                await _lock_action(tx, household_id, action_id)
                if _UUID.fullmatch(action_id)
                else None
            )
            if record is None or not await _may_undo(tx, record, household_id, user_id):
                raise _UndoRefusedError(
                    UndoResult("not_found", UNDO_TEXTS["not_found"])
                )
            if record.undone_at:
                raise _UndoRefusedError(
                    UndoResult("already_undone", UNDO_TEXTS["already_undone"])
                )
            if _ms(at) >= _ms(record.undo_expires_at):
                raise _UndoRefusedError(UndoResult("expired", UNDO_TEXTS["expired"]))
            if not record.undoable or record.snapshot is None:
                raise _UndoRefusedError(
                    UndoResult("not_undoable", UNDO_TEXTS["not_undoable"])
                )
            # Who may undo is settled; what the rows can take back is the acting
            # member's to say, not the clicker's.
            await _act_as(tx, record.household_id, record.member_id)
            undoer = _Undoer(tx, record, user_id, at)
            snapshot = record.snapshot
            changes = snapshot.changes

            async def replay() -> None:
                # The app's lock order (``domains/kitchen/repository.py``): the
                # recipes are held by now (``_lock_recipes``), then the foods, then
                # the kitchen rows. Every other row is written below, in the replay's
                # own order, once these are held.
                await _lock_foods(tx, record.household_id, snapshot)
                await _lock_kitchen_rows(tx, record.household_id, changes)
                for change in order_for_undo(changes):
                    await _replay_change(undoer, change)
                # Only once every row is back: a food the action itself archived is
                # live again by now.
                await _refuse_archived_foods(undoer)
                await _put_back_fallbacks(undoer)
                await _compensate_ledger(undoer)

            await _keep_saved_recipes_whole(tx, record, changes, replay)
            await tx.execute(
                "update public.agent_actions set undone_at = %s::timestamptz, "
                "undone_by = %s where id = %s",
                (_iso_ms(at), user_id, record.id),
            )
            undone = UndoResult("undone", UNDO_TEXTS["undone"] + record.summary)
            foods_put_back, recipes_put_back = _followed_by_undo(changes)
    except _UndoRefusedError as refused:
        return refused.result
    except AgentUndoConflictError as err:
        return UndoResult("conflict", str(err))
    # The rows are back and committed: the recipes whose future meals read them
    # follow, as they follow the write that was undone (a failure is logged there).
    actor = UserActor(user_id, household_id)
    # A food row put back (a merge undone brings the dropped food and its products
    # back) leaves the plain foods around it with fallbacks chosen for the merged
    # catalog: they are chosen again, as the merge did once it committed.
    await recipe_follow.after_food_write(
        actor,
        household_id,
        foods_put_back,
        refresh_fallbacks=any(c.table == "foods" for c in changes),
    )
    await recipe_follow.after_recipe_write(actor, household_id, recipes_put_back)
    return undone


# The column naming a recipe, on the tables whose rows decide what a recipe makes,
# and on the meal items that carry one (a meal put back brings its old snapshot).
_RECIPE_COLUMN = MappingProxyType(
    {
        "recipes": "id",
        "recipe_ingredients": "recipe_id",
        "recipe_variant_overrides": "recipe_id",
        "meal_items": "recipe_id",
    }
)


def _followed_by_undo(changes: Sequence[Change]) -> tuple[list[str], list[str]]:
    """The foods and the recipes whose rows an undo writes, as the recipes' future
    meals follow them: a food row put back and the foods the rows it writes name (a
    line's food, the plain food a product is filed under, a usual product), and the
    recipe a recipe, line, person's version row or meal item belongs to."""
    foods: list[object] = []
    recipes: list[object] = []
    for change in changes:
        for row in (change.row, change.after):
            if not row:
                continue
            if change.table == "foods":
                foods.append(row.get("id"))
            foods.extend(row.get(column) for column in _FOOD_REFERENCE_COLUMNS)
            recipe_column = _RECIPE_COLUMN.get(change.table)
            if recipe_column:
                recipes.append(row.get(recipe_column))
    return (
        [i for i in dict.fromkeys(foods) if isinstance(i, str) and i],
        [i for i in dict.fromkeys(recipes) if isinstance(i, str) and i],
    )


def _foods_to_lock(snapshot: Snapshot) -> list[str]:
    """The food rows an undo writes or locks, in ascending id: the foods it puts
    columns back on or removes, the foods named by the rows it puts back (a deleted
    row's, and an updated row's old ones: the replay locks those once every row is
    back, to refuse one archived since), and the foods whose stock it corrects
    (``_compensate_ledger`` files a movement under each)."""
    wanted: set[object] = {entry.food_id for entry in snapshot.ledger}
    for change in snapshot.changes:
        if change.table == "foods" and change.op != "deleted":
            wanted.add(change.row.get("id"))
        if change.op == "deleted":
            wanted.update(change.row.get(column) for column in _FOOD_REFERENCE_COLUMNS)
        if change.op == "updated" and change.after is not None:
            wanted.update(
                column.before
                for column in changed_columns(change.table, change.row, change.after)
                if isinstance(column, ValueChange)
                and column.column in _FOOD_LOCK_COLUMNS
            )
    return sorted(i for i in wanted if isinstance(i, str) and _UUID.fullmatch(i))


async def _lock_foods(tx: Tx, household_id: str, snapshot: Snapshot) -> None:
    """Every food row the undo writes or locks, ``for update``, up front in ascending
    id: the order every other write takes foods in (``FoodsStore.lock_foods``). The
    replay would take them in the order the action recorded them, so an undo holding
    one food and waiting for a lower one could deadlock with a write that holds the
    lower one and waits for the first (a sync step copying OFF's changes onto both).
    ``for update`` is the strength ``_refuse_archived_foods`` asks for, so it is never
    raised later. A row that is gone is left to the replay, which reads it again under
    the same rules."""
    row_id = ""
    try:
        for row_id in _foods_to_lock(snapshot):
            await tx.execute(
                "select 1 from public.foods where id = %s and household_id = %s "
                "for update",
                (row_id, household_id),
            )
    except pg_errors.Error as err:
        raise (
            _not_allowed(err, "foods", {"id": row_id})
            or _db_error("lock rows for an undo", err)
        ) from err


# Kitchen's one lock order (``domains/kitchen/repository.py``, above ``lock_places``):
# fridge items, then places or stores, then grocery lines, each by id.
_KITCHEN_LOCK_ORDER: tuple[tuple[str, LiteralString], ...] = (
    (
        "fridge_items",
        "select 1 from public.fridge_items where id = %s and household_id = %s "
        "for update",
    ),
    (
        "fridge_locations",
        "select 1 from public.fridge_locations where id = %s and household_id = %s "
        "for update",
    ),
    (
        "grocery_stores",
        "select 1 from public.grocery_stores where id = %s and household_id = %s "
        "for update",
    ),
    (
        "grocery_lines",
        "select 1 from public.grocery_lines where id = %s and household_id = %s "
        "for update",
    ),
)


def _kitchen_rows_to_lock(changes: Sequence[Change]) -> dict[str, set[str]]:
    """The kitchen rows an undo writes: those it puts columns back on or removes,
    and the items a line it puts back names (that write key-shares the item)."""
    wanted: dict[str, set[str]] = {table: set() for table, _ in _KITCHEN_LOCK_ORDER}
    for change in changes:
        if change.table not in wanted:
            continue
        row_id = change.row.get("id")
        if change.op != "deleted" and isinstance(row_id, str):
            wanted[change.table].add(row_id)
        if change.table == "grocery_lines":
            source = change.row.get("source_fridge_item_id")
            if isinstance(source, str):
                wanted["fridge_items"].add(source)
    return wanted


async def _lock_kitchen_rows(
    tx: Tx, household_id: str, changes: Sequence[Change]
) -> None:
    """Every kitchen row the undo writes, locked up front in kitchen's one order, so
    an undo never holds a line while it waits for an item (a bulk put-away holds
    the item and waits for the line). The replay then reads each row again under
    its lock. Rows of other tables keep the replay's own order."""
    wanted = _kitchen_rows_to_lock(changes)
    try:
        for table, query in _KITCHEN_LOCK_ORDER:
            for row_id in sorted(i for i in wanted[table] if _UUID.fullmatch(i)):
                await tx.execute(query, (row_id, household_id))
    except pg_errors.Error as err:
        raise _db_error("lock rows for an undo", err) from err


async def _lock_action(
    tx: Tx, household_id: str, action_id: str
) -> AgentActionRecord | None:
    try:
        row = await tx.maybe_one(
            "select id, household_id, member_id, connection, tool, summary, destructive, "
            "snapshot, undoable, created_at, undo_expires_at, undone_at, undone_by "
            "from public.agent_actions where id = %s and household_id = %s for update",
            (action_id, household_id),
            "load an agent action",
        )
    except pg_errors.Error as err:
        raise _db_error("load an agent action", err) from err
    return agent_action_from_row(row) if row else None


async def _may_undo(
    tx: Tx, record: AgentActionRecord, household_id: str, user_id: str
) -> bool:
    if record.household_id != household_id:
        return False
    if record.member_id is not None and record.member_id == user_id:
        return True
    found = await tx.rows(
        "select user_id from public.household_members "
        "where household_id = %s and user_id = %s and role = 'owner'",
        (household_id, user_id),
    )
    return len(found) > 0


def _recipes_touched(changes: Sequence[Change]) -> list[str]:
    ids: set[str] = set()
    for change in changes:
        if change.table == "recipes":
            column = "id"
        elif change.table in ("recipe_ingredients", "recipe_imports"):
            column = "recipe_id"
        else:
            continue
        for row in (change.row, change.after):
            value = row.get(column) if row else None
            if isinstance(value, str) and value:
                ids.add(value.lower())
    return sorted(ids)


async def _lock_recipe(tx: Tx, household_id: str, recipe_id: str) -> None:
    """The align lock shared, then the recipe row: the order every recipe edit takes."""
    try:
        await advisory_xact_lock_shared(tx, f"recipe-align:{recipe_id.lower()}")
        if _UUID.fullmatch(recipe_id):
            await tx.execute(
                "select id from public.recipes where id = %s::uuid and household_id = %s "
                "for no key update",
                (recipe_id, household_id),
            )
    except pg_errors.Error as err:
        raise _db_error("lock recipe", err) from err


# The tables whose rows name a recipe the undo files them under but does not edit.
_FILED_UNDER_A_RECIPE = ("recipe_portions", "recipe_variant_overrides", "meal_items")


async def _lock_recipes(
    tx: Tx, household_id: str, edited: Sequence[str], changes: Sequence[Change]
) -> None:
    """The edit lock of each recipe the undo edits, and a key-share lock on each one
    that a portion, version row or meal item it puts back names (what the foreign key
    takes), in one pass by id, before any food. A recipe's delete holds the recipe and
    then its foods, and a bulk delete holds its recipes by id, so an undo that took a
    food first, or the named recipes after the edited ones, could deadlock with
    either. A recipe that is gone locks nothing: the replay refuses its row."""
    named = {
        value.lower()
        for change in changes
        if change.op == "deleted"
        and change.table in _FILED_UNDER_A_RECIPE
        and isinstance(value := change.row.get("recipe_id"), str)
        and _UUID.fullmatch(value)
    }
    for recipe_id in sorted(named.union(edited)):
        if recipe_id in edited:
            await _lock_recipe(tx, household_id, recipe_id)
            continue
        try:
            await tx.execute(
                "select 1 from public.recipes where id = %s and household_id = %s "
                "for key share",
                (recipe_id, household_id),
            )
        except pg_errors.Error as err:
            raise _db_error("lock recipe", err) from err


async def _keep_saved_recipes_whole(
    tx: Tx,
    record: AgentActionRecord,
    changes: Sequence[Change],
    write: Callable[[], Awaitable[None]],
) -> None:
    """Runs the undo's writes once the recipes are locked (``_lock_recipes``), before
    any food, and refuses, as a conflict, one that would add a check problem to a
    saved recipe or make it a draft again."""
    ids = _recipes_touched(changes)
    if not ids:
        await _lock_recipes(tx, record.household_id, ids, changes)
        await write()
        return
    check = _recipe_check
    if check is None:
        raise RecipeCheckUnavailableError
    await _lock_recipes(tx, record.household_id, ids, changes)
    saved: dict[str, set[str]] = {}
    for recipe_id in ids:
        was = await check(tx, record.household_id, recipe_id)
        if was is not None and not was.is_draft:
            saved[recipe_id] = {p.key for p in was.problems}
    await write()
    for recipe_id, had in saved.items():
        now = await check(tx, record.household_id, recipe_id)
        if now is None:
            continue
        if now.is_draft:
            raise _UndoRefusedError(
                UndoResult(
                    "conflict",
                    f"{now.name} is saved, and undoing this would make it a draft again.",
                )
            )
        added = [p for p in now.problems if p.key not in had]
        if added:
            raise _UndoRefusedError(
                UndoResult(
                    "conflict",
                    f"{now.name} is saved, and undoing this would break it: "
                    + " ".join(p.message for p in added),
                )
            )


_STOCK_COLUMNS = ("food_id", "amount")
_FOOD_REFERENCE_COLUMNS = ("food_id", "generic_food_id", "usual_product_id")
# What an undo locks up front on a row it updates: the foods the row named before, and
# the product a plain food's stored fallback named (putting the three fallback columns
# back takes a key lock on it, which comes in id order with the rest).
_FOOD_LOCK_COLUMNS = (
    *_FOOD_REFERENCE_COLUMNS,
    "fallback_product_id",
)


def _note_food_reference(undoer: _Undoer, table: str, food_id: object) -> None:
    if isinstance(food_id, str) and food_id not in undoer.food_refs:
        undoer.food_refs[food_id] = table


async def _refuse_when_used_since(
    undoer: _Undoer, current: Mapping[str, Any], changed: Sequence[ColumnChange]
) -> None:
    """A fridge item's food or amount is not put back once stock movements were
    written for it after the action."""
    if not any(
        isinstance(c, ValueChange) and c.column in _STOCK_COLUMNS for c in changed
    ):
        return
    food_id = current.get("food_id")
    item_id = current.get("id")
    if not isinstance(food_id, str) or not isinstance(item_id, str):
        return
    record = undoer.record
    snapshot = record.snapshot
    known = {e.id for e in snapshot.ledger} if snapshot else set[str]()
    for change in snapshot.changes if snapshot else []:
        if change.table == "stock_movements":
            known.add(str(change.row.get("id")))
    started = _ms(record.created_at)
    movements = await _list_movements(
        undoer.tx, record.household_id, food_id, record.created_at
    )
    if not any(
        m.fridge_item_id == item_id
        and m.id not in known
        and _ms(m.created_at) > started
        for m in movements
    ):
        return
    foods = await read_rows(undoer.tx, "foods", [{"id": food_id}])
    name = foods[0].get("name") if foods else None
    row = {**current, "name": name} if isinstance(name, str) else current
    raise AgentUndoConflictError(Conflict("used"), "fridge_items", row)


async def _refuse_archived_foods(undoer: _Undoer) -> None:
    """Refuses an undo that would leave a row on a food archived after the action
    began (merged away since); one archived before it is what the row pointed at."""
    if not undoer.food_refs:
        return
    found = await read_rows(
        undoer.tx, "foods", [{"id": i} for i in undoer.food_refs], lock=True
    )
    started = _ms(undoer.record.created_at)
    for food in found:
        if food.get("archived_at") is None:
            continue
        # Not provably before the action means after it.
        if _ms(food["archived_at"]) <= started:
            continue
        food_id = str(food["id"])
        raise AgentUndoConflictError(
            Conflict("missing_reference", referenced_table="foods"),
            undoer.food_refs[food_id],
            {"id": food_id},
        )


def _with_live_draft_expiry(table: str, row: Row, now: datetime) -> Row:
    """A draft brought back with its expiry passed gets a fresh week from now."""
    if table != "recipes" or row.get("verification") != "unverified":
        return row
    expires = _ms(row.get("draft_expires_at"))
    if expires > _ms(now):
        return row
    return {**row, "draft_expires_at": _iso_ms(now + timedelta(days=RECIPE_DRAFT_DAYS))}


async def _replay_change(undoer: _Undoer, change: Change) -> None:
    tx = undoer.tx
    table, row = change.table, change.row
    key = agent_row_key(table, row)
    if change.op == "deleted":
        await _insert_row(tx, table, _with_live_draft_expiry(table, row, undoer.now))
        for column in _FOOD_REFERENCE_COLUMNS:
            _note_food_reference(undoer, table, row.get(column))
        food = row.get("food_id")
        if (
            table == "fridge_items"
            and isinstance(food, str)
            and food not in undoer.restored_items
        ):
            undoer.restored_items[food] = key["id"]
        return
    if change.op == "updated":
        current_rows = await read_rows(tx, table, [key], lock=True)
        if not current_rows:
            raise AgentUndoConflictError(Conflict("gone"), table, row)
        current = current_rows[0]
        # Only the columns the action changed are this undo's to put back, and only
        # while they still hold what the write left.
        changed = (
            changed_columns(table, row, change.after)
            if change.after is not None
            else None
        )
        own, moved = list(changed or []), False
        if changed is not None:
            own, moved = _split_derived(table, changed)
        if changed is None or not _still_as_the_write_left_it(current, own):
            raise AgentUndoConflictError(Conflict("changed"), table, current)
        if table == "fridge_items":
            await _refuse_when_used_since(undoer, current, changed)
        if not await _replace_columns(tx, table, key, restore_patch(own)):
            raise AgentUndoConflictError(Conflict("gone"), table, row)
        if table in _DERIVED_COLUMNS and (
            moved or row.get("fallback_off_code") is not None
        ):
            undoer.fallbacks.append(
                (
                    key,
                    row,
                    _derived_of(table, change.after)
                    if moved and change.after is not None
                    else None,
                )
            )
        for column in own:
            if (
                isinstance(column, ValueChange)
                and column.column in _FOOD_REFERENCE_COLUMNS
            ):
                _note_food_reference(undoer, table, column.before)
        return
    current_rows = await read_rows(tx, table, [key], lock=True)
    if not current_rows:
        return
    current = current_rows[0]
    # A row a person edited since is theirs now, not the agent's to remove.
    if change.after is not None and not _unchanged_since(table, current, change.after):
        raise AgentUndoConflictError(Conflict("changed"), table, current)
    # Never lean on a cascade or a set-null: whatever was added to this row, or
    # pointed at it, since would go with it.
    by = await _referencing_rows(tx, table, key)
    if by:
        raise AgentUndoConflictError(Conflict("in_use", by=tuple(by)), table, current)
    await _delete_row(tx, table, key)


def _derived_of(table: str, row: Mapping[str, Any]) -> Row:
    return {c: row.get(c) for c in _DERIVED_COLUMNS[table]}


async def _put_back_fallbacks(undoer: _Undoer) -> None:
    """The fallback columns of the food rows this undo wrote, once every row is back.

    The three are one unit (``_DERIVED_COLUMNS``), put back whole or not at all:

    - what the action itself moved goes back to what it found only when the food
      still holds the pick the action left (the same product, or the same Open Food
      Facts code, whose document a sync may have rewritten since), and the product it
      names, if any, is live and filed under the food;
    - the Open Food Facts pair the food held before goes back whenever the food holds
      none now, whether or not the action moved it. A merge moves the three only in
      the follow-up after it commits, so the action's own record shows nothing
      changed, and a pick whose row is gone from the copy cannot be chosen again: the
      pair is the last numbers the food had. The refresh that follows the undo then
      chooses again, and a live product still wins; a pick held now (a sync stored a
      better one) is left alone.

    An Open Food Facts pair never goes back to a food that has all four macros now and
    had not when the action found it: a scan or an edit since gave it numbers, and
    those ended the pick (``let_go_of_a_pick_over_numbers`` in the foods service).

    Otherwise all three stay as they are. So the action's own columns never wait on a
    sync or a new product, and the row never holds a mix of two picks or a product
    that is gone."""
    tx = undoer.tx
    for key, before, left in undoer.fallbacks:
        found = _derived_of("foods", before)
        current = await read_rows(tx, "foods", [key], lock=True)
        if not current:
            continue
        if (
            found["fallback_off_code"] is not None
            and _has_four_macros(current[0])
            and not _has_four_macros(before)
        ):
            continue
        if left is not None and all(
            canonical(current[0].get(c)) == canonical(left[c]) for c in _PICK_COLUMNS
        ):
            product = found["fallback_product_id"]
            live = product is None or (
                await tx.maybe_one(
                    "select 1 as live from public.foods where id = %s "
                    "and household_id = %s and generic_food_id = %s "
                    "and archived_at is null",
                    (product, undoer.record.household_id, key["id"]),
                    "load food",
                )
                is not None
            )
            if live:
                await _replace_columns(tx, "foods", key, RestorePatch(found, {}))
                continue
        if found["fallback_off_code"] is None:
            continue
        if current[0].get("fallback_off_code") is not None:
            continue
        await _replace_columns(
            tx,
            "foods",
            key,
            RestorePatch({**found, "fallback_product_id": None}, {}),
        )


def _round_delta(amount: float) -> float:
    """``Math.round(amount * 1e6) / 1e6``: halves round up, as in JavaScript. A whole
    number comes back as an ``int``, so it is stored as ``2`` and not ``2.0``."""
    rounded = math_round(amount * 1e6) / 1e6
    return int(rounded) if rounded == int(rounded) else rounded


async def _compensate_ledger(undoer: _Undoer) -> None:
    """The opposite of every stock movement the action wrote, one ``adjust`` per food
    and unit, so the ledger goes back to where the action found it."""
    tx, record = undoer.tx, undoer.record
    entries = record.snapshot.ledger if record.snapshot else []
    groups: dict[str, tuple[str, str, list[float], list[str]]] = {}
    for entry in entries:
        group_key = json.dumps([entry.food_id, entry.unit])
        group = groups.setdefault(group_key, (entry.food_id, entry.unit, [], []))
        group[2].append(entry.delta)
        if entry.fridge_item_id:
            group[3].append(entry.fridge_item_id)
    for food_id, unit, deltas, item_ids in groups.values():
        total = 0.0
        for delta in deltas:
            total += delta
        delta = _round_delta(-total)
        if delta == 0:
            continue
        food = await tx.maybe_one(
            "select id, archived_at from public.foods where household_id = %s and id = %s",
            (record.household_id, food_id),
            "load food",
        )
        if food is None or food.get("archived_at") is not None:
            raise AgentUndoConflictError(
                Conflict("missing_reference", referenced_table="foods"),
                "stock_movements",
                {"id": food_id},
            )
        items = (
            await read_rows(
                tx, "fridge_items", [{"id": i} for i in dict.fromkeys(item_ids)]
            )
            if item_ids
            else []
        )
        item = str(items[0]["id"]) if items else undoer.restored_items.get(food_id)
        try:
            await tx.execute(
                "insert into public.stock_movements (id, household_id, food_id, "
                "fridge_item_id, delta, unit, reason, grocery_line_id, recipe_id, "
                "meal_id, actor_user_id, created_at) values (%s, %s, %s, %s, %s, %s, "
                "'adjust', null, null, null, %s, %s::timestamptz)",
                (
                    new_id(),
                    record.household_id,
                    food_id,
                    item,
                    delta,
                    unit,
                    undoer.user_id,
                    _iso_ms(undoer.now),
                ),
            )
        except pg_errors.Error as err:
            raise _db_error("record stock movement", err) from err


# ---------------------------------------------------------------------------
# The activity list and the purge


async def list_agent_actions(
    actor: UserActor, *, limit: int, now: datetime | None = None
) -> list[AgentActionEntry]:
    """The household's activity, newest first."""
    at = now or clock.now()
    if actor.household_id is None:
        return []
    async with run(actor) as tx:
        found = await tx.rows(
            "select id, household_id, member_id, connection, tool, summary, destructive, "
            "snapshot, undoable, created_at, undo_expires_at, undone_at, undone_by "
            "from public.agent_actions where household_id = %s "
            "order by created_at desc, id desc limit %s",
            (actor.household_id, max(1, int(limit))),
        )
    return [agent_action_entry(agent_action_from_row(r), at) for r in found]


async def purge_expired_snapshots(now: datetime | None = None) -> int:
    """Nulls the snapshots whose 24 hours are over; the entries stay as history."""
    at = now or clock.now()
    async with run(SystemActor()) as tx:
        purged = await tx.rows(
            "update public.agent_actions set snapshot = null "
            "where snapshot is not null and undo_expires_at < %s::timestamptz "
            "returning id",
            (_iso_ms(at),),
        )
    return len(purged)
