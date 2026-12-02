"""Event notifications: what a write sends once it has committed (I10).

A port of ``apps/server/src/db/notify.ts`` and the event half of
``domain/notifications.ts``: an event writes one ``notifications`` row per member of
the household, except the person who acted (an agent's action counts as its person's)
and every member who turned the kind off, all under one ``event:<uuid>`` key.

``notifier_for`` binds the fan-out to a household and the person who acted and never
raises: the write it follows has already committed, and a missed notification must not
turn it into an error. A write inside a transaction (an agent's guarded delete) sends
through a ``NotifyQueue`` made for that one call and flushed only after the commit, so
a write that is refused, raises or changes nothing sends none.

The kinds are the TypeScript registry's (``domain/notification-kinds.ts``), without the
notice codes that feed the condition kinds: those belong to the notices domain.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Literal

from psycopg.types.json import Jsonb

from foodable_api.core import clock
from foodable_api.core.actor import Actor
from foodable_api.core.db import run
from foodable_api.core.ids import new_id as fresh_id
from foodable_api.core.js_number import js_json

logger = logging.getLogger("foodable.notify")

type NotificationSource = Literal["condition", "event"]
type NotificationBucket = Literal["personal", "household"]


@dataclass(frozen=True, slots=True)
class NotificationKind:
    id: str
    source: NotificationSource
    bucket: NotificationBucket
    default_on: bool
    # False for allergens: always on, no preference row, never dismissed.
    can_disable: bool


NOTIFICATION_KINDS: Mapping[str, NotificationKind] = MappingProxyType(
    {
        "allergens": NotificationKind(
            "allergens", "condition", "household", True, False
        ),
        "food_expiring": NotificationKind(
            "food_expiring", "condition", "household", True, True
        ),
        "running_low": NotificationKind(
            "running_low", "condition", "household", True, True
        ),
        "weigh_in_due": NotificationKind(
            "weigh_in_due", "condition", "personal", True, True
        ),
        "recipe_changes": NotificationKind(
            "recipe_changes", "event", "household", False, True
        ),
        "week_plan_changes": NotificationKind(
            "week_plan_changes", "event", "household", False, True
        ),
        "new_usuals": NotificationKind("new_usuals", "event", "household", False, True),
    }
)


@dataclass(frozen=True, slots=True)
class NotificationEvent:
    kind: str
    # Sentence parameters, names frozen at write time.
    payload: Mapping[str, Any] = field(default_factory=lambda: {})
    subject_kind: str | None = None
    subject_id: str | None = None
    # One id for the whole fan-out; made when left out.
    event_id: str | None = None


@dataclass(frozen=True, slots=True)
class Member:
    user_id: str
    role: str


@dataclass(frozen=True, slots=True)
class Pref:
    user_id: str
    kind: str
    enabled: bool


type Notify = Callable[[NotificationEvent], Awaitable[None]]


def _iso_ms(at: datetime) -> str:
    """``Date.prototype.toISOString``: UTC, milliseconds, ``Z``."""
    utc = at.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def kind_enabled(prefs: Sequence[Pref], kind: str) -> bool:
    """Whether a person gets ``kind``: the registry default unless they have a row.
    ``prefs`` are one person's rows. Allergens is on whatever a row says."""
    spec = NOTIFICATION_KINDS[kind]
    if not spec.can_disable:
        return True
    for pref in prefs:
        if pref.kind == kind:
            return pref.enabled
    return spec.default_on


def fan_out_event(
    *,
    household_id: str,
    event: NotificationEvent,
    actor_user_id: str | None,
    members: Sequence[Member],
    prefs: Sequence[Pref],
    now: datetime,
    new_id: Callable[[], str] = fresh_id,
) -> list[dict[str, Any]]:
    """The rows an event writes, as ``notifications`` columns (``fanOutEvent``)."""
    spec = NOTIFICATION_KINDS[event.kind]
    if spec.source != "event":
        raise ValueError(f"{event.kind} is a condition, not an event")
    notice_key = f"event:{event.event_id or fresh_id()}"
    created_at = _iso_ms(now)
    rows: list[dict[str, Any]] = []
    for member in members:
        if member.user_id == actor_user_id:
            continue
        own = [p for p in prefs if p.user_id == member.user_id]
        if not kind_enabled(own, event.kind):
            continue
        rows.append(
            {
                "id": new_id(),
                "household_id": household_id,
                "recipient_user_id": member.user_id,
                "kind": event.kind,
                "bucket": spec.bucket,
                "source": "event",
                "notice_key": notice_key,
                "subject_kind": event.subject_kind,
                "subject_id": event.subject_id,
                "actor_user_id": actor_user_id,
                "payload": dict(event.payload),
                "created_at": created_at,
                "read_at": None,
                "snoozed_until": None,
                "snoozed_by": None,
                "dismissed_at": None,
                "dismissed_by": None,
                "resolved_at": None,
            }
        )
    return rows


async def notify_household(
    actor: Actor,
    household_id: str,
    event: NotificationEvent,
    actor_user_id: str | None,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Writes the rows an event makes, in one transaction as ``actor``; raises when a
    read or the insert fails (``notifier_for`` is the caller that must not)."""
    async with run(actor) as tx:
        members = [
            Member(str(row["user_id"]), str(row["role"]))
            for row in await tx.rows(
                "select user_id, role from public.household_members "
                "where household_id = %s order by display_name asc",
                (household_id,),
            )
        ]
        prefs = [
            Pref(str(row["user_id"]), str(row["kind"]), bool(row["enabled"]))
            for row in await tx.rows(
                "select user_id, kind, enabled from public.notification_prefs "
                "where household_id = %s::uuid order by user_id, kind",
                (household_id,),
            )
        ]
        rows = fan_out_event(
            household_id=household_id,
            event=event,
            actor_user_id=actor_user_id,
            members=members,
            prefs=prefs,
            now=now or clock.now(),
        )
        if not rows:
            return []
        # The partial unique index is the guard: a row whose recipient already has an
        # open row with its key is skipped, as the TypeScript insert does.
        return await tx.rows(
            "insert into public.notifications (id, household_id, recipient_user_id, "
            "kind, bucket, source, notice_key, subject_kind, subject_id, actor_user_id, "
            "payload, created_at, read_at, snoozed_until, snoozed_by, dismissed_at, "
            "dismissed_by, resolved_at) "
            "select id, household_id, recipient_user_id, kind, bucket, source, "
            "notice_key, subject_kind, subject_id, actor_user_id, payload, created_at, "
            "read_at, snoozed_until, snoozed_by, dismissed_at, dismissed_by, "
            "resolved_at "
            "from jsonb_populate_recordset(null::public.notifications, %s::jsonb) "
            "where true "
            "on conflict (recipient_user_id, notice_key) where resolved_at is null "
            "do nothing "
            "returning id, recipient_user_id, kind, notice_key",
            (Jsonb(js_json(rows)),),
        )


def notifier_for(actor: Actor, household_id: str, actor_user_id: str | None) -> Notify:
    """A ``Notify`` for one household and the person who acted. A failure is logged
    and swallowed."""

    async def notify(event: NotificationEvent) -> None:
        try:
            await notify_household(actor, household_id, event, actor_user_id)
        except Exception as err:
            logger.error(
                "[notifications] household=%s %s event failed: %s",
                household_id[:8],
                event.kind,
                err,
            )

    return notify


class NotifyQueue:
    """Events held for one call, one transaction (``createNotifyQueue``).

    Nothing is sent until ``flush``, which the caller runs only once the transaction
    has committed. Make one per call, never share one: a batch of tool calls runs
    concurrently, and each call's events are its own.
    """

    def __init__(self, deliver: Notify) -> None:
        self._deliver = deliver
        self._held: list[NotificationEvent] = []

    async def notify(self, event: NotificationEvent) -> None:
        self._held.append(event)

    @property
    def held(self) -> tuple[NotificationEvent, ...]:
        return tuple(self._held)

    async def flush(self) -> None:
        """Sends what is held, in order, and empties the queue."""
        events, self._held = self._held, []
        for event in events:
            try:
                await self._deliver(event)
            except Exception as err:
                logger.error("[notifications] %s event failed: %s", event.kind, err)

    def discard(self) -> None:
        """Drops what is held (the transaction rolled back)."""
        self._held = []
