"""Request rate limits and auth bans, shared by every replica through Postgres.

A port of ``apps/server/src/rate-limit.ts`` and ``src/db/rate-limits.ts`` over the
same tables (``rate_limit_buckets``, ``auth_bans``) and the same advisory-lock keys
(``rate_limit:<key>``), so the Bun server and the api count against one window while
both run. The rules are pure functions; ``RateLimiter`` applies them in Postgres,
reading the time from Postgres so replicas with skewed clocks agree (a test pins it).

Buckets fail open (a database blip must not take sign-in down); bans fail closed
(``BanStoreUnavailableError``), so a broken store never reads as "not banned".
"""

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from psycopg import sql

from foodable_api.core.actor import SystemActor
from foodable_api.core.db import Tx, advisory_xact_lock, run

logger = logging.getLogger("foodable.rate_limit")

WINDOW_MS = 60_000
# Per user, for authenticated MCP traffic.
LIMIT_PER_WINDOW = 60
# Per user, the household app's log search (it may call Open Food Facts).
WEB_SEARCH_LIMIT_PER_WINDOW = 120
# Per IP, the unauthenticated OAuth and sign-in endpoints.
AUTH_LIMIT_PER_WINDOW = 30
# Per IP, the login sessions signed-out page views start (their own bucket).
LOGIN_PAGE_LIMIT_PER_WINDOW = 60
# Per IP, the public share page.
SHARE_LIMIT_PER_WINDOW = 60

BAN_STRIKE_THRESHOLD = 20
BAN_DURATIONS_MS = tuple(m * 60_000 for m in (5, 10, 20, 40, 60))
STRIKE_DECAY_MS = 10 * 60_000
ESCALATION_DECAY_MS = 6 * 60 * 60_000


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    remaining: int
    limit: int
    retry_after_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class BanState:
    banned: bool
    retry_after_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class BanEntry:
    """Consecutive failures since the last success, ban or decay; epoch ms."""

    strikes: int
    last_failure_at: int
    banned_until: int
    escalation: int


@dataclass(frozen=True, slots=True)
class SlotCheck:
    now_ms: int
    others: int
    taken: int | None
    oldest_ms: int


class BanStoreUnavailableError(RuntimeError):
    """The ban state could not be read or written: never treat it as "not banned"."""


NOT_BANNED = BanState(banned=False)


def _banned(banned_until: int, now: int) -> BanState:
    # Rounded up and at least 1: a Retry-After of 0 invites an instant retry.
    return BanState(True, max(1, math.ceil((banned_until - now) / 1000)))


def apply_auth_failure(current: BanEntry | None, now: int) -> tuple[BanEntry, BanState]:
    """One failed unauthenticated attempt applied to an IP's entry."""
    entry = current or BanEntry(0, now, 0, 0)
    idle = now - entry.last_failure_at
    if idle >= ESCALATION_DECAY_MS:
        entry = replace(entry, escalation=0, strikes=0)
    elif idle >= STRIKE_DECAY_MS:
        entry = replace(entry, strikes=0)
    entry = replace(entry, last_failure_at=now)
    if entry.banned_until > now:
        # No strike and no extension while banned: hammering must not renew it.
        return entry, _banned(entry.banned_until, now)
    entry = replace(entry, strikes=entry.strikes + 1)
    if entry.strikes >= BAN_STRIKE_THRESHOLD:
        duration = BAN_DURATIONS_MS[min(entry.escalation, len(BAN_DURATIONS_MS) - 1)]
        entry = replace(
            entry,
            banned_until=now + duration,
            escalation=entry.escalation + 1,
            strikes=0,
        )
        return entry, _banned(entry.banned_until, now)
    return entry, NOT_BANNED


def apply_clear_auth_failures(current: BanEntry) -> BanEntry | None:
    """After a success: strikes and any ban go; the escalation level stays."""
    if current.escalation == 0:
        return None
    return replace(current, strikes=0, banned_until=0)


def ban_state_from_entry(entry: BanEntry | None, now: int) -> BanState:
    if entry is None or entry.banned_until <= now:
        return NOT_BANNED
    return _banned(entry.banned_until, now)


def slot_check_result(check: SlotCheck, limit: int, window_ms: int) -> RateLimitResult:
    if check.taken is not None:
        return RateLimitResult(True, max(0, limit - check.others - check.taken), limit)
    retry = max(1, math.ceil((check.oldest_ms + window_ms - check.now_ms) / 1000))
    return RateLimitResult(False, 0, limit, retry)


def _clock(now_ms: int | None) -> sql.Composable:
    if now_ms is None:
        return sql.SQL("now()")
    at = datetime.fromtimestamp(now_ms / 1000, UTC).isoformat()
    return sql.SQL("{}::timestamptz").format(sql.Literal(at))


def _ban_from_row(row: dict[str, Any]) -> BanEntry:
    return BanEntry(
        strikes=int(row["strikes"]),
        escalation=int(row["escalation"]),
        last_failure_at=int(row["last_failure_ms"]),
        banned_until=int(row["banned_until_ms"] or 0),
    )


_BAN_COLUMNS = sql.SQL(
    """a.ip_key, a.strikes, a.escalation,
    (extract(epoch from a.last_failure_at) * 1000)::float8 as last_failure_ms,
    (extract(epoch from a.banned_until) * 1000)::float8 as banned_until_ms"""
)


async def _take_slot(
    tx: Tx, key: str, limit: int, window_ms: int, now_ms: int | None
) -> SlotCheck:
    await advisory_xact_lock(tx, f"rate_limit:{key}")
    query = sql.SQL(
        """
        with slot as (
            select t, date_trunc('second', t) as cur,
                   t - make_interval(secs => {window}::float8) as cutoff
            from (select {clock} as t) clock
        ),
        others as (
            select coalesce(sum(b.count), 0)::int as n, min(b.window_start) as oldest
            from public.rate_limit_buckets b, slot
            where b.key = {key}
              and b.window_start > slot.cutoff
              and b.window_start <> slot.cur
        ),
        taken as (
            insert into public.rate_limit_buckets as b (key, window_start, count)
            select {key}, slot.cur, 1
            from slot, others
            where others.n < {limit}::int
            on conflict (key, window_start) do update
            set count = b.count + 1
            where b.count + (select n from others) < {limit}::int
            returning b.count
        )
        select (select count from taken) as taken,
               others.n as others,
               (extract(epoch from slot.t) * 1000)::float8 as now_ms,
               (extract(epoch from least(others.oldest, slot.cur)) * 1000)::float8
                   as oldest_ms
        from slot, others
        """
    ).format(
        window=sql.Literal(window_ms / 1000),
        clock=_clock(now_ms),
        key=sql.Literal(key),
        limit=sql.Literal(limit),
    )
    row = (await tx.fetch(query))[0]
    return SlotCheck(
        now_ms=int(row["now_ms"]),
        others=int(row["others"]),
        taken=None if row["taken"] is None else int(row["taken"]),
        oldest_ms=int(row["oldest_ms"]),
    )


async def _save_ban(tx: Tx, ip_key: str, entry: BanEntry) -> None:
    await tx.execute(
        """
        insert into public.auth_bans
            (ip_key, strikes, escalation, last_failure_at, banned_until, updated_at)
        values (%s, %s, %s, to_timestamp(%s / 1000.0), to_timestamp(%s / 1000.0), now())
        on conflict (ip_key) do update set
            strikes = excluded.strikes,
            escalation = excluded.escalation,
            last_failure_at = excluded.last_failure_at,
            banned_until = excluded.banned_until,
            updated_at = now()
        """,
        (
            ip_key,
            entry.strikes,
            entry.escalation,
            entry.last_failure_at,
            entry.banned_until if entry.banned_until > 0 else None,
        ),
    )


type BanUpdate[T] = Callable[[BanEntry | None, int], tuple[BanEntry | None, T]]


class RateLimiter:
    """The buckets and bans in Postgres. ``now`` pins the clock for tests only."""

    def __init__(self, now: Callable[[], int | None] = lambda: None) -> None:
        self._now = now

    async def check_bucket(self, key: str, limit: int) -> RateLimitResult:
        """Count one request against ``key``; fails open when the store fails."""
        try:
            async with run(SystemActor()) as tx:
                check = await _take_slot(tx, key, limit, WINDOW_MS, self._now())
        except Exception as error:
            logger.error("[rate-limit] %s failed open: %s", key.split(":")[0], error)
            return RateLimitResult(True, limit, limit)
        return slot_check_result(check, limit, WINDOW_MS)

    async def check_auth(self, ip_key: str) -> RateLimitResult:
        return await self.check_bucket(f"auth:{ip_key}", AUTH_LIMIT_PER_WINDOW)

    async def check_login_page(self, ip_key: str) -> RateLimitResult:
        return await self.check_bucket(
            f"login-page:{ip_key}", LOGIN_PAGE_LIMIT_PER_WINDOW
        )

    async def check_user(self, subject: str) -> RateLimitResult:
        return await self.check_bucket(f"user:{subject}", LIMIT_PER_WINDOW)

    async def check_share(self, ip_key: str) -> RateLimitResult:
        return await self.check_bucket(f"share:{ip_key}", SHARE_LIMIT_PER_WINDOW)

    async def check_web_search(self, user_id: str) -> RateLimitResult:
        return await self.check_bucket(
            f"web-search:{user_id}", WEB_SEARCH_LIMIT_PER_WINDOW
        )

    async def _read_ban(self, ip_key: str) -> tuple[BanEntry | None, int]:
        query = sql.SQL(
            "select (extract(epoch from clock.t) * 1000)::float8 as now_ms, {cols} "
            "from (select {clock} as t) clock "
            "left join public.auth_bans a on a.ip_key = {key}"
        ).format(cols=_BAN_COLUMNS, clock=_clock(self._now()), key=sql.Literal(ip_key))
        async with run(SystemActor()) as tx:
            row = (await tx.fetch(query))[0]
        entry = None if row["ip_key"] is None else _ban_from_row(row)
        return entry, int(row["now_ms"])

    async def _update_ban[T](
        self, ip_key: str, update: BanUpdate[T], *, create: bool
    ) -> T:
        clock = _clock(self._now())
        key = sql.Literal(ip_key)
        if create:
            query = sql.SQL(
                """
                with clock as (select {clock} as t)
                insert into public.auth_bans as a
                    (ip_key, strikes, escalation, last_failure_at, banned_until)
                select {key}, 0, 0, clock.t, null from clock
                on conflict (ip_key) do update set ip_key = a.ip_key
                returning (select (extract(epoch from t) * 1000)::float8 from clock)
                    as now_ms, {cols}
                """
            ).format(clock=clock, key=key, cols=_BAN_COLUMNS)
        else:
            query = sql.SQL(
                """
                select (extract(epoch from clock.t) * 1000)::float8 as now_ms, {cols}
                from (select {clock} as t) clock
                left join lateral (
                    select * from public.auth_bans where ip_key = {key} for update
                ) a on true
                """
            ).format(clock=clock, key=key, cols=_BAN_COLUMNS)
        async with run(SystemActor()) as tx:
            row = (await tx.fetch(query))[0]
            existing = None if row["ip_key"] is None else _ban_from_row(row)
            entry, result = update(existing, int(row["now_ms"]))
            if entry is not None:
                await _save_ban(tx, ip_key, entry)
            elif existing is not None:
                await tx.execute(
                    "delete from public.auth_bans where ip_key = %s", (ip_key,)
                )
            return result

    async def note_auth_failure(self, ip_key: str) -> BanState:
        """Count one failed attempt; raises ``BanStoreUnavailableError`` on failure."""
        try:
            return await self._update_ban(ip_key, _fail, create=True)
        except Exception as error:
            raise BanStoreUnavailableError(str(error)) from error

    async def clear_auth_failures(self, ip_key: str) -> None:
        """After a success; a store failure is logged and swallowed."""
        try:
            await self._update_ban(ip_key, _clear, create=False)
        except Exception as error:
            logger.error("[rate-limit] clear_auth_failures failed: %s", error)

    async def ban_state(self, ip_key: str) -> BanState:
        """Read only; raises ``BanStoreUnavailableError`` when the store fails."""
        try:
            entry, now = await self._read_ban(ip_key)
        except Exception as error:
            raise BanStoreUnavailableError(str(error)) from error
        return ban_state_from_entry(entry, now)


def _fail(existing: BanEntry | None, now: int) -> tuple[BanEntry | None, BanState]:
    return apply_auth_failure(existing, now)


def _clear(existing: BanEntry | None, _: int) -> tuple[BanEntry | None, None]:
    return (apply_clear_auth_failures(existing) if existing else None), None


async def sweep_stale(window_ms: int = WINDOW_MS) -> tuple[int, int]:
    """Delete buckets older than the window and idle, unbanned entries (a job)."""
    async with run(SystemActor()) as tx:
        buckets = await tx.fetch(
            "delete from public.rate_limit_buckets "
            "where window_start < to_timestamp(extract(epoch from now()) - %s) "
            "returning 1",
            (window_ms / 1000,),
        )
        bans = await tx.fetch(
            "delete from public.auth_bans "
            "where (banned_until is null or banned_until <= now()) "
            "and last_failure_at <= now() - (%s::double precision * interval '1 second') "
            "returning 1",
            (ESCALATION_DECAY_MS / 1000,),
        )
    return len(buckets), len(bans)
