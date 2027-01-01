"""SQL for ``notifications`` (``apps/server/src/db/notifications.ts``).

A household-scoped call runs as the caller's actor, so row level security draws the
household boundary, and every statement names its household besides. ``list_for_sweep``
and ``delete_many`` take no household: they are the sweep's, run as the system.

An id that is not a uuid names no row (as in TS), rather than failing the query on a
cast.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from psycopg import sql
from psycopg.types.json import Jsonb

from foodable_api.core.db import Tx, failing_as
from foodable_api.core.js_number import js_json

COLUMNS = (
    "id, household_id, recipient_user_id, kind, bucket, source, notice_key, "
    "subject_kind, subject_id, actor_user_id, payload, created_at, read_at, "
    "snoozed_until, snoozed_by, dismissed_at, dismissed_by, resolved_at"
)
_COLS = sql.SQL(COLUMNS)
# The state columns a patch may set, in TS's order (``PATCH_COLUMNS``).
PATCH_COLUMNS: tuple[str, ...] = (
    "read_at",
    "snoozed_until",
    "snoozed_by",
    "dismissed_at",
    "dismissed_by",
    "resolved_at",
)
_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z",
    re.IGNORECASE | re.ASCII,
)

type Row = dict[str, Any]


def is_uuid(value: str) -> bool:
    return _UUID.fullmatch(value) is not None


def _uuids(ids: Sequence[str]) -> list[str]:
    return [i for i in ids if is_uuid(i)]


async def list_for_household(tx: Tx, household_id: str) -> list[Row]:
    with failing_as("list notifications"):
        return await tx.rows(
            sql.SQL(
                "select {} from public.notifications where household_id = %s::uuid "
                "order by created_at, id"
            ).format(_COLS),
            (household_id,),
        )


async def list_open_conditions(tx: Tx, household_id: str) -> list[Row]:
    with failing_as("list open notifications"):
        return await tx.rows(
            sql.SQL(
                "select {} from public.notifications where household_id = %s::uuid "
                "and source = 'condition' and resolved_at is null "
                "order by created_at, id"
            ).format(_COLS),
            (household_id,),
        )


async def list_for_recipient(tx: Tx, household_id: str, user_id: str) -> list[Row]:
    with failing_as("list a person's notifications"):
        return await tx.rows(
            sql.SQL(
                "select {} from public.notifications where household_id = %s::uuid "
                "and recipient_user_id = %s::uuid order by created_at, id"
            ).format(_COLS),
            (household_id, user_id),
        )


async def has_unread(
    tx: Tx,
    household_id: str,
    user_id: str,
    now_iso: str,
    enabled: Sequence[str],
    locked: Sequence[str],
) -> bool:
    with failing_as("check for unread notifications"):
        row = await tx.one(
            "select exists (select 1 from public.notifications n "
            "where n.household_id = %s::uuid and n.recipient_user_id = %s::uuid "
            "and n.resolved_at is null and n.dismissed_at is null "
            "and n.kind = any(%s::text[]) "
            "and (n.snoozed_until is null "
            "or date_trunc('milliseconds', n.snoozed_until) <= %s::timestamptz) "
            "and (n.read_at is null or date_trunc('milliseconds', n.read_at) "
            "< date_trunc('milliseconds', n.snoozed_until)) "
            "and (n.source <> 'condition' or n.kind = any(%s::text[]) "
            "or not exists (select 1 from public.notice_dismissals d "
            "where d.household_id = n.household_id "
            "and concat(d.code, '|', d.subject_kind, '|', d.subject_id, '|', d.related_key) "
            "= n.notice_key and (n.bucket <> 'personal' "
            "or d.dismissed_by = n.recipient_user_id)))) as unread",
            (household_id, user_id, list(enabled), now_iso, list(locked)),
            "check for unread notifications",
        )
    return bool(row["unread"])


async def get(tx: Tx, household_id: str, notification_id: str) -> Row | None:
    if not is_uuid(notification_id):
        return None
    with failing_as("get notification"):
        found = await tx.rows(
            sql.SQL(
                "select {} from public.notifications where household_id = %s::uuid "
                "and id = %s::uuid"
            ).format(_COLS),
            (household_id, notification_id),
        )
    return found[0] if found else None


async def insert_many(tx: Tx, rows: Sequence[Mapping[str, Any]]) -> list[Row]:
    """Inserts the rows, skipping one whose recipient already has an open row with
    its key (the partial unique index), in this batch or before."""
    if not rows:
        return []
    with failing_as("insert notifications"):
        return await tx.rows(
            sql.SQL(
                "insert into public.notifications ({cols}) select {cols} "
                "from jsonb_populate_recordset(null::public.notifications, %s::jsonb) "
                "where true on conflict (recipient_user_id, notice_key) "
                "where resolved_at is null do nothing returning {cols}"
            ).format(cols=_COLS),
            (Jsonb(js_json([dict(r) for r in rows])),),
        )


def _set_clause(patch: Mapping[str, str | None]) -> tuple[sql.Composable, list[Any]]:
    columns = [c for c in PATCH_COLUMNS if c in patch]
    clause = sql.SQL(", ").join(
        sql.SQL("{} = %s").format(sql.Identifier(c)) for c in columns
    )
    return clause, [patch[c] for c in columns]


async def update(
    tx: Tx, household_id: str, ids: Sequence[str], patch: Mapping[str, str | None]
) -> list[Row]:
    """Sets ``patch`` on the named rows (a column left out is not written, ``None``
    clears it); with nothing to set, reads them."""
    wanted = _uuids(ids)
    if not wanted:
        return []
    with failing_as("update notifications"):
        if not any(c in patch for c in PATCH_COLUMNS):
            return await tx.rows(
                sql.SQL(
                    "select {} from public.notifications where household_id = %s::uuid "
                    "and id = any(%s::uuid[]) order by created_at, id"
                ).format(_COLS),
                (household_id, wanted),
            )
        clause, values = _set_clause(patch)
        return await tx.rows(
            sql.SQL(
                "update public.notifications set {} where household_id = %s::uuid "
                "and id = any(%s::uuid[]) returning {}"
            ).format(clause, _COLS),
            (*values, household_id, wanted),
        )


async def update_payloads(
    tx: Tx, household_id: str, updates: Sequence[tuple[str, Mapping[str, Any]]]
) -> list[Row]:
    wanted = [{"id": i, "payload": p} for i, p in updates if is_uuid(i)]
    if not wanted:
        return []
    cols = sql.SQL(", ").join(sql.SQL("n.") + sql.SQL(c) for c in COLUMNS.split(", "))
    with failing_as("update notification payloads"):
        return await tx.rows(
            sql.SQL(
                "update public.notifications n set payload = u.payload "
                "from jsonb_to_recordset(%s::jsonb) as u(id uuid, payload jsonb) "
                "where n.household_id = %s::uuid and n.id = u.id returning {}"
            ).format(cols),
            (Jsonb(js_json(wanted)), household_id),
        )


_BY_KEY = (
    "household_id = %s::uuid and notice_key = %s and resolved_at is null "
    "and (not %s::boolean or dismissed_at is null) "
    "and (%s::timestamptz is null or not (snoozed_until is not null "
    "and snoozed_by is not null and snoozed_by = recipient_user_id "
    "and snoozed_until >= %s::timestamptz))"
)


async def update_open_by_key(
    tx: Tx,
    household_id: str,
    notice_key: str,
    patch: Mapping[str, str | None],
    *,
    skip_dismissed: bool = False,
    keep_own_snooze_from: str | None = None,
) -> list[Row]:
    """Every unresolved row with the key; ``skip_dismissed`` leaves a dismissed one,
    ``keep_own_snooze_from`` one its own person snoozed to that time or later."""
    where = (
        household_id,
        notice_key,
        skip_dismissed,
        keep_own_snooze_from,
        keep_own_snooze_from,
    )
    with failing_as("update notifications by key"):
        if not any(c in patch for c in PATCH_COLUMNS):
            return await tx.rows(
                sql.SQL(
                    "select {} from public.notifications where "  # noqa: S608 - fixed text
                    + _BY_KEY
                    + " order by created_at, id"
                ).format(_COLS),
                where,
            )
        clause, values = _set_clause(patch)
        return await tx.rows(
            sql.SQL(
                "update public.notifications set {} where "  # noqa: S608 - fixed text
                + _BY_KEY
                + " returning {}"
            ).format(clause, _COLS),
            (*values, *where),
        )


async def list_for_sweep(tx: Tx, before: str) -> list[Row]:
    with failing_as("list notifications to sweep"):
        return await tx.rows(
            sql.SQL(
                "select {} from public.notifications "
                "where (dismissed_at is not null and dismissed_at < %s::timestamptz) "
                "or (resolved_at is not null and resolved_at < %s::timestamptz) "
                "order by created_at, id"
            ).format(_COLS),
            (before, before),
        )


async def delete_many(tx: Tx, ids: Sequence[str]) -> int:
    wanted = _uuids(ids)
    if not wanted:
        return 0
    with failing_as("delete notifications"):
        gone = await tx.rows(
            "delete from public.notifications where id = any(%s::uuid[]) returning id",
            (wanted,),
        )
    return len(gone)


async def latest_weigh_ins(tx: Tx, household_id: str) -> list[Row]:
    """Each member who has logged weight, with the instant of their latest log
    (``liveWeighInStore``)."""
    with failing_as("list latest weigh-ins"):
        return await tx.rows(
            "select m.user_id, m.display_name, to_char(max(w.logged_at) "
            "at time zone 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') as last_logged_at "
            "from public.household_members m "
            "join public.weight_log w on w.user_id = m.user_id "
            "where m.household_id = %s::uuid "
            "group by m.user_id, m.display_name order by m.display_name, m.user_id",
            (household_id,),
        )
