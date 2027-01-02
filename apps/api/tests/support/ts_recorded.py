"""What the TypeScript server answered, frozen at d3bb0311 (the api replaced it).

The cross-server tests compared the api with the TS server live, through ``bun``
(``run_ts``, ``bun_eval``, ``ts_answers``, ``ts_gate_answers``). That server is gone,
so each call now replays the answer TS gave for the same call, recorded once from a
d3bb0311 checkout into ``tests/fixtures/ts_answers/<kind>/<key>.json``; the api side of
every test still runs and is still compared with it.

A call's key is a digest of what decides TS's answer: the script and its input, the
actor and the environment, and the test and how many times it made the same call.
Nothing in it may differ between checkouts or machines (``machine_specific`` refuses
an absolute path, a host name, a database URL or a local port), and nothing in it
depends on the real date: every recorded test runs on the clock pinned to
``RECORDED_TODAY`` (``begin``, from ``tests/conftest.py``), which ticks from there. The
test's database tells the same time (``tests/support/pg.py`` shadows its ``now()``),
and TS's ``Date`` told it too when it was recorded (``ts_clock.ts``, preloaded by
``run_bun``). Each UUID in the input is keyed
by its order of appearance, so a test whose database makes up new ids per run still
finds its recording; the ids are put back in what is replayed.

A call given its database records what that database held before the call, as TS saw
it (each table's rows with ids labelled and instants masked, as a digest), and the
replay fails when this run's database differs: the api wrote something else before
the call, so TS's answer no longer stands for it. It records the rows TS changed there
too (deleted and inserted, as ``to_jsonb``) and replays them, so a test that reads what
TS wrote still reads it. An instant the database already held is matched to this run's
by its value (its distance from the pinned clock's start, or from the real clock's
for a database that keeps the real one), never by its place; one with no match fails the replay.
What TS stamped while it ran is moved to the same point of the replay's own run.

A call with no recording fails, naming how to record it:

    FOODABLE_TS_RECORD=<a d3bb0311 checkout>/apps/server uv run pytest <tests>

runs those calls against that checkout instead (live, on the test's own database) and
writes what they answered. Recording needs a checkout of the commit the answers are
frozen at, so a test whose input changes can only be re-recorded from there.
"""

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql

from foodable_api.core import clock

API_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = API_DIR.parents[1]
TS_CLOCK = Path(__file__).with_name("ts_clock.ts")
RECORDINGS = API_DIR / "tests" / "fixtures" / "ts_answers"
RECORD_ENV = "FOODABLE_TS_RECORD"
FROZEN_AT = "d3bb0311"
# The day every recorded test runs on (and TS was recorded on), at noon UTC.
RECORDED_TODAY = datetime(2026, 12, 5, 12, tzinfo=UTC)
# How far an instant may move between the recording and a replay and still be the
# same instant: the clock-read gap of a test's own steps, which run a little longer
# or shorter each time. The widest seen across the whole suite is 1.5 s (a bulk
# put-away on a busy machine); a write a minute or more off is a different instant.
SAME_INSTANT = timedelta(seconds=5)
# The shortest span a replay stands for (``replay_run``).
MIN_REPLAY_SPAN = timedelta(milliseconds=100)

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_LABEL = re.compile(r"@@u(\d+)@@")
# An instant as Postgres's to_jsonb or JSON.stringify writes one.
_INSTANT = re.compile(
    r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.(\d{1,6}))?(Z|[+-]\d\d(?::?\d\d)?)"
)
Effect = dict[str, dict[str, list[str]]]


def record_dir() -> Path | None:
    """The TS app's folder (``apps/server`` of a d3bb0311 checkout) when recording."""
    raw = os.environ.get(RECORD_ENV, "").strip()
    return Path(raw).resolve() if raw else None


# ---- the test's clock

# (the real clock when the test began; the pinned clock's start)
_began: tuple[datetime, datetime] | None = None
_depth = 0


def begin() -> None:
    """Pin the clock to ``RECORDED_TODAY`` for one test, or for a module whose
    module-wide fixture calls TypeScript (``tests/conftest.py``). Nested inside a
    module's pin, a test keeps the module's start: its fixture's rows were written
    on that clock."""
    global _began, _depth
    _depth += 1
    if _depth > 1:
        return
    clock.pin_for_tests(RECORDED_TODAY)
    _began = (datetime.now(UTC), RECORDED_TODAY)
    _calls.clear()


def end() -> None:
    global _began, _depth
    _depth -= 1
    if _depth > 0:
        return
    clock.pin_for_tests(None)
    _began = None


def anchors() -> tuple[datetime, datetime]:
    if _began is None or clock.pinned() != RECORDED_TODAY:
        pytest.fail(
            "a recorded TypeScript call ran on the real clock: its test's module must "
            "be one tests/conftest.py pins (it names run_ts, bun_eval, ts_answers or "
            "ts_recorded)"
        )
    return _began


# ---- the key

# A database URL, or a local address on a port the run was handed (a throwaway
# Postgres's or a server's: 10000 and up). A fixed origin a test names
# (``http://localhost:3000``) is the same everywhere.
_MACHINE_URL = re.compile(
    r"postgres(?:ql)?://\S*|\b(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\]):"
    r"[1-9]\d{4}\b"
)
# What a test passes for a database TS never opens.
NO_DATABASE = "postgres://unused"


def machine_specific(text: str) -> list[str]:
    """What in a call's key would differ in another checkout or on another machine:
    this checkout's path, the home, temp or working folder, the host name, a
    database URL or a local port."""
    found: list[str] = []
    places = {
        "the checkout's path": str(REPO_ROOT),
        "the home folder": os.path.expanduser("~"),
        "the temp folder": tempfile.gettempdir(),
        "the working folder": os.getcwd(),
    }
    for what, place in places.items():
        if len(place) > 1 and place in text:
            found.append(f"{what} ({place})")
    host = socket.gethostname()
    if len(host) > 2 and re.search(rf"\b{re.escape(host)}\b", text):
        found.append(f"the host name ({host})")
    found += [
        f"a database URL or local port ({m.group(0)})"
        for m in _MACHINE_URL.finditer(text)
        if not m.group(0).startswith(NO_DATABASE)
    ]
    return found


def _canonical(parts: Any) -> tuple[str, list[str]]:
    """The call's input as text with each UUID replaced by its order of appearance
    (``@@u0@@``), and those UUIDs in that order."""
    text = json.dumps(parts, sort_keys=True, ensure_ascii=False)
    seen: list[str] = []

    def label(m: re.Match[str]) -> str:
        if m.group(0) not in seen:
            seen.append(m.group(0))
        return f"@@u{seen.index(m.group(0))}@@"

    return _UUID.sub(label, text), seen


_calls: Counter[tuple[str, str, str]] = Counter()


def _key(kind: str, canonical: str) -> str:
    """The digest of the call within its test: the same call made twice in one test
    (before and after a write) is two recordings."""
    test = os.environ.get("PYTEST_CURRENT_TEST", "").split(" ")[0]
    _calls[(test, kind, canonical)] += 1
    nth = _calls[(test, kind, canonical)]
    text = json.dumps([kind, canonical, test, nth], ensure_ascii=False)
    # A test may feed TS a lone surrogate on purpose; hash its code units as is.
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def _path(kind: str, key: str) -> Path:
    return RECORDINGS / kind / f"{key}.json"


def _used(path: Path) -> None:
    """Note a replayed recording in ``$FOODABLE_TS_USED`` (finding stale ones)."""
    log = os.environ.get("FOODABLE_TS_USED", "").strip()
    if log:
        with open(log, "a", encoding="utf-8") as out:
            test = os.environ.get("PYTEST_CURRENT_TEST", "").split(" ")[0]
            out.write(f"{path.relative_to(RECORDINGS)}\t{test}\n")


def _to_labels(text: str, ids: list[str]) -> str:
    index = {u: i for i, u in enumerate(ids)}
    return _UUID.sub(
        lambda m: f"@@u{index[m.group(0)]}@@" if m.group(0) in index else m.group(0),
        text,
    )


def _from_labels(text: str, ids: list[str]) -> str:
    return _LABEL.sub(lambda m: ids[int(m.group(1))], text)


# ---- instants


def _parse(raw: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _format(at: datetime, like: re.Match[str]) -> str:
    """``at`` written the way the matched instant was: JSON.stringify's milliseconds
    and ``Z``, or Postgres's offset and trimmed microseconds."""
    raw, frac, zone = like.group(0), like.group(1) or "", like.group(2)
    if zone == "Z":
        at = at.astimezone(UTC)
    else:
        shown = _parse(raw)
        at = at.astimezone(shown.tzinfo if shown else UTC)
    out = at.strftime("%Y-%m-%d") + raw[10] + at.strftime("%H:%M:%S")
    if zone == "Z" and len(frac) == 3:
        out += f".{at.microsecond // 1000:03d}"
    elif at.microsecond:
        out += "." + f"{at.microsecond:06d}".rstrip("0")
    return out + zone


def days_after(at: datetime, start: datetime, end: datetime) -> int | None:
    """How many whole days after a clock reading TS took while it ran ``at`` is (a
    24-hour undo window, a week's snooze), or None when it is not one."""
    slack = timedelta(seconds=1)
    for days in range(-1, 8):
        try:
            if start - slack <= at - timedelta(days=days) <= end + slack:
                return days
        except OverflowError:  # a date at the end of the calendar (year 1, 9999)
            return None
    return None


@dataclass(frozen=True, slots=True)
class Run:
    """One run of a test, recorded or replayed: when its real clock and its pinned
    clock began, and the span of each clock while the call ran."""

    real_began: datetime
    pinned_began: datetime
    real: tuple[datetime, datetime]
    pinned: tuple[datetime, datetime]

    def offsets(self, at: datetime) -> tuple[timedelta, timedelta]:
        """``at`` measured from the test's start on each clock: the api stamps with the
        pinned clock, and so does a test database's ``now()``; a database that keeps
        the real clock stamps with that one."""
        return at - self.pinned_began, at - self.real_began

    def to_json(self) -> dict[str, Any]:
        return {
            "real_began": self.real_began.isoformat(),
            "pinned_began": self.pinned_began.isoformat(),
            "real": [a.isoformat() for a in self.real],
            "pinned": [a.isoformat() for a in self.pinned],
        }

    @staticmethod
    def from_json(raw: dict[str, Any]) -> Run:
        def at(v: str) -> datetime:
            return datetime.fromisoformat(v)

        real, pinned = raw["real"], raw["pinned"]
        return Run(
            at(raw["real_began"]),
            at(raw["pinned_began"]),
            (at(real[0]), at(real[1])),
            (at(pinned[0]), at(pinned[1])),
        )


def _nearest(
    at: tuple[timedelta, timedelta], among: list[datetime], replay: Run
) -> datetime | None:
    """The instant of ``among`` nearest ``at`` (its offsets on each clock), within
    ``SAME_INSTANT``."""
    best: tuple[timedelta, datetime] | None = None
    for n in among:
        pinned_n, real_n = replay.offsets(n)
        gap = min(abs(at[0] - pinned_n), abs(at[1] - real_n))
        if gap <= SAME_INSTANT and (best is None or gap < best[0]):
            best = (gap, n)
    return None if best is None else best[1]


def match_by_value(
    was: list[datetime], recorded: Run, now_in_db: list[datetime], replay: Run
) -> dict[datetime, datetime]:
    """Each instant the database held when TS was recorded (``was``), matched to the
    one this run's database holds at the same distance from the start of the same
    clock (within ``SAME_INSTANT``), or to itself when it is a fixed instant both
    hold. Fails when one has no match: the api wrote another time before the call."""
    free = list(now_in_db)
    held = set(now_in_db)
    out: dict[datetime, datetime] = {}
    missing: list[str] = []
    for w in was:
        if w in held:
            out[w] = w
            if w in free:
                free.remove(w)
            continue
        at = recorded.offsets(w)
        # One not matched yet; else one already matched, as two times stamped in
        # the same millisecond this run are one instant where TS saw two.
        found = _nearest(at, free, replay)
        if found is not None:
            free.remove(found)
        else:
            found = _nearest(at, now_in_db, replay)
        if found is None:
            missing.append(w.isoformat())
            continue
        out[w] = found
    if missing:
        pytest.fail(
            "the database before this TypeScript call holds other times than when it "
            f"was recorded: no instant now matches {', '.join(missing[:5])}"
        )
    return out


def replay_run(
    real_began: datetime,
    pinned_began: datetime,
    started: tuple[datetime, datetime],
    recorded: Run,
) -> Run:
    """The replay's run: its span on each clock, from ``started`` until now, and at
    least as long as TS's run up to ``MIN_REPLAY_SPAN`` (it waits out the rest). A
    replay only reads a file: squeezed into its millisecond, the stamps TS left a
    millisecond apart would fall on one microsecond and lose their order."""
    took = recorded.pinned[1] - recorded.pinned[0]
    left = min(took, MIN_REPLAY_SPAN) - (datetime.now(UTC) - started[0])
    if left > timedelta(0):
        time.sleep(left.total_seconds())
    return Run(
        real_began,
        pinned_began,
        (started[0], datetime.now(UTC)),
        (started[1], clock.now()),
    )


def moved(text: str, recorded: Run, replay: Run, held: dict[datetime, datetime]) -> str:
    """Each instant the database held before the call becomes the one it was
    matched to (``held``); each clock reading TS or Postgres took while the call ran
    lands at the same point of the replay's span on that clock, so what TS stamped
    falls after what the test wrote before the call and before what it writes
    after."""
    by_ms = {
        w.replace(microsecond=w.microsecond // 1000 * 1000): n for w, n in held.items()
    }

    def into(
        at: datetime, ran: tuple[datetime, datetime], now: tuple[datetime, datetime]
    ) -> datetime | None:
        days = days_after(at, *ran)
        if days is None:
            return None
        start, end = ran
        base = at - timedelta(days=days)
        part = (base - start) / (end - start) if end > start else 1.0
        part = min(max(part, 0.0), 1.0)
        return now[0] + (now[1] - now[0]) * part + timedelta(days=days)

    def move(m: re.Match[str]) -> str:
        at = _parse(m.group(0))
        if at is None:
            return m.group(0)
        if at in held:
            return _format(held[at], m)
        if len(m.group(1) or "") <= 3 and at in by_ms:
            return _format(by_ms[at], m)
        for ran, now in (
            (recorded.pinned, replay.pinned),
            (recorded.real, replay.real),
        ):
            moved = into(at, ran, now)
            if moved is not None:
                return _format(moved, m)
        return m.group(0)

    return _INSTANT.sub(move, text)


# ---- the database


# Columns the api added after the TS server was recorded: the recording has no
# value for them, so the frozen replays leave them out of every row they compare.
_ADDED_COLUMNS = ("log_batch_id", "recipe_version")
# Tables the recording never had. The Open Food Facts copy is seeded in every
# test database and is not part of what those calls wrote.
_ADDED_TABLES = ("off_products", "off_sync_state", "off_import_seen")


# The api stores these columns as the sha256 hex of the token; TS stored the token.
_HASHED_TOKEN_COLUMNS = {
    "oauth_tokens": ("token",),
    "refresh_tokens": ("token", "access_token"),
}
_TOKEN_COLUMN = re.compile(r'"(token|access_token)": "([^"]*)"')


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _as_ts_stored(
    snapshot: dict[str, list[str]], ids: list[str]
) -> dict[str, list[str]]:
    """``snapshot`` as TS would have held it: a stored token hash of one of ``ids``
    is that id again."""
    tokens = {_token_hash(u): u for u in ids}

    def raw(m: re.Match[str]) -> str:
        return f'"{m.group(1)}": "{tokens.get(m.group(2), m.group(2))}"'

    return {
        t: [_TOKEN_COLUMN.sub(raw, r) for r in rows]
        if t in _HASHED_TOKEN_COLUMNS
        else rows
        for t, rows in snapshot.items()
    }


def _as_api_stores(effect: Effect) -> Effect:
    """TS's change with each token it wrote stored as the api stores it."""

    def hashed(m: re.Match[str]) -> str:
        value = m.group(2)
        return f'"{m.group(1)}": "{_token_hash(value) if _UUID.fullmatch(value) else value}"'

    return {
        t: {k: [_TOKEN_COLUMN.sub(hashed, r) for r in rows] for k, rows in c.items()}
        if t in _HASHED_TOKEN_COLUMNS
        else c
        for t, c in effect.items()
    }


def _snapshot(url: str) -> dict[str, list[str]]:
    """Every row of every public table, as ``to_jsonb`` text (without the columns
    the api added since the recording)."""
    with psycopg.connect(url, autocommit=True) as conn:
        tables = conn.execute(
            "select table_name from information_schema.tables "
            "where table_type = 'BASE TABLE' and table_schema = 'public' order by 1"
        ).fetchall()
        return {
            str(t): [
                str(r[0])
                for r in conn.execute(
                    sql.SQL("select (to_jsonb(x){})::text from public.{} x").format(
                        sql.SQL("").join(
                            sql.SQL(" - {}").format(sql.Literal(c))
                            for c in _ADDED_COLUMNS
                        ),
                        sql.Identifier(str(t)),
                    )
                ).fetchall()
            ]
            for (t,) in tables
            if str(t) not in _ADDED_TABLES
        }


def _masked(row: str) -> str:
    return _INSTANT.sub("@", _UUID.sub("@", row))


def _in_order(rows: list[str], known: dict[str, int]) -> list[str]:
    """A table's rows in an order that does not depend on the ids, the clock or how
    Postgres scans the table: by their text with the ids labelled so far as their
    labels, other UUIDs and instants masked, then rows alike in that by their
    instants in time order (rows written one after another keep their order on any
    day)."""

    def key(row: str) -> tuple[str, list[datetime]]:
        text = _UUID.sub(
            lambda m: f"#{known[m.group(0)]}" if m.group(0) in known else "@", row
        )
        return (
            _INSTANT.sub("@", text),
            [
                a
                for m in _INSTANT.finditer(row)
                if (a := _parse(m.group(0))) is not None
            ],
        )

    return sorted(rows, key=key)


def db_ids(snapshot: dict[str, list[str]], ids: list[str]) -> list[str]:
    """``ids`` and then every other UUID in the database, in an order that does not
    depend on the ids or the clock: tables by name, rows by ``_in_order``. So an id
    the test's database made up before the call (a row the api wrote) has the same
    label on replay as when it was recorded."""
    out = list(ids)
    seen = {found: n for n, found in enumerate(out)}
    for table in sorted(snapshot):
        for row in _in_order(snapshot[table], dict(seen)):
            for found in _UUID.findall(row):
                if found not in seen:
                    seen[found] = len(out)
                    out.append(found)
    return out


def _db_instants(snapshot: dict[str, list[str]]) -> list[datetime]:
    """Every instant in the database, tables by name and rows by their text."""
    out: list[datetime] = []
    seen: set[datetime] = set()
    for table in sorted(snapshot):
        for row in sorted(snapshot[table], key=_masked):
            for m in _INSTANT.finditer(row):
                at = _parse(m.group(0))
                if at is not None and at not in seen:
                    seen.add(at)
                    out.append(at)
    return out


def row_instants(
    snapshot: dict[str, list[str]], ids: list[str]
) -> dict[str, list[tuple[str, list[str]]]]:
    """Each table's rows as (the row masked, hashed; its instants in order): what
    lets a replay match each instant to the one the same row holds this run."""
    out: dict[str, list[tuple[str, list[str]]]] = {}
    for table in sorted(snapshot):
        found: list[tuple[str, list[str]]] = []
        for row in snapshot[table]:
            instants = [m.group(0) for m in _INSTANT.finditer(row)]
            if instants:
                key = hashlib.sha256(
                    _row_masked(row, ids).encode("utf-8", "surrogatepass")
                ).hexdigest()[:16]
                found.append((key, instants))
        if found:
            out[table] = sorted(found)
    return out


def match_by_rows(
    recorded: dict[str, list[tuple[str, list[str]]]],
    recorded_run: Run,
    now: dict[str, list[tuple[str, list[str]]]],
    replay: Run,
) -> dict[datetime, datetime]:
    """Each instant a row held when TS was recorded, matched to the one the same row
    (the same masked text) holds this run, in the same place in it. Rows alike but
    for their times pair off in time order. Fails when a row holds another time
    than TS saw: not the same instant, nor one as far from the start of its clock
    (within ``SAME_INSTANT``)."""
    out: dict[datetime, datetime] = {}
    for table, rows in recorded.items():
        this_run: dict[str, list[list[datetime]]] = {}
        for key, instants in now.get(table, []):
            this_run.setdefault(key, []).append(
                [a for a in map(_parse, instants) if a is not None]
            )
        then: dict[str, list[list[datetime]]] = {}
        for key, instants in rows:
            then.setdefault(key, []).append(
                [a for a in map(_parse, instants) if a is not None]
            )
        for key, was in then.items():
            for w_row, n_row in zip(
                sorted(was), sorted(this_run.get(key, [])), strict=False
            ):
                for w, n in zip(w_row, n_row, strict=False):
                    out.setdefault(w, n)
    # The same row must hold the same time: the instant itself, or one at the same
    # distance from the start of the same clock.
    wrong: list[str] = []
    for w, n in out.items():
        if w == n:
            continue
        then_pinned, then_real = recorded_run.offsets(w)
        now_pinned, now_real = replay.offsets(n)
        if min(abs(then_pinned - now_pinned), abs(then_real - now_real)) > SAME_INSTANT:
            wrong.append(f"{w.isoformat()} (now {n.isoformat()})")
    if wrong:
        pytest.fail(
            "the database before this TypeScript call holds other times than when it "
            f"was recorded: {', '.join(wrong[:5])}"
        )
    return out


# What a run fills with fresh random bytes (a session id, a token, a code's hash, a
# signature, a password's salted hash): 32 or more token characters in a row, masked
# in the digest like ids
# and instants. No household value a test writes looks like that.
_RANDOM = re.compile(r"[A-Za-z0-9_+/.=$-]{32,}")
# What a run measures (how long a tool call took, in ``tool_analytics``).
_MEASURED = re.compile(r'("duration_ms": )-?\d+')


def _row_masked(row: str, ids: list[str]) -> str:
    """A row as every run holds it: ids labelled, instants, random columns and what
    the run measured masked."""
    return _MEASURED.sub(
        r"\1?", _RANDOM.sub("?", _INSTANT.sub("@", _to_labels(row, ids)))
    )


def _collapsed(table: str, rows: list[str]) -> list[str]:
    """A rate limiter's per-second buckets as the count per key: how the calls fell
    across second boundaries is the run's timing, not what the database holds."""
    if table != "rate_limit_buckets":
        return rows
    counts: Counter[str] = Counter()
    for row in rows:
        parsed = json.loads(row)
        counts[str(parsed.get("key"))] += int(parsed.get("count") or 0)
    return [json.dumps({"key": k, "count": n}) for k, n in sorted(counts.items())]


def digests(snapshot: dict[str, list[str]], ids: list[str]) -> dict[str, str]:
    """What the database held, table by table, as TS saw it: each row with its ids
    labelled (in ``ids``'s order), its instants, its random columns and what the run
    measured masked, sorted, then hashed. Only tables with rows are listed."""
    out: dict[str, str] = {}
    for table in sorted(snapshot):
        rows = sorted(_row_masked(r, ids) for r in _collapsed(table, snapshot[table]))
        if rows:
            text = json.dumps(rows, ensure_ascii=False)
            out[table] = (
                f"{len(rows)}:"
                + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]
            )
    return out


def same_database(recorded: dict[str, str], now: dict[str, str]) -> None:
    differ = sorted(
        t for t in set(recorded) | set(now) if recorded.get(t) != now.get(t)
    )
    if differ:
        shown = ", ".join(
            f"{t} ({recorded.get(t, '0:-').split(':')[0]} rows then, "
            f"{now.get(t, '0:-').split(':')[0]} now)"
            for t in differ[:6]
        )
        pytest.fail(
            "the database before this TypeScript call differs from the one TS saw "
            f"when it was recorded, so its answer does not stand for this run: {shown}"
        )


def _diff(before: dict[str, list[str]], after: dict[str, list[str]]) -> Effect:
    out: Effect = {}
    for table in sorted(set(before) | set(after)):
        b, a = Counter(before.get(table, [])), Counter(after.get(table, []))
        gone, added = sorted((b - a).elements()), sorted((a - b).elements())
        if gone or added:
            out[table] = {"deleted": gone, "inserted": added}
    return out


def _pk(row: str, keys: list[str]) -> str | None:
    """A row's primary key, as text (None for a table without one)."""
    if not keys:
        return None
    values: dict[str, Any] = json.loads(row)
    return json.dumps([values.get(k) for k in keys])


def _apply(url: str, effect: Effect) -> None:
    """Change the rows TS changed, with triggers and foreign keys off (they ran when
    TS wrote them): a row it changed (one primary key, deleted and inserted) gets
    only the columns TS changed, so the rest keep this run's values; then deletes
    and inserts."""
    with psycopg.connect(url) as conn:
        conn.execute("set local session_replication_role = replica")
        for table, change in effect.items():
            t = sql.Identifier("public", table)
            keys = [
                str(r[0])
                for r in conn.execute(
                    "select a.attname from pg_index i join pg_attribute a "
                    "on a.attrelid = i.indrelid and a.attnum = any(i.indkey) "
                    "where i.indrelid = %s::regclass and i.indisprimary",
                    (f"public.{table}",),
                ).fetchall()
            ]
            cols = [
                str(r[0])
                for r in conn.execute(
                    "select column_name from information_schema.columns "
                    "where table_schema = 'public' and table_name = %s "
                    "and is_generated = 'NEVER' order by ordinal_position",
                    (table,),
                ).fetchall()
            ]
            key_list = sql.SQL(", ").join(map(sql.Identifier, keys))
            match = (
                sql.SQL(
                    "({k}) = (select {k} from jsonb_populate_record(null::{t}, %s))"
                )
                if keys
                else sql.SQL("to_jsonb(x) = %s::jsonb")
            ).format(k=key_list, t=t)

            gone = {
                _pk(r, keys): r for r in change["deleted"] if _pk(r, keys) is not None
            }
            deleted = list(change["deleted"])
            inserted: list[str] = []
            for row in change["inserted"]:
                was = (
                    gone.pop(_pk(row, keys), None)
                    if _pk(row, keys) is not None
                    else None
                )
                if was is None:
                    inserted.append(row)
                    continue
                deleted.remove(was)
                old, new = json.loads(was), json.loads(row)
                changed = [c for c in cols if old.get(c) != new.get(c)]
                if not changed:
                    continue
                conn.execute(
                    sql.SQL(
                        "update {t} x set ({c}) = (select {c} from "
                        "jsonb_populate_record(null::{t}, %s)) where {m}"
                    ).format(
                        t=t,
                        c=sql.SQL(", ").join(map(sql.Identifier, changed)),
                        m=match,
                    ),
                    (row, row),
                )
            for row in deleted:
                conn.execute(
                    sql.SQL(
                        "delete from {t} where ctid = "
                        "(select ctid from {t} x where {m} limit 1)"
                    ).format(t=t, m=match),
                    (row,),
                )
            names = sql.SQL(", ").join(map(sql.Identifier, cols))
            for row in inserted:
                conn.execute(
                    sql.SQL(
                        "insert into {t} ({c}) overriding system value "
                        "select {c} from jsonb_populate_record(null::{t}, %s)"
                    ).format(t=t, c=names),
                    (row,),
                )


def answered(
    kind: str,
    parts: Any,
    label: str,
    live: Callable[[Path], str],
    db_url: str | None = None,
    keyed: Any = None,
) -> str:
    """TS's stdout for this call: recorded, or (when recording) run by ``live`` in the
    TS app's folder and written down. With ``db_url``, what that database held before
    the call must be what TS saw, the rows the call changed there are recorded and
    changed again on replay, and the instants already in it stand for this run's
    matched ones. ``keyed`` stands for ``parts`` in the key where they hide ids (a
    base64 body)."""
    real_began, pinned_began = anchors()
    canonical, ids = _canonical(parts if keyed is None else keyed)
    odd = machine_specific(canonical)
    if odd:
        pytest.fail(
            f"this {kind} call's key ({label!r}) holds what differs between checkouts "
            f"or machines: {'; '.join(odd)}. Pass it outside the key (a path relative "
            "to the repo, the URL through the environment)."
        )
    key = _key(kind, canonical)
    path = _path(kind, key)
    if db_url == NO_DATABASE:
        db_url = None
    before = _as_ts_stored(_snapshot(db_url), ids) if db_url is not None else None
    if before is not None:
        ids = db_ids(before, ids)
    started = (datetime.now(UTC), clock.now())
    folder = record_dir()
    if folder is None:
        if not path.exists():
            pytest.fail(
                f"no TypeScript answer recorded for this {kind} call ({key}, "
                f"{label!r}): record it from a {FROZEN_AT} checkout with "
                f"{RECORD_ENV}=<checkout>/apps/server"
            )
        _used(path)
        saved = json.loads(path.read_text(encoding="utf-8"))
        held: dict[datetime, datetime] = {}
        if before is not None:
            same_database(saved.get("database", {}), digests(before, ids))
        recorded = Run.from_json(saved["run"])
        replay = replay_run(real_began, pinned_began, started, recorded)
        if before is not None:
            # Each instant by the row that holds it; any other by its distance
            # from the start of its clock.
            held = match_by_rows(
                {
                    t: [(k, list(i)) for k, i in rows]
                    for t, rows in saved.get("rows", {}).items()
                },
                recorded,
                row_instants(before, ids),
                replay,
            )
            was = [
                at
                for at in (datetime.fromisoformat(w) for w in saved.get("instants", []))
                if at not in held
            ]
            now_free = [n for n in _db_instants(before) if n not in held.values()]
            held |= match_by_value(was, recorded, now_free, replay)

        def back(text: str) -> str:
            return moved(_from_labels(text, ids), recorded, replay, held)

        if db_url is not None and saved.get("effect"):
            _apply(
                db_url, _as_api_stores(json.loads(back(json.dumps(saved["effect"]))))
            )
        return back(str(saved["stdout"]))
    stdout = live(folder)
    run = Run(
        real_began,
        pinned_began,
        (started[0], datetime.now(UTC)),
        (started[1], clock.now()),
    )
    record: dict[str, Any] = {
        "frozen_at": FROZEN_AT,
        "label": label,
        "run": run.to_json(),
        "stdout": _to_labels(stdout, ids),
    }
    if before is not None and db_url is not None:
        record["database"] = digests(before, ids)
        record["instants"] = [a.isoformat() for a in _db_instants(before)]
        record["rows"] = row_instants(before, ids)
        effect = _diff(before, _as_ts_stored(_snapshot(db_url), ids))
        if effect:
            record["effect"] = json.loads(_to_labels(json.dumps(effect), ids))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    return stdout


def label_of(text: str) -> str:
    """The first line of a script that says something, for a recording's label."""
    for line in text.strip().splitlines():
        if line.strip():
            return line.strip()[:120]
    return ""


def bun() -> str:
    found = shutil.which("bun")
    if found is None:
        pytest.fail(f"recording with {RECORD_ENV} needs bun")
    return found


def run_bun(
    script: str,
    *,
    cwd: Path,
    env: dict[str, str],
    stdin: str | None = None,
    timeout: int = 300,
) -> str:
    """Run ``script`` with ``bun -e`` (recording only); its stdout, or the test fails
    with its stderr."""
    done = subprocess.run(
        [bun(), "--no-env-file", "--preload", str(TS_CLOCK), "-e", script],
        cwd=cwd,
        env={
            "PATH": os.environ.get("PATH", ""),
            "FOODABLE_PARITY_RUN": "1",
            # TS's Date reads the test's pinned clock, ticking on from this instant.
            "FOODABLE_TS_CLOCK_AT": clock.now().isoformat().replace("+00:00", "Z"),
            **env,
        },
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout
