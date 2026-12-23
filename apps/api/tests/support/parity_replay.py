"""Replay the TS server's recording against the api, in process.

``bun run parity:record`` ran the TypeScript server on a throwaway Postgres seeded from
``scripts/parity/seed.sql`` at one frozen Monday instant and wrote every call, its
answer and the rows it changed into ``tests/parity/goldens/``. This module does the
same run against the api so ``tests/parity/test_parity.py`` can compare:

* **The database.** The Python runner applies ``db/migrations``, then
  ``clock.sql`` (the frozen ``now()``, the deterministic ``gen_random_uuid()``
  defaults, ``TimeZone`` pinned to UTC) and ``seed.sql``, into a template; each era gets
  its own copy, as each era of the recording ran in its own process.
* **The order.** State carries from call to call and the id seam names a row after the
  call's position (``uuid5("<index>#n")``), so the calls run in ``calls.ts`` order.
  The goldens keep each call by tool, not that order, so it is read from ``calls.ts``
  itself through ``bun`` (``CALLS`` is plain data); a golden call whose spec differs
  from ``calls.ts`` fails the replay.
* **One call.** Before it: the id seam's call index (``core/ids.py``) and the SQL
  default's (``parity_ids``), the flag state, the delete switches (README "The delete
  switches"), then a snapshot of every table. The call goes over ``POST /mcp`` with the
  actor's bearer token in the era's headers. After it: a second snapshot, the switches
  put back, and the values it saves for later calls.
* **What is compared** is normalized the way the recorder normalized it
  (``parity_normalize.py``).

A call of a tool no domain registers yet is not run (its golden waits for the change
that ports it); its index is still counted, so every later call keeps its ids.
"""

import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Generator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, LiteralString, cast

import httpx
import psycopg
from psycopg import sql

from foodable_api import version as package_version
from foodable_api.core import ids, js_date
from foodable_api.core.clock import PARITY_IDS_ENV, PARITY_NOW_ENV, PARITY_RUN_ENV
from foodable_api.core.config import Settings
from foodable_api.core.db import Pools
from foodable_api.core.flags import CACHE
from foodable_api.core.js_number import js_json as js_values
from foodable_api.core.rate_limit import RateLimiter
from foodable_api.main import create_app
from foodable_api.migrate.runner import migrate
from foodable_api.registry import Domain
from foodable_api.version import repo_root
from tests.support.mcp import parse_body, rpc
from tests.support.parity_normalize import (
    js_iso_ms,
    js_json,
    local_date,
)
from tests.support.pg import APP_ROLE, TempPostgres

GOLDENS = Path(__file__).parent.parent / "parity" / "goldens"
PARITY_DIR = repo_root() / "scripts" / "parity"

# A Monday, 09:00 in New York: the instant every recording runs at (record.ts).
INSTANT = "2026-11-30T14:00:00.000Z"

TOKENS: dict[str, str] = {
    "owner": "parity-token-owner",
    "admin": "parity-token-admin",
    "member": "parity-token-member",
    "nohome": "parity-token-nohome",
    "household": "nt_hh_parity-household-token",
}

# The five recorded viewers of tools/list (recorder.ts VIEWERS).
VIEWERS: dict[str, tuple[str, str]] = {
    "household": ("household", "on"),
    "owner": ("owner", "on"),
    "admin": ("admin", "on"),
    "member": ("member", "on"),
    "flags-off": ("owner", "off"),
}

SEED_KINDS = [
    "user",
    "household",
    "store",
    "section",
    "location",
    "food",
    "fridge",
    "line",
    "recipe",
    "ingredient",
    "plan",
    "meal",
    "mealitem",
    "notification",
    "share",
    "rule",
    "water",
    "weight",
    "override",
    "rulep",
    "client",
    "movement",
    "dismissal",
    "action",
    "allergen",
    "dislike",
    "planrule",
    "import",
]
SEED_USER = {"owner": 1, "admin": 2, "member": 3, "nohome": 4}
HOUSEHOLD = "00000000-0000-4000-8000-020000000001"

# The TS recorder's snapshot EXCLUDED list (snapshot.ts, retired), plus the api's own flag table: the replay sets a call's flag
# state there the way the recorder set it in memory (setFlagsForTests), so it is the
# harness's, never a call's.
EXCLUDED = (
    "rate_limit_buckets",
    "auth_bans",
    "oauth_login_sessions",
    "parity_ids",
    "flag_assignments",
    "flag_beta_events",
    "flag_beta_members",
    "flag_eval_daily",
    "flag_snapshot",
    "feature_flag_values",
)

_SNAPSHOT_FN = """
create or replace function public.parity_snapshot(excluded text[]) returns jsonb
language plpgsql as $fn$
declare
    r record;
    out jsonb := '{}'::jsonb;
    rows jsonb;
begin
    for r in
        select tablename from pg_tables
        where schemaname = 'public' and tablename <> all (excluded)
        order by tablename
    loop
        execute format(
            case r.tablename
              when 'export_archives' then 'select coalesce(jsonb_agg((to_jsonb(t) - ''archive'') || jsonb_build_object(''archive_hex'', encode(t.archive, ''hex''))), ''[]'') from %I t'
              when 'member_avatars' then 'select coalesce(jsonb_agg((to_jsonb(t) - ''bytes'') || jsonb_build_object(''bytes_sha256'', encode(sha256(t.bytes), ''hex''), ''bytes_length'', octet_length(t.bytes))), ''[]'') from %I t'
              when 'tool_analytics' then 'select coalesce(jsonb_agg(to_jsonb(t) - ''invoked_at'' - ''duration_ms''), ''[]'') from %I t'
              when 'oauth_tokens' then 'select coalesce(jsonb_agg(to_jsonb(t) || jsonb_build_object(''token'', ''sha256:'' || left(encode(sha256(convert_to(t.token, ''UTF8'')), ''hex''), 16))), ''[]'') from %I t'
              when 'users' then 'select coalesce(jsonb_agg(to_jsonb(t) - ''last_seen_at''), ''[]'') from %I t'
              else 'select coalesce(jsonb_agg(to_jsonb(t)), ''[]'') from %I t'
            end, r.tablename) into rows;
        out := out || jsonb_build_object(r.tablename, rows);
    end loop;
    return out;
end $fn$;
"""


# -- the calls ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Call:
    """One recorded call: its place in ``calls.ts`` and its golden."""

    index: int
    tool: str
    golden: dict[str, Any]

    @property
    def id(self) -> str:
        return str(self.golden["id"])

    @property
    def actor(self) -> str:
        return str(self.golden["as"])


def find_bun() -> str | None:
    return shutil.which("bun")


def calls_ts_order() -> list[dict[str, Any]]:
    """``CALLS`` from ``scripts/parity/calls.ts``, as JSON, through ``bun``."""
    bun = find_bun()
    if bun is None:
        raise FileNotFoundError("bun is not on PATH")
    script = (
        'import { CALLS } from "./scripts/parity/calls.ts";'
        "process.stdout.write(JSON.stringify(CALLS));"
    )
    done = subprocess.run(
        [bun, "--no-env-file", "-e", script],
        cwd=repo_root(),
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return cast(list[dict[str, Any]], json.loads(done.stdout))


def load_goldens() -> dict[str, dict[str, Any]]:
    return {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(GOLDENS.glob("*.json"))
    }


def ordered_calls(
    specs: list[dict[str, Any]], goldens: Mapping[str, dict[str, Any]]
) -> list[Call]:
    """Every golden call in ``calls.ts`` order. ``<tool>#<k>`` is the k-th call of the
    tool there; its recorded spec must be the one ``calls.ts`` has now."""
    seen: dict[str, int] = {}
    calls: list[Call] = []
    for index, spec in enumerate(specs):
        tool = str(spec["tool"])
        seen[tool] = seen.get(tool, 0) + 1
        call_id = f"{tool}#{seen[tool]}"
        golden = next((c for c in goldens[tool]["calls"] if c["id"] == call_id), None)
        if golden is None:
            raise AssertionError(f"{call_id} is in calls.ts but not in its golden")
        if golden["spec"] != spec["args"] or golden["as"] != spec.get("as", "owner"):
            raise AssertionError(
                f"{call_id}: calls.ts no longer matches the golden; re-record"
            )
        calls.append(Call(index=index, tool=tool, golden=golden))
    recorded = sum(len(g["calls"]) for g in goldens.values())
    if recorded != len(calls):
        raise AssertionError(
            f"the goldens hold {recorded} calls, calls.ts {len(calls)}; re-record"
        )
    return calls


def for_era(value: Any, era: str) -> Any:
    """A golden value as the era saw it (``{"by_era": {...}}`` when they differ)."""
    found = cast(dict[str, Any], value) if isinstance(value, dict) else None
    if found is not None and set(found) == {"by_era"}:
        return found["by_era"][era]
    return cast(Any, value)


def seed_id(kind: str, n: int) -> str:
    index = SEED_KINDS.index(kind) + 1
    return f"{SEED_PREFIX}{index:02x}{n:010x}"


SEED_PREFIX = "00000000-0000-4000-8000-"


def _add_days(day: str, n: int) -> str:
    from datetime import date

    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def _iso(ms: int) -> str:
    return js_date.iso_string(ms)


def resolve_spec(spec: Any, instant: str, saved: Mapping[str, Any]) -> Any:
    """The four ``$`` forms of README "Call specs" (``spec.ts`` ``resolveSpec``)."""
    if isinstance(spec, list):
        return [resolve_spec(v, instant, saved) for v in cast(list[Any], spec)]
    if isinstance(spec, dict):
        found = cast(dict[str, Any], spec)
        if len(found) == 1:
            ((key, value),) = found.items()
            if key == "$id":
                kind, n = value
                return seed_id(kind, n)
            if key == "$date":
                return _add_days(local_date(js_iso_ms(instant)), int(value))
            if key == "$iso":
                return _iso(js_iso_ms(instant) + int(value) * 1000)
            if key == "$ref":
                if value not in saved:
                    raise KeyError(f'call spec refers to unsaved "{value}"')
                return saved[value]
        return {k: resolve_spec(v, instant, saved) for k, v in found.items()}
    return spec


def pick(value: Any, path: str) -> Any:
    cur: Any = value
    for segment in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, list):
            cur = cast(list[Any], cur)[int(segment)]
        else:
            cur = cast(dict[str, Any], cur).get(segment)
    return cur


# -- the database --------------------------------------------------------------


def _sql_file(name: str, instant: str) -> str:
    return (
        (PARITY_DIR / name).read_text(encoding="utf-8").replace("{{instant}}", instant)
    )


def _settings_sql(instant: str) -> str:
    return (
        "do $$ begin "
        "execute format('alter database %I set foodable.now = %L', current_database(), "
        f"'{instant}'); "
        "execute format('alter database %I set search_path = public, pg_catalog', "
        "current_database()); "
        "execute format('alter database %I set timezone = %L', current_database(), "
        "'UTC'); end $$;"
    )


def _create_database(pg: TempPostgres, template: str | None = None) -> str:
    name = f"parity_{uuid.uuid4().hex[:10]}"
    query = sql.SQL("create database {}").format(sql.Identifier(name))
    if template is not None:
        query = sql.SQL("{} template {}").format(query, sql.Identifier(template))
    with pg.admin() as conn:
        conn.execute(query)
    return name


def drop_database(pg: TempPostgres, name: str) -> None:
    with pg.admin() as conn:
        conn.execute(
            sql.SQL("drop database if exists {} with (force)").format(
                sql.Identifier(name)
            )
        )


async def build_template(pg: TempPostgres, instant: str = INSTANT) -> str:
    """Migrated, clock-shadowed and seeded: what every era's database copies."""
    name = _create_database(pg)
    pools = await Pools.open(pg.url_for("postgres", name), None)
    try:
        await migrate(pools.owner)
    finally:
        await pools.close()
    with psycopg.connect(pg.url_for("postgres", name), autocommit=True) as conn:
        conn.execute(cast("LiteralString", _sql_file("clock.sql", instant)))
        conn.execute(cast("LiteralString", _sql_file("seed.sql", instant)))
        from tests.support.off_fixtures import (
            ConnectionSeed,
            canned_products,
            seed_off_products,
        )

        seed_off_products(ConnectionSeed(conn), canned_products())
    return name


def copy_database(pg: TempPostgres, template: str, instant: str = INSTANT) -> str:
    """A fresh copy of the template, its database settings applied again (a template
    does not carry them)."""
    name = _create_database(pg, template)
    with psycopg.connect(pg.url_for("postgres", name), autocommit=True) as conn:
        conn.execute(cast("LiteralString", _settings_sql(instant)))
    return name


# -- snapshots -----------------------------------------------------------------

type Row = dict[str, Any]
type Snapshot = dict[str, dict[str, Row]]
type TableDiff = dict[str, list[Any]]


class Snapshotter:
    """Every table before and after a call, diffed by primary key (as the TS recorder did)."""

    def __init__(self, owner_url: str) -> None:
        self._conn = psycopg.connect(owner_url, autocommit=True)
        self._conn.execute(_SNAPSHOT_FN)
        found = self._conn.execute(
            "select c.relname, (select array_agg(a.attname order by k.ord) "
            "from unnest(i.indkey) with ordinality as k(attnum, ord) "
            "join pg_attribute a on a.attrelid = c.oid and a.attnum = k.attnum) "
            "from pg_index i join pg_class c on c.oid = i.indrelid "
            "join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'public' and i.indisprimary"
        ).fetchall()
        self._keys = {str(t): list(cols) for t, cols in found}

    def execute(self, query: str, params: Any = None) -> None:
        self._conn.execute(cast("LiteralString", query), params)

    def snapshot(self) -> Snapshot:
        row = self._conn.execute(
            "select public.parity_snapshot(%s)", (list(EXCLUDED),)
        ).fetchone()
        assert row is not None
        # As the TS recorder's JSON.parse reads them: a whole number is an int, so
        # numeric(6, 2)'s 150.00 is the golden's 150, not 150.0.
        data = cast(dict[str, list[Row]], js_values(row[0]))
        out: Snapshot = {}
        for table, rows in data.items():
            cols = self._keys.get(table)
            keyed: dict[str, Row] = {}
            for i, r in enumerate(rows):
                _hide_added_columns(table, r)
                key = (
                    "|".join(_js_string(r.get(c)) for c in cols)
                    if cols
                    else f"{i}:{js_json(r)}"
                )
                keyed[key] = r
            out[table] = keyed
        return out

    def close(self) -> None:
        self._conn.close()


# Columns added after the TS recorder ran: its goldens have no value for them, so a
# replay's rows leave them out, in a guard snapshot's rows too.
_ADDED_COLUMNS = (
    "concept",
    "concept_source",
    "fallback_product_id",
    "fallback_off_code",
    "fallback_off",
    "ai_made",
    "quick_logged",
    "typed_totals",
    "show_ai",
    "concepts_assigned_at",
)


def _hide_added_columns(table: str, row: Row) -> None:
    for column in _ADDED_COLUMNS:
        row.pop(column, None)
    if table != "agent_actions":
        return
    snapshot = row.get("snapshot")
    if not isinstance(snapshot, dict):
        return
    for change in cast(
        "list[Any]", cast("dict[str, Any]", snapshot).get("changes") or []
    ):
        for key in ("row", "after"):
            inner = cast("dict[str, Any]", change).get(key)
            if isinstance(inner, dict):
                for column in _ADDED_COLUMNS:
                    cast("dict[str, Any]", inner).pop(column, None)


def _js_string(value: Any) -> str:
    """``String(value)`` for a key column."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    return js_json(value)


def diff_snapshots(before: Snapshot, after: Snapshot) -> dict[str, TableDiff]:
    out: dict[str, TableDiff] = {}
    for table in sorted(after):
        rows = after[table]
        prev = before.get(table, {})
        diff: TableDiff = {}
        for key, row in rows.items():
            old = prev.get(key)
            if old is None:
                diff.setdefault("inserted", []).append(row)
                continue
            changes: dict[str, list[Any]] = {}
            for col in dict.fromkeys([*old, *row]):
                if js_json(old.get(col)) != js_json(row.get(col)):
                    changes[col] = [old.get(col), row.get(col)]
            if changes:
                diff.setdefault("updated", []).append({"key": key, "changes": changes})
        for key, row in prev.items():
            if key not in rows:
                diff.setdefault("deleted", []).append(row)
        if diff:
            out[table] = diff
    return out


# -- the run -------------------------------------------------------------------

PARITY_ENV = {
    PARITY_RUN_ENV: "1",
    PARITY_NOW_ENV: INSTANT,
    PARITY_IDS_ENV: "1",
}


@contextmanager
def parity_env() -> Generator[None]:
    """The seams on for the replay (``core/clock.py``, ``core/ids.py``)."""
    saved = {name: os.environ.get(name) for name in PARITY_ENV}
    os.environ.update(PARITY_ENV)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@dataclass(slots=True)
class Outcome:
    """What the api answered to one call, before normalization."""

    args: Any
    outcome: dict[str, Any]
    envelope: dict[str, Any] | None
    rows: dict[str, TableDiff]
    # The serverInfo the result's _meta carried, or ABSENT.
    server_info: Any = None


# The 2026-07-28 era's identity in every result's _meta (recorder.ts stripEnvelope).
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
PAYLOAD_KEYS = frozenset({"content", "structuredContent", "isError", "_meta"})
# A ``resources/read`` result's own fields.
READ_KEYS = frozenset({"contents", "_meta"})


class _Absent:
    def __repr__(self) -> str:
        return "ABSENT"


ABSENT: Any = _Absent()


def split_result(
    result: dict[str, Any],
    payload_keys: frozenset[str] = PAYLOAD_KEYS,
) -> tuple[dict[str, Any], dict[str, Any], Any]:
    """``(payload, envelope, server_info)``: the tool's own fields without the
    server's identity, the result's other fields (``resultType`` in the 2026-07-28
    era), and the identity its ``_meta`` carried (``ABSENT`` when none)."""
    payload = {k: v for k, v in result.items() if k in payload_keys}
    meta = payload.get("_meta")
    server_info: Any = ABSENT
    if isinstance(meta, dict) and SERVER_INFO_KEY in meta:
        found = cast(dict[str, Any], meta)
        server_info = found[SERVER_INFO_KEY]
        rest = {k: v for k, v in found.items() if k != SERVER_INFO_KEY}
        if rest:
            payload["_meta"] = rest
        else:
            payload.pop("_meta")
    envelope = {k: v for k, v in result.items() if k not in payload_keys}
    return payload, envelope, server_info


def load_lists() -> tuple[
    dict[str, dict[str, Any]], dict[str, dict[str, dict[str, dict[str, Any]]]]
]:
    """``lists/<viewer>.json`` by viewer, and ``protocol/lists.json``'s envelopes as
    ``{era: {method: {viewer: envelope}}}`` with the serverInfo taken out of
    ``_meta`` (it is checked against ``envelope.json`` on its own)."""
    lists = {
        path.stem: json.loads(path.read_text("utf-8"))
        for path in sorted((GOLDENS / "lists").glob("*.json"))
    }
    recorded = json.loads((GOLDENS / "protocol" / "lists.json").read_text("utf-8"))
    envelopes: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for era, methods in recorded.items():
        for method, groups in methods.items():
            for group in groups:
                envelope = dict(group["envelope"])
                meta = {
                    k: v
                    for k, v in envelope.pop("_meta", {}).items()
                    if k != SERVER_INFO_KEY
                }
                if meta:
                    envelope["_meta"] = meta
                for viewer in group["viewers"]:
                    envelopes.setdefault(era, {}).setdefault(method, {})[viewer] = (
                        envelope
                    )
    return lists, envelopes


def load_token_use() -> list[dict[str, Any]]:
    """``oauth/token-use.json``: every access token at the end of a run."""
    return json.loads((GOLDENS / "oauth" / "token-use.json").read_text("utf-8"))


def load_envelope() -> dict[str, list[Any] | None]:
    """``protocol/envelope.json``: per era, the serverInfo values every result's
    ``_meta`` carried (``null``: that era carries none)."""
    return json.loads((GOLDENS / "protocol" / "envelope.json").read_text("utf-8"))


def as_running(server_info: Any) -> Any:
    """A recorded serverInfo with the running version in place of the recorded one.

    ``bun run release`` bumps the root package.json, which TS's ``version()`` and the
    api's ``version()`` both read, so a bump changes this field and nothing else;
    every other field stays held to the recording."""
    if not isinstance(server_info, dict):
        return server_info
    info = cast(dict[str, Any], server_info)
    if "version" not in info:
        return info
    return {**info, "version": package_version.version()}


def handshake_as_running(result: dict[str, Any]) -> dict[str, Any]:
    """A recorded handshake result (``protocol/handshake.json``) with the running
    version: ``serverInfo`` in the 2025-11-25 era, the ``_meta`` stamp in 2026-07-28."""
    if "serverInfo" in result:
        return {**result, "serverInfo": as_running(result["serverInfo"])}
    meta = result.get("_meta")
    if isinstance(meta, dict) and SERVER_INFO_KEY in meta:
        meta = cast(dict[str, Any], meta)
        return {
            **result,
            "_meta": {**meta, SERVER_INFO_KEY: as_running(meta[SERVER_INFO_KEY])},
        }
    return result


def server_info_problem(
    got: Any, era: str, recorded: Mapping[str, list[Any] | None]
) -> str | None:
    """Why a result's serverInfo is not the recorded one for its era, or ``None``."""
    want = recorded.get(era)
    if want is None:
        if got is ABSENT:
            return None
        return f"{era}: a result's _meta carries no serverInfo, got {got!r}"
    if got is ABSENT:
        return f"{era}: the result's _meta lacks {SERVER_INFO_KEY}"
    want = [as_running(info) for info in want]
    if got not in want:
        return f"{era}: serverInfo {got!r} is not the recorded {want!r}"
    return None


@dataclass(slots=True)
class Replay:
    """One era's run: the app on its own seeded database, calls made in order."""

    era: str
    client: httpx.AsyncClient
    snapshots: Snapshotter
    ported: frozenset[str]
    calls: list[Call]
    instant: str = INSTANT
    saved: dict[str, Any] = field(default_factory=lambda: {})
    done: dict[int, Outcome] = field(default_factory=lambda: {})
    failed: dict[int, str] = field(default_factory=lambda: {})
    _next: int = 0
    _sessions: set[str] = field(default_factory=lambda: set[str]())

    async def _open_session(self, actor: str, flags: str) -> None:
        """What the recorder's session opening does to the database: the bearer check
        stamps the token's ``last_used_at`` then, outside any one call's rows. It
        opens one for each viewer before its first call (the viewers pass, on the
        same database) and one for an actor before its first call as that actor."""
        if f"{actor}:{flags}" in self._sessions:
            return
        self._sessions.add(f"{actor}:{flags}")
        self._flags(flags)
        res = await rpc(
            self.client,
            "tools/list",
            {},
            era=self.era,
            headers={"authorization": f"Bearer {TOKENS[actor]}"},
        )
        body = parse_body(res)
        assert "error" not in body, body

    def ran_every_call(self) -> bool:
        return self._next >= len(self.calls)

    async def tokens_at_the_end(self) -> list[Row]:
        """Every access token once every ported call has run, secret as a short hash
        (the recording's ``oauth/token-use.json``)."""
        if self.calls:
            last = self.calls[-1]
            with contextlib.suppress(KeyError, AssertionError):
                await self.outcome_of(last)
        return list(self.snapshots.snapshot().get("oauth_tokens", {}).values())

    async def outcome_of(self, call: Call) -> Outcome:
        """The call's answer, running every earlier ported call first, in order."""
        for actor, flags in VIEWERS.values():
            await self._open_session(actor, flags)
        while self._next <= call.index:
            current = self.calls[self._next]
            self._next += 1
            if current.tool not in self.ported:
                continue
            try:
                self.done[current.index] = await self._make(current)
            except Exception as error:
                self.failed[current.index] = f"{type(error).__name__}: {error}"
        if call.index in self.failed:
            raise AssertionError(f"{call.id} could not run: {self.failed[call.index]}")
        return self.done[call.index]

    def _flags(self, state: str) -> None:
        self.snapshots.execute(
            "insert into public.feature_flag_values (household_id, name, value) "
            "values (%s, 'mcp-share-links', %s::jsonb) on conflict (household_id, name) "
            "do update set value = excluded.value",
            (HOUSEHOLD, "true" if state == "on" else "false"),
        )
        CACHE.invalidate()

    def _switches(
        self, switches: Mapping[str, str] | None, actor: str
    ) -> list[tuple[str, tuple[Any, ...]]]:
        """Sets the call's agent switches; the statements that set them back."""
        undo: list[tuple[str, tuple[Any, ...]]] = []
        if switches and switches.get("household") == "off":
            self.snapshots.execute(
                "update public.households set household_preferences = jsonb_set("
                "coalesce(household_preferences, '{}'::jsonb), "
                "'{agents.destructive_allowed}', 'false'::jsonb)"
            )
            undo.append(
                (
                    "update public.households set household_preferences = "
                    "household_preferences - 'agents.destructive_allowed'",
                    (),
                )
            )
        if switches and switches.get("person") == "on":
            person = seed_id("user", SEED_USER[actor])
            setting = (
                "update public.household_members set agents_can_delete = %s "
                "where user_id = %s::uuid"
            )
            self.snapshots.execute(setting, (True, person))
            undo.append((setting, (actor == "owner", person)))
        return undo

    async def _make(self, call: Call) -> Outcome:
        golden = call.golden
        args = resolve_spec(golden["spec"], self.instant, self.saved)
        await self._open_session(call.actor, str(golden.get("flags", "on")))
        self._flags(str(golden.get("flags", "on")))
        ids.set_parity_call(call.index)
        self.snapshots.execute(
            "update public.parity_ids set call = %s, n = 0", (call.index,)
        )
        undo = self._switches(golden.get("switches"), call.actor)
        before = self.snapshots.snapshot()
        res = await rpc(
            self.client,
            "tools/call",
            {"name": call.tool, "arguments": args},
            era=self.era,
            headers={"authorization": f"Bearer {TOKENS[call.actor]}"},
        )
        body = parse_body(res)
        after = self.snapshots.snapshot()
        for statement, params in reversed(undo):
            self.snapshots.execute(statement, params)
        envelope: dict[str, Any] | None = None
        server_info: Any = ABSENT
        if "error" in body:
            error = cast(dict[str, Any], body["error"])
            outcome: dict[str, Any] = {
                "error": {
                    "code": error.get("code"),
                    "message": error.get("message"),
                    "data": error.get("data"),
                }
            }
        else:
            payload, envelope, server_info = split_result(
                cast(dict[str, Any], body["result"])
            )
            outcome = {"result": payload}
            self._save(golden.get("save") or {}, payload)
        return Outcome(
            args=args,
            outcome=outcome,
            envelope=envelope,
            rows=diff_snapshots(before, after),
            server_info=server_info,
        )

    def _save(self, save: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        for name, how in save.items():
            if isinstance(how, str):
                value = pick(result.get("structuredContent"), how)
            else:
                text = "\n".join(
                    str(c.get("text", ""))
                    for c in cast(list[dict[str, Any]], result.get("content") or [])
                )
                found = re.search(str(how["text"]), text)
                value = found.group(1) if found else None
            self.saved[name] = value

    async def listed(self, viewer: str) -> list[dict[str, Any]]:
        """``tools/list`` as ``viewer`` sees it."""
        actor, flags = VIEWERS[viewer]
        self._flags(flags)
        res = await rpc(
            self.client,
            "tools/list",
            {},
            era=self.era,
            headers={"authorization": f"Bearer {TOKENS[actor]}"},
        )
        body = parse_body(res)
        assert "error" not in body, body
        return cast(list[dict[str, Any]], body["result"]["tools"])

    async def _viewer_rpc(
        self, viewer: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        actor, flags = VIEWERS[viewer]
        self._flags(flags)
        res = await rpc(
            self.client,
            method,
            params,
            era=self.era,
            headers={"authorization": f"Bearer {TOKENS[actor]}"},
        )
        return parse_body(res)

    async def listed_resources(self, viewer: str) -> list[dict[str, Any]]:
        """``resources/list`` as ``viewer`` sees it."""
        body = await self._viewer_rpc(viewer, "resources/list", {})
        assert "error" not in body, body
        return cast(list[dict[str, Any]], body["result"]["resources"])

    async def read_resource(self, viewer: str, uri: str) -> Outcome:
        """``resources/read`` as ``viewer``: the recorded read's shape (``contents``
        or ``error``), the result's envelope and its serverInfo."""
        body = await self._viewer_rpc(viewer, "resources/read", {"uri": uri})
        if "error" in body:
            error = cast(dict[str, Any], body["error"])
            got = {"code": error.get("code"), "message": error.get("message")}
            if "data" in error:
                got["data"] = error["data"]
            return Outcome(
                args={"uri": uri},
                outcome={"error": got, "uri": uri},
                envelope=None,
                rows={},
                server_info=ABSENT,
            )
        payload, envelope, server_info = split_result(
            cast(dict[str, Any], body["result"]), READ_KEYS
        )
        return Outcome(
            args={"uri": uri},
            outcome={**payload, "uri": uri},
            envelope=envelope,
            rows={},
            server_info=server_info,
        )


def parity_settings(owner_url: str, app_url: str) -> Settings:
    return Settings.from_env(
        {
            "DATABASE_URL": owner_url,
            "DATABASE_APP_URL": app_url,
            "SESSION_SECRET": "parity-session-secret-0123456789abcdef",
            "OAUTH_CLIENT_ID": "parity-client",
            "OAUTH_CLIENT_SECRET": "parity-client-secret",
            "OFF_USER_AGENT": "Foodable parity (parity@example.invalid)",
            "APP_ENV": "test",
        }
    )


def limiter_clock() -> Callable[[], int]:
    """As TS's recorder does (``recorder.ts``): the ``/mcp`` gate's limiter gets a
    clock of its own that moves two minutes a read, so no replay trips the
    60-a-minute limit and the limiter itself still runs."""
    now = int(time.time() * 1000)

    def tick() -> int:
        nonlocal now
        now += 120_000
        return now

    return tick


@asynccontextmanager
async def replaying(
    pg: TempPostgres,
    template: str,
    era: str,
    domains: list[Domain],
    ported: frozenset[str],
    calls: list[Call],
) -> AsyncGenerator[Replay]:
    """One era's replay: its own database, the app's lifespan, the seams on.

    The lifespan runs in a task of its own: its task groups must be left by the task
    that entered them, and a module fixture is set up and torn down by different ones.
    """
    name = copy_database(pg, template)
    owner_url = pg.url_for("postgres", name)
    app_url = pg.url_for(APP_ROLE, name)
    snapshots = Snapshotter(owner_url)
    ready: asyncio.Future[Replay] = asyncio.get_running_loop().create_future()
    stop = asyncio.Event()

    async def hold() -> None:
        app = create_app(parity_settings(owner_url, app_url), domains=domains)
        app.state.rate_limiter = RateLimiter(limiter_clock())
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://parity.local"
            ) as client:
                ready.set_result(
                    Replay(
                        era=era,
                        client=client,
                        snapshots=snapshots,
                        ported=ported,
                        calls=calls,
                    )
                )
                await stop.wait()

    try:
        with parity_env():
            task = asyncio.create_task(hold())
            try:
                done, _ = await asyncio.wait(
                    {task, ready}, return_when=asyncio.FIRST_COMPLETED
                )
                if task in done:
                    task.result()
                yield ready.result()
            finally:
                stop.set()
                await task
    finally:
        CACHE.invalidate()
        snapshots.close()
        drop_database(pg, name)


class EraReplays:
    """One replay open at a time, switched when a test asks for another.

    Each app installs its pools for the whole process (``core/db.install``), so two
    cannot be open at once: the tests run era by era. A replay is for ``calls`` (the
    calls of the era in order, from its first test) or for ``list`` (``tools/list``
    on the untouched seed, as the recorder listed before any call).
    """

    def __init__(
        self,
        pg: TempPostgres,
        template: str,
        domains: list[Domain],
        ported: frozenset[str],
        calls: list[Call],
    ) -> None:
        self._args = (pg, template, domains, ported, calls)
        self._key: tuple[str, str] | None = None
        self._open: Any = None
        self._replay: Replay | None = None
        self._finished: set[tuple[str, str]] = set()
        self._tokens: dict[str, list[Row]] = {}

    async def tokens_at_the_end(self, era: str) -> list[Row] | None:
        """The era's tokens once every call ran (``Replay.tokens_at_the_end``): kept
        when its replay closed after its last call; ``None`` when it closed before."""
        if era in self._tokens:
            return self._tokens[era]
        if (era, "calls") in self._finished:
            return None
        return await (await self.of(era)).tokens_at_the_end()

    async def of(self, era: str, purpose: str = "calls") -> Replay:
        key = (era, purpose)
        if self._key == key and self._replay is not None:
            return self._replay
        if key in self._finished and purpose == "calls":
            raise AssertionError(f"the {era} calls were already replayed and closed")
        await self.close()
        pg, template, domains, ported, calls = self._args
        self._open = replaying(pg, template, era, domains, ported, calls)
        opened: Replay = await self._open.__aenter__()
        self._replay = opened
        self._key = key
        return opened

    async def close(self) -> None:
        if self._open is not None:
            replay = self._replay
            opened, self._open, self._replay = self._open, None, None
            if self._key is not None:
                self._finished.add(self._key)
                era, purpose = self._key
                if (
                    purpose == "calls"
                    and replay is not None
                    and replay.ran_every_call()
                ):
                    self._tokens[era] = await replay.tokens_at_the_end()
            await opened.__aexit__(None, None, None)
