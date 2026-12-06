"""The one clock every api writer and reader asks for the time (Q52).

The Python side of ``apps/server/src/domain/clock.ts`` and ``parity-seams.ts``. Outside a
parity run ``now()`` is the wall clock, in UTC, at millisecond precision (what a JS
``Date`` holds, so a time the api stores is the one TS would). A parity run sets
``FOODABLE_PARITY_NOW`` to one ISO instant, a Monday, and every read answers it, so a
replay matches a recording made on any day.

The seams (this frozen clock and the repeatable ids of ``core/ids.py``) take effect
only in a test or a parity run, never in the deploy: ``parity_allowed`` is the rule, and
``create_app`` calls ``assert_parity_seams_allowed`` so a stray variable in the running
service stops the boot instead of being quietly ignored.

Two more seams are for the api's own tests only (the same ``parity_allowed`` rule):
``FOODABLE_TEST_CLOCK_SHIFT`` moves the wall clock by whole days (``+400``), to run the
tests as if on another day, and ``pin_for_tests(at)`` starts the clock at ``at`` and
lets it tick from there, so a test that compares with an answer recorded on one day
sees that day whenever it runs.

Not for timers: a deadline, a TTL cache, a rate-limit window or a duration measures
the real passage of time and keeps ``time.monotonic()``.
"""

import os
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

PARITY_NOW_ENV = "FOODABLE_PARITY_NOW"
PARITY_IDS_ENV = "FOODABLE_PARITY_IDS"
# Set to 1 by ``bun run parity:record`` and the api's parity replay.
PARITY_RUN_ENV = "FOODABLE_PARITY_RUN"
# Tests only: whole days added to the wall clock ("+7", "-1"), as if run on that day.
TEST_SHIFT_ENV = "FOODABLE_TEST_CLOCK_SHIFT"


class ParitySeamError(RuntimeError):
    """A parity variable is set where the seams may not take effect."""


def parity_allowed(env: Mapping[str, str] | None = None) -> bool:
    """True in a test or a parity run, false in the deploy.

    A production-like process (``APP_ENV=production``, which the api image sets;
    ``NODE_ENV=production``; Railway's ``RAILWAY_ENVIRONMENT``) turns every seam off,
    whatever else is set. Otherwise the seams apply under pytest (``PYTEST_VERSION``,
    ``APP_ENV=test``) or when the parity scripts set ``FOODABLE_PARITY_RUN=1``.
    """
    env = os.environ if env is None else env
    if (
        env.get("RAILWAY_ENVIRONMENT")
        or env.get("APP_ENV") == "production"
        or env.get("NODE_ENV") == "production"
    ):
        return False
    return (
        env.get("APP_ENV") == "test"
        or bool(env.get("PYTEST_VERSION"))
        or env.get(PARITY_RUN_ENV) == "1"
    )


def parity_run(env: Mapping[str, str] | None = None) -> bool:
    """A parity script runs this process (``FOODABLE_PARITY_RUN=1`` where the seams
    apply): the recording's requests are the only writes, so no background job runs,
    as the Bun app starts its timers only from ``bun src/index.ts``."""
    env = os.environ if env is None else env
    return env.get(PARITY_RUN_ENV) == "1" and parity_allowed(env)


def assert_parity_seams_allowed(env: Mapping[str, str] | None = None) -> None:
    """Raises when a parity variable is set (any non-empty value, "0" too) where a seam
    may not take effect. Called once, at startup."""
    env = os.environ if env is None else env
    if parity_allowed(env):
        return
    found = [
        n
        for n in (PARITY_NOW_ENV, PARITY_IDS_ENV, PARITY_RUN_ENV, TEST_SHIFT_ENV)
        if env.get(n)
    ]
    if not found:
        return
    one = len(found) == 1
    raise ParitySeamError(
        f"{' and '.join(found)} {'is' if one else 'are'} set, but the parity seams are "
        "for tests and parity runs only: a frozen clock and repeatable ids and tokens "
        f"do not belong in the running service. Unset {'it' if one else 'them'}."
    )


_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_parsed_from: str | None = None
_parsed_at = datetime.min.replace(tzinfo=UTC)


def _parse(raw: str) -> datetime:
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        at = None
    if at is not None and at.tzinfo is None and _DATE_ONLY.fullmatch(raw):
        # Date.parse reads a bare date as UTC midnight.
        at = at.replace(tzinfo=UTC)
    if at is None or at.tzinfo is None:
        # A date-time without an offset is local time to Date.parse, which would make
        # a recording depend on the machine: refuse it.
        raise ValueError(
            f'{PARITY_NOW_ENV} must be an ISO instant with an offset, got "{raw}"'
        )
    return _ms_precision(at.astimezone(UTC))


def _ms_precision(at: datetime) -> datetime:
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


def _frozen() -> datetime | None:
    global _parsed_from, _parsed_at
    raw = os.environ.get(PARITY_NOW_ENV)
    if not raw or not parity_allowed():
        return None
    if raw != _parsed_from:
        _parsed_at = _parse(raw)
        _parsed_from = raw
    return _parsed_at


def frozen_now() -> datetime | None:
    """The parity run's frozen instant, or None when ``now()`` is the wall clock.

    For a row time the database stamps itself in production (``clock_timestamp()``,
    one per row, as TS's per-statement ``now()`` is) but must answer the frozen
    instant in a parity run, as ``clock.sql``'s shadowed ``now()`` does for TS."""
    return _frozen()


def wall() -> datetime:
    """The wall clock, moved by ``FOODABLE_TEST_CLOCK_SHIFT`` days in a test."""
    at = datetime.now(UTC)
    raw = os.environ.get(TEST_SHIFT_ENV, "").strip()
    if raw and parity_allowed():
        try:
            days = int(raw)
        except ValueError:
            raise ValueError(
                f'{TEST_SHIFT_ENV} must be a whole number of days, got "{raw}"'
            ) from None
        at += timedelta(days=days)
    return at


# (the instant the clock was pinned to, time.monotonic() then)
_pinned: tuple[datetime, float] | None = None


def pin_for_tests(at: datetime | None) -> None:
    """Tests only: ``now()`` answers ``at`` from here on, ticking with real time
    (``None`` unpins). Refused where the seams may not take effect."""
    global _pinned
    if at is not None and not parity_allowed():
        raise ParitySeamError("the clock can be pinned in a test only")
    _pinned = None if at is None else (at.astimezone(UTC), time.monotonic())


def pinned() -> datetime | None:
    """The instant the clock was pinned to, or None."""
    return None if _pinned is None else _pinned[0]


def now() -> datetime:
    """The current instant: UTC, whole milliseconds."""
    frozen = _frozen()
    if frozen is not None:
        return frozen
    if _pinned is not None:
        at, since = _pinned
        return _ms_precision(at + timedelta(seconds=time.monotonic() - since))
    return _ms_precision(wall())


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ONE_MS = timedelta(milliseconds=1)


def now_ms() -> int:
    """The current instant in epoch milliseconds (``Date.now()``)."""
    return (now() - _EPOCH) // _ONE_MS
