"""The one way to a database connection: ``run(actor)`` (I4, Q2, Q18).

Two pools, as in production today: ``DATABASE_APP_URL`` connects as ``foodable_app``,
which row level security binds, for people and the household token; ``DATABASE_URL``
is the owner, for system work. ``async with run(actor) as tx`` opens one transaction on
the actor's pool and sets ``statement_timeout``, ``TimeZone`` and the two settings the
policies read (``request.jwt.claim.sub``, ``app.household_id``), all transaction-local.

There are always two pools, also when ``DATABASE_APP_URL`` is unset and both connect
with ``DATABASE_URL`` (the rollback in docs/self-hosting.md, compose and dev). One pool
would deadlock: a system run inside a person's run holds the person's connection while
it asks for a second one, so ``POOL_MAX_SIZE`` such requests at once would all wait for
a connection none of them frees. With two pools a person's run holds an app connection
and waits on the owner pool, and a system run never waits on the app pool (a person's
run inside a system run is refused), so no wait can close into a cycle.

A nested run for the same actor reuses the transaction, so a multi-step write stays
atomic; one for another actor or timeout is refused (see ``run``). A system run inside a
person's run gets its own owner transaction; a person's run inside a system run is
refused. One other module opens a connection, and only that one (a test scans for
it): ``core/jobs.py``, whose scheduler keeps its own owner connection outside the pools
because a session advisory lock (the job's ``pg_try_advisory_lock``) lives as long as
the connection that took it, and a pool connection goes back to the pool after each
use. So a user action still cannot reach the owner pool by mistake.
"""

import asyncio
import base64
import binascii
import json
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any, LiteralString, cast

import psycopg
from psycopg import AsyncConnection, sql
from psycopg.pq import TransactionStatus
from psycopg.rows import DictRow, dict_row
from psycopg.types.string import StrDumperUnknown
from psycopg_pool import AsyncConnectionPool

from foodable_api.core import ids
from foodable_api.core.actor import Actor, SystemActor, jwt_sub_and_household
from foodable_api.core.js_text import has_lone_surrogate, to_usv

logger = logging.getLogger("foodable.db")

DEFAULT_TIMEOUT_MS = 15_000
POOL_MAX_SIZE = 10
PING_TIMEOUT_S = 3.0

APP_RUN_IN_SYSTEM_TX_MESSAGE = (
    "run() for a user or household inside a system transaction: the system "
    "transaction runs on the owner connection, and a separate app transaction "
    "would neither see its uncommitted rows nor roll back with it. Finish the "
    "system transaction first, or do the work as the system."
)

NESTED_RUN_ACTOR_MESSAGE = (
    "run() nested inside another run() on the same pool with a different actor: "
    "the outer transaction keeps the identity it started with, so the inner work "
    "would run as someone else's. Finish the outer run first, or pass the same actor."
)
NESTED_RUN_TIMEOUT_MESSAGE = (
    "run() nested inside another run() on the same pool with a different timeout_ms: "
    "the outer transaction keeps the statement_timeout it started with. Finish the "
    "outer run first, or leave timeout_ms out to inherit it."
)

ABORTED_TRANSACTION_MESSAGE = (
    "run() ended normally, but a statement inside it failed and the error was "
    "caught, so the transaction was aborted and nothing in it was committed. Let "
    "the error end the run, or give each unit that may fail its own run()."
)

type Query = LiteralString | sql.SQL | sql.Composed
type Params = Sequence[Any] | None
type Pool = AsyncConnectionPool[AsyncConnection[DictRow]]
type Fence = Callable[[Tx], Awaitable[None]]


class AppRunInSystemTxError(RuntimeError):
    """A person's or the household's run was opened inside a system transaction."""


class NestedRunMismatchError(RuntimeError):
    """A nested ``run`` asked for another actor or timeout than the outer transaction."""


class OpenTransactionError(RuntimeError):
    """A top-level-only call (``top_level_only``) was made inside an open ``run``."""


class AbortedTransactionError(RuntimeError):
    """A ``run`` body returned normally from a transaction a caught error aborted."""


class DatabaseError(RuntimeError):
    """A failed statement, worded as the Bun adapters word it (``pgError``,
    ``nutritionFailed``): ``Failed to <context>: <message>``. The driver's error is
    the ``__cause__``, so a caller can still read its SQLSTATE."""


class _UsvStrDumper(StrDumperUnknown):
    """A ``str`` parameter as Bun.sql sends a JS string: UTF-8, each lone surrogate as
    U+FFFD (UTF-8 cannot hold one, and psycopg would raise ``UnicodeEncodeError``).
    A NUL is still refused before it is sent: text in the protocol cannot hold one."""

    def dump(self, obj: str) -> Any:
        return super().dump(to_usv(obj) if has_lone_surrogate(obj) else obj)


psycopg.adapters.register_dumper(str, _UsvStrDumper)

# psycopg refuses a NUL in a text parameter itself; Bun.sql sends it, and Postgres
# refuses it with this message (SQLSTATE 22021), which is what the Bun app shows.
_CLIENT_NUL = "PostgreSQL text fields cannot contain NUL (0x00) bytes"
POSTGRES_NUL = 'invalid byte sequence for encoding "UTF8": 0x00'


def error_message(err: BaseException) -> str:
    """The message Bun.sql gives an error: Postgres's primary message alone.

    ``str()`` of a psycopg error adds the server's ``DETAIL:``, ``HINT:`` and
    ``CONTEXT:`` lines (a bound parameter's value among them); the Bun app never
    shows them, so neither does an answer here. A NUL in a parameter, which psycopg
    refuses before Postgres sees it, is worded as Postgres refuses it.
    """
    if isinstance(err, psycopg.DataError) and str(err) == _CLIENT_NUL:
        return POSTGRES_NUL
    if isinstance(err, psycopg.Error):
        primary = err.diag.message_primary
        if primary:
            return primary
        return str(err).split("\n", 1)[0]
    return str(err)


def db_failed(context: str, err: BaseException) -> DatabaseError:
    """``pgError(context, err)``: ``Failed to <context>: <message>``."""
    failed = DatabaseError(f"Failed to {context}: {error_message(err)}")
    failed.__cause__ = err
    return failed


@contextmanager
def failing_as(context: str) -> Generator[None]:
    """Word a failed statement in the block as ``db_failed(context, err)``.

    The ``try { … } catch (err) { throw pgError(context, err) }`` of a Bun adapter: a
    driver error and a row-count error (``Tx.one``) become ``DatabaseError``; any
    other exception passes through as it is.
    """
    try:
        yield
    except (psycopg.Error, LookupError) as err:
        raise db_failed(context, err) from err


# ---- row locks whose set is read before it is locked

RELOCK_TRIES = 8


def widen_set[T](held: frozenset[T], wanted: frozenset[T]) -> frozenset[T]:
    """``lock_until_stable``'s ``widen`` for a plain set of rows: both."""
    return held | wanted


async def lock_until_stable[Plan](
    tx: Tx,
    plan: Callable[[], Awaitable[Plan]],
    lock: Callable[[Plan], Awaitable[object]],
    widen: Callable[[Plan, Plan], Plan],
) -> Plan:
    """Takes the row locks a write needs when which rows those are is read without a
    lock: ``plan`` reads them, ``lock`` takes them (in the api's lock order, each
    step by id), then ``plan`` is read again. When it named rows (or modes) the
    locks did not cover, ``widen(held, now)`` is the bigger plan, and the locks are
    given back, as a savepoint rolled back releases the row locks taken after it,
    and taken again, in order, with the new rows. A row that joined the set is
    never locked late, after rows that sort above it: a write holding it and
    waiting for one of those would close a deadlock. Returns the plan held.

    Each pass but the last runs in a savepoint; after ``RELOCK_TRIES`` passes the
    last one keeps its locks and locks what joined since, late, as a write did
    before this existed."""
    held = await plan()
    for _ in range(RELOCK_TRIES):
        async with tx.connection.transaction() as savepoint:
            await lock(held)
            wider = widen(held, await plan())
            if wider == held:
                return held
            raise psycopg.Rollback(savepoint)
        held = wider
    await lock(held)
    wider = widen(held, await plan())
    if wider != held:
        await lock(wider)
    return wider


# ---- keyset pages (I8: a list endpoint takes ``limit`` and ``cursor``)

DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 500


def encode_cursor(at: str, row_id: str) -> str:
    """The opaque ``cursor`` after a row of a list ordered by ``(at, id)``."""
    raw = json.dumps([at, row_id], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(text: str) -> tuple[str, str]:
    """``(at, id)`` from ``encode_cursor``; ``ValueError`` unless it holds an ISO
    instant and a uuid, so a tampered cursor never reaches a query."""
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        at, row_id = json.loads(raw)
        datetime.fromisoformat(at)
        uuid.UUID(row_id)
    except (binascii.Error, TypeError, ValueError, UnicodeDecodeError) as err:
        raise ValueError("not a cursor this api gave") from err
    return str(at), str(row_id)


async def _sweep(pool: Pool) -> None:
    """``pool.check()``: test every idle connection and drop the dead ones at once."""
    try:
        await pool.check()
    except Exception:
        logger.warning(
            "[db] sweeping the pool for dead connections failed", exc_info=True
        )


async def _keep_alive(connection: AsyncConnection[DictRow]) -> None:
    """The pool's ``configure=``: the server probes this client (``SERVER_KEEPALIVES``,
    the migration runner's and the jobs lock connection's), so a replica cut off in
    the middle of a transaction frees its row and advisory locks within about a minute
    instead of the OS socket timeout. A server that refuses one (a platform or version
    without it) only loses that shortcut: it is logged and the connection is used."""
    from foodable_api.migrate.runner import (
        SERVER_KEEPALIVES,
    )  # runner imports this module

    for name, value in SERVER_KEEPALIVES:
        try:
            await connection.execute("select set_config(%s, %s, false)", (name, value))
        except psycopg.Error as err:
            logger.warning("[db] could not set the server's %s: %s", name, err)


def _new_pool(url: str, connect_timeout: float) -> Pool:
    # The client probes the server too (libpq ``keepalives_*``, unless the URL sets
    # its own), so a vanished server fails a statement instead of hanging it.
    from foodable_api.migrate.runner import (
        with_client_keepalives,
    )  # runner imports this module

    sweeping: asyncio.Task[None] | None = None

    async def check(connection: AsyncConnection[DictRow]) -> None:
        """The pool's ``check=``: psycopg's own liveness probe (``select`` of nothing).

        ``AsyncConnectionPool.check_connection`` is typed for tuple rows, and ours are
        dicts; the probe reads no row, so the cast is only for the type checker.

        One dead connection means the others are dead too (a Postgres restart or
        failover kills them all), and the pool backs off 1 s, 2 s, 4 s, ... after each
        one that fails the check, so a request would spend its whole timeout on them.
        A sweep tests the rest at once, so the retry finds a fresh connection.
        """
        nonlocal sweeping
        try:
            await AsyncConnectionPool.check_connection(
                cast("AsyncConnection[Any]", connection)
            )
        except Exception:
            if sweeping is None or sweeping.done():
                # The task is kept in ``sweeping``: the loop holds tasks weakly.
                sweeping = asyncio.get_running_loop().create_task(_sweep(pool))
            raise

    pool = AsyncConnectionPool[AsyncConnection[DictRow]](
        with_client_keepalives(url),
        min_size=0,
        max_size=POOL_MAX_SIZE,
        max_idle=30,
        timeout=connect_timeout,
        open=False,
        # A connection the server dropped (a Postgres restart or failover, a proxy or
        # idle timeout) is found when the pool hands it out and replaced, instead of
        # failing the request that happened to be given it.
        check=check,
        configure=_keep_alive,
        # Prepared statements off: the same as the Bun pools, and safe behind a
        # transaction-pooling proxy. Rows come back as dicts.
        kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row},
    )
    return pool


@dataclass(slots=True)
class Pools:
    owner: Pool
    app: Pool

    @classmethod
    async def open(
        cls, owner_url: str, app_url: str | None, *, connect_timeout: float = 15
    ) -> Pools:
        """Open the pools without waiting for a connection: /readyz reports the rest."""
        owner = _new_pool(owner_url, connect_timeout)
        # Names the variable, never the URL: it carries the password.
        if app_url:
            app = _new_pool(app_url, connect_timeout)
            logger.info(
                "[db] app connections use DATABASE_APP_URL; "
                "system work and migrations use DATABASE_URL"
            )
        else:
            # Its own pool on the same URL, not the owner's (see the module docstring).
            app = _new_pool(owner_url, connect_timeout)
            logger.info(
                "[db] DATABASE_APP_URL is unset: app connections use DATABASE_URL, "
                "so row level security is not enforced"
            )
        await owner.open(wait=False)
        await app.open(wait=False)
        return cls(owner=owner, app=app)

    async def close(self) -> None:
        await self.owner.close()
        await self.app.close()

    async def ping(self, limit_s: float = PING_TIMEOUT_S) -> None:
        """``select 1`` on each pool; raises when either cannot answer in time."""
        for pool in (self.owner, self.app):
            async with pool.connection(timeout=limit_s) as conn:
                await conn.execute("select 1")


class Tx:
    """One open transaction: the only thing a repository is handed."""

    def __init__(self, connection: AsyncConnection[DictRow]) -> None:
        self.connection = connection

    async def execute(self, query: Query, params: Params = None) -> None:
        await self.connection.execute(query, params)

    async def fetch(self, query: Query, params: Params = None) -> list[dict[str, Any]]:
        """Plain rows as dicts, in the driver's own Python types."""
        cursor = await self.connection.execute(query, params)
        return [dict(row) for row in await cursor.fetchall()]

    async def rows(self, query: Query, params: Params = None) -> list[dict[str, Any]]:
        """Rows in the shape Postgres gives ``json_agg``: ISO text for timestamps.

        The session runs on ``TimeZone=UTC``, so ``timestamptz`` values read
        ``+00:00``, as the Bun app's ``rows()`` returns them.
        """
        wrapped = sql.SQL(
            "with w as ({}) select coalesce(json_agg(w), '[]'::json) as rows from w"
        ).format(sql.SQL(query) if isinstance(query, str) else query)
        cursor = await self.connection.execute(wrapped, params)
        row = await cursor.fetchone()
        if row is None:
            return []
        return cast(list[dict[str, Any]], row["rows"])

    async def one(self, query: Query, params: Params, what: str) -> dict[str, Any]:
        got = await self.rows(query, params)
        if len(got) != 1:
            raise LookupError(f"{what}: expected 1 row, got {len(got)}")
        return got[0]

    async def maybe_one(
        self, query: Query, params: Params, what: str
    ) -> dict[str, Any] | None:
        got = await self.rows(query, params)
        if not got:
            return None
        if len(got) != 1:
            raise LookupError(f"{what}: expected 1 row, got {len(got)}")
        return got[0]


@dataclass(slots=True)
class _Active:
    tx: Tx
    system: bool
    # What the transaction was started with: ``(jwt sub, household id)`` and the timeout.
    identity: tuple[str, str]
    timeout_ms: int
    open: bool = True


# One value per task: the transaction the current run() call chain is inside.
_active: ContextVar[_Active | None] = ContextVar("foodable_db_active", default=None)
_installed: Pools | None = None
# A check every new transaction runs first (``fenced``).
_fence: ContextVar[Fence | None] = ContextVar("foodable_db_fence", default=None)


def install(pools: Pools) -> None:
    """Make ``pools`` the ones ``run`` uses (the app's lifespan, a test)."""
    global _installed
    _installed = pools


def uninstall() -> None:
    global _installed
    _installed = None


def current_pools() -> Pools:
    if _installed is None:
        raise RuntimeError("the database pools are not installed: start the app first")
    return _installed


def in_transaction() -> bool:
    """Whether the caller is inside an open ``run`` (a nested run would join it)."""
    active = _active.get()
    return active is not None and active.open


@contextmanager
def fenced(fence: Fence) -> Generator[None]:
    """Runs ``fence`` as the first statement of every transaction ``run`` opens in this
    context, and in the tasks started in it; a fence that raises leaves its
    transaction empty and rolled back. A nested run that joins an open transaction
    is not checked again. The jobs scheduler fences each run (core/jobs.py)."""
    token = _fence.set(fence)
    try:
        yield
    finally:
        _fence.reset(token)


def top_level_only(what: str, why: str) -> None:
    """Refuses ``what`` inside an open ``run``, where it would join the caller's
    transaction; ``why`` says what would go wrong."""
    if in_transaction():
        raise OpenTransactionError(
            f"{what} was called inside an open run(): {why} "
            "Call it at the top level, after the caller's run has finished."
        )


@asynccontextmanager
async def run(actor: Actor, *, timeout_ms: int | None = None) -> AsyncGenerator[Tx]:
    """One transaction with the actor's settings applied, on the actor's pool.

    ``timeout_ms`` is the statement timeout (``DEFAULT_TIMEOUT_MS`` when left out). Inside
    another ``run`` the rules are:

    * the same identity (the same ``request.jwt.claim.sub`` and ``app.household_id``)
      joins the outer transaction, so a multi-step write stays atomic; a ``timeout_ms``
      left out inherits the outer one, one that is given must equal it;
    * a different person, household or timeout is refused with
      ``NestedRunMismatchError``: the transaction keeps the settings it started with, and
      running the inner work under them would apply someone else's row level security;
    * a system run inside a person's run gets its own owner transaction; a person's run
      inside a system run is refused (``AppRunInSystemTxError``). Both hold with or
      without ``DATABASE_APP_URL``: the two pools exist either way.

    A body that returns normally from a transaction a caught error aborted raises
    ``AbortedTransactionError``, the commit it would get being a silent rollback.
    """
    pools = current_pools()
    system = isinstance(actor, SystemActor)
    pool = pools.owner if system else pools.app
    jwt_sub, household_id = jwt_sub_and_household(actor)
    outer = _active.get()
    if outer is not None and outer.open:
        if system == outer.system:
            if outer.identity != (jwt_sub, household_id):
                raise NestedRunMismatchError(NESTED_RUN_ACTOR_MESSAGE)
            if timeout_ms is not None and timeout_ms != outer.timeout_ms:
                raise NestedRunMismatchError(NESTED_RUN_TIMEOUT_MESSAGE)
            yield outer.tx
            _raise_if_aborted(outer.tx)
            return
        if outer.system:
            raise AppRunInSystemTxError(APP_RUN_IN_SYSTEM_TX_MESSAGE)

    effective_timeout_ms = DEFAULT_TIMEOUT_MS if timeout_ms is None else timeout_ms
    fence = _fence.get()
    async with pool.connection() as connection, connection.transaction():
        tx = Tx(connection)
        if fence is not None:
            # First, so a transaction the fence refuses has run nothing.
            await fence(tx)
        await tx.execute(
            "select set_config('statement_timeout', %s, true), "
            "set_config('TimeZone', 'UTC', true), "
            "set_config('request.jwt.claim.sub', %s, true), "
            "set_config('app.household_id', %s, true)",
            (str(effective_timeout_ms), jwt_sub, household_id),
        )
        if ids.parity_call_follows_db():
            await _follow_parity_call(tx)
        active = _Active(
            tx=tx,
            system=system,
            identity=(jwt_sub, household_id),
            timeout_ms=effective_timeout_ms,
        )
        token = _active.set(active)
        try:
            yield tx
            _raise_if_aborted(tx)
        finally:
            active.open = False
            _active.reset(token)


async def _follow_parity_call(tx: Tx) -> None:
    """Parity runs only: take the call index the harness wrote to ``parity_ids``."""
    present = await tx.rows("select to_regclass('public.parity_ids') is not null as ok")
    if not present[0]["ok"]:
        return
    found = await tx.rows("select call from public.parity_ids limit 1")
    if found:
        ids.follow_parity_call(int(found[0]["call"]))


def _raise_if_aborted(tx: Tx) -> None:
    """A body that returned normally from an aborted transaction: its commit would be
    a silent rollback, so the run raises (``AbortedTransactionError``) instead."""
    if tx.connection.info.transaction_status == TransactionStatus.INERROR:
        raise AbortedTransactionError(ABORTED_TRANSACTION_MESSAGE)


async def advisory_xact_lock(tx: Tx, key: str) -> None:
    """Hold ``pg_advisory_xact_lock(hashtextextended(key, 0))`` until the commit."""
    await tx.execute(
        "select pg_advisory_xact_lock(hashtextextended(%s::text, 0))", (key,)
    )


async def advisory_xact_lock_shared(tx: Tx, key: str) -> None:
    await tx.execute(
        "select pg_advisory_xact_lock_shared(hashtextextended(%s::text, 0))", (key,)
    )


async def advisory_xact_lock_id(tx: Tx, number: int) -> None:
    """A raw bigint lock, as the login-session cap's 7314002."""
    await tx.execute("select pg_advisory_xact_lock(%s::bigint)", (number,))
