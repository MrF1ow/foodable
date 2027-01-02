"""core/rate_limit.py: buckets and bans in Postgres, ported from rate-limit.test.ts.

Against the real tables with a pinned clock, so windows and bans roll over exactly.
"""

import asyncio

import pytest

from foodable_api.core import db
from foodable_api.core.db import Pools
from foodable_api.core.rate_limit import (
    AUTH_LIMIT_PER_WINDOW,
    BAN_STRIKE_THRESHOLD,
    BanEntry,
    BanStoreUnavailableError,
    RateLimiter,
    SlotCheck,
    apply_auth_failure,
    slot_check_result,
    sweep_stale,
)
from tests.core.conftest import RealDb

T0 = 1_800_000_000_000  # a whole second, far from any real clock
MINUTE = 60_000
IP = "203.0.113.7"


class Clock:
    def __init__(self, at: int = T0) -> None:
        self.at = at

    def __call__(self) -> int:
        return self.at


async def fail(limiter: RateLimiter, times: int, ip: str = IP) -> None:
    for _ in range(times):
        await limiter.note_auth_failure(ip)


async def test_19_consecutive_failures_do_not_ban_the_20th_does(
    real_db: RealDb,
) -> None:
    clock = Clock()
    limiter = RateLimiter(clock)
    await fail(limiter, BAN_STRIKE_THRESHOLD - 1)
    assert not (await limiter.ban_state(IP)).banned
    state = await limiter.note_auth_failure(IP)
    assert state.banned
    assert state.retry_after_seconds == 300
    assert (await limiter.ban_state(IP)).banned


async def test_a_success_resets_the_run_so_a_shared_ip_never_gets_banned(
    real_db: RealDb,
) -> None:
    limiter = RateLimiter(Clock())
    for _ in range(3):
        await fail(limiter, BAN_STRIKE_THRESHOLD - 1)
        await limiter.clear_auth_failures(IP)
    assert not (await limiter.ban_state(IP)).banned


async def test_clearing_lifts_an_active_ban(real_db: RealDb) -> None:
    limiter = RateLimiter(Clock())
    await fail(limiter, BAN_STRIKE_THRESHOLD)
    await limiter.clear_auth_failures(IP)
    assert not (await limiter.ban_state(IP)).banned


async def test_bans_escalate_5_10_20_40_60_then_stay_at_60_minutes(
    real_db: RealDb,
) -> None:
    clock = Clock()
    limiter = RateLimiter(clock)
    seen: list[int | None] = []
    for _ in range(6):
        await fail(limiter, BAN_STRIKE_THRESHOLD - 1)
        state = await limiter.note_auth_failure(IP)
        seen.append(state.retry_after_seconds)
        clock.at += 61 * MINUTE
    assert seen == [300, 600, 1200, 2400, 3600, 3600]


async def test_the_ban_lifts_when_it_ends_and_hammering_does_not_extend_it(
    real_db: RealDb,
) -> None:
    clock = Clock()
    limiter = RateLimiter(clock)
    await fail(limiter, BAN_STRIKE_THRESHOLD)
    clock.at += 4 * MINUTE
    await fail(limiter, 50)
    assert (await limiter.ban_state(IP)).retry_after_seconds == 60
    clock.at += MINUTE
    assert not (await limiter.ban_state(IP)).banned


async def test_bans_are_per_ip(real_db: RealDb) -> None:
    limiter = RateLimiter(Clock())
    await fail(limiter, BAN_STRIKE_THRESHOLD)
    assert (await limiter.ban_state(IP)).banned
    assert not (await limiter.ban_state("198.51.100.1")).banned


def test_strikes_decay_after_ten_idle_minutes() -> None:
    entry = BanEntry(strikes=19, last_failure_at=T0, banned_until=0, escalation=0)
    after, state = apply_auth_failure(entry, T0 + 10 * MINUTE)
    assert (after.strikes, state.banned) == (1, False)


async def test_the_auth_limit_allows_30_a_minute_per_ip_then_refuses(
    real_db: RealDb,
) -> None:
    clock = Clock()
    limiter = RateLimiter(clock)
    results = [await limiter.check_auth(IP) for _ in range(AUTH_LIMIT_PER_WINDOW)]
    assert all(r.allowed for r in results)
    assert results[-1].remaining == 0
    refused = await limiter.check_auth(IP)
    assert not refused.allowed
    assert refused.retry_after_seconds == 60
    # another address has its own bucket
    assert (await limiter.check_auth("198.51.100.1")).allowed
    # refused requests are not counted: the window reopens a minute after the first
    clock.at += MINUTE
    assert (await limiter.check_auth(IP)).allowed


async def test_racing_replicas_never_both_take_the_last_slot(real_db: RealDb) -> None:
    clock = Clock()
    limiter = RateLimiter(clock)
    for _ in range(AUTH_LIMIT_PER_WINDOW - 1):
        await limiter.check_auth(IP)
    results = await asyncio.gather(*(limiter.check_auth(IP) for _ in range(5)))
    assert sum(r.allowed for r in results) == 1


async def test_the_bucket_keys_and_lock_keys_are_todays(real_db: RealDb) -> None:
    limiter = RateLimiter(Clock())
    await limiter.check_auth(IP)
    await limiter.check_share(IP)
    await limiter.check_login_page(IP)
    await limiter.check_user("u1")
    await limiter.check_web_search("u1")
    keys = {r[0] for r in real_db.rows("select key from public.rate_limit_buckets")}
    assert keys == {
        f"auth:{IP}",
        f"share:{IP}",
        f"login-page:{IP}",
        "user:u1",
        "web-search:u1",
    }


async def test_a_database_failure_fails_buckets_open_and_bans_closed(
    real_db: RealDb,
) -> None:
    dead = await Pools.open(
        "postgresql://postgres@127.0.0.1:1/foodable", None, connect_timeout=0.5
    )
    db.install(dead)
    try:
        limiter = RateLimiter()
        assert (await limiter.check_auth(IP)).allowed
        with pytest.raises(BanStoreUnavailableError):
            await limiter.ban_state(IP)
        with pytest.raises(BanStoreUnavailableError):
            await limiter.note_auth_failure(IP)
        await limiter.clear_auth_failures(IP)  # logged, not raised
    finally:
        db.install(real_db.pools)
        await dead.close()


async def test_the_sweep_drops_old_buckets_and_idle_bans_and_keeps_live_ones(
    real_db: RealDb,
) -> None:
    real_db.execute(
        """
        insert into public.rate_limit_buckets (key, window_start, count) values
            ('auth:old', now() - interval '2 minutes', 1),
            ('auth:new', date_trunc('second', now()), 1);
        insert into public.auth_bans
            (ip_key, strikes, escalation, last_failure_at, banned_until) values
            ('idle', 1, 1, now() - interval '7 hours', null),
            ('live', 0, 1, now() - interval '7 hours', now() + interval '1 hour');
        """
    )
    assert await sweep_stale() == (1, 1)
    assert {r[0] for r in real_db.rows("select ip_key from public.auth_bans")} == {
        "live"
    }


def test_a_refused_check_waits_for_the_oldest_second_to_leave() -> None:
    check = SlotCheck(now_ms=T0 + 1500, others=30, taken=None, oldest_ms=T0)
    result = slot_check_result(check, 30, MINUTE)
    assert (result.allowed, result.retry_after_seconds) == (False, 59)
