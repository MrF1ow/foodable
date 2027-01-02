"""Background jobs, one replica at a time.

The api runs every sweep. A ``Scheduler`` starts in the api's lifespan with one task
per ``Job``: it waits ``first_after``, then runs the job every ``every``.

The lock. A job runs only on the replica that holds its session advisory lock,
``hashtextextended('job:' || name, 0)``, taken with ``pg_try_advisory_lock`` on the
scheduler's own owner connection (the lock connection; not a pool connection, because
a session lock lives as long as its connection). Once taken it is kept, so the replica
that has it runs the job every interval and every other replica skips it, and a job
never runs twice in one interval. When the holder stops or its connection dies,
Postgres frees it and the next replica to wake up takes it.

A job has TypeScript's shape. Its body opens its own ``run(...)`` calls, as the system
or as a household, each its own transaction and commit, so a failing item or
household is logged and the others still commit, and a row or advisory lock a write
takes lasts only as long as that write's transaction.

The fence. While a job runs, every transaction a ``run`` opens for it (in the job's
task, or a task it starts) first checks, as its first statement, that the lock
connection's backend still holds the job's lock (``pg_locks`` with that backend's
pid). When it does not, the check raises ``JobLockLostError`` and that transaction
writes nothing, and the run is reported ``lock_lost`` even if the body caught the
error. A task the run leaves behind is refused once the run's tick returns, even
when a later run has retaken the lock on the same connection. The scheduler also
watches the lock connection while a run is in flight (``WATCH_INTERVAL_S``) and
cancels the run's task as soon as the connection dies: within about 50 ms when the
server ends the session, and within about 20 s on a half-open connection (the
``WATCH_PING_EVERY_S`` ping, its ``LOCK_STATEMENT_TIMEOUT_S``, then psycopg's cancel
and drain). Another replica cannot take the lock sooner, since the server keeps the
session (and its lock) until its keepalives give up, after about a minute.

So once the lock is gone no later transaction of the run can commit. The one window
left is a transaction that passed the check just before the lock went: it may still
commit while another replica starts the job. It is one transaction of one item, it
lasts until its commit (each statement within the run's ``statement_timeout``), and
the watcher cancels it once it sees the connection die. Every core job is a single
idempotent statement over rows past a cut-off (``agent-action-purge`` nulls expired
snapshots, the session, rate-limit and OAuth client sweeps delete old rows), so a
second run beside it changes nothing more. A domain job must be idempotent per item
in the same way.

The TypeScript server's timers take no such lock (``setInterval`` per process, with an
in-process overlap flag only). While both servers run against one database a job may
therefore run once in each; every job here is idempotent, so running it twice is
harmless.

A failing job is logged and runs again at its next interval, its lock kept; a database
that cannot be reached skips the run; an error nobody expected is logged and the loop
keeps its interval, so no job ever stops for the life of the process. A run gets
``Job.limit`` (its ``time_limit``, or else its interval): past it the run is cancelled,
its open transaction rolls back and the lock is let go, so a hung run never keeps a
job from every replica. Only the scheduler's own limit counts as that: a
``TimeoutError`` the job raises itself is an ordinary failure.

Every statement on the lock connection has ``LOCK_STATEMENT_TIMEOUT_S``, and the
connection has TCP keepalives both ways (the migration runner's), so a half-open
connection holds up the jobs of a replica for about 20 s at most, and a vanished replica's
session (and its locks) is ended by the server within about a minute.
"""

import asyncio
import logging
import select
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

import psycopg

from foodable_api.core.auth.login_sessions import sweep_login_sessions
from foodable_api.core.auth.oauth import sweep_unused_clients
from foodable_api.core.auth.site_sessions import sweep_sessions
from foodable_api.core.db import Tx, fenced
from foodable_api.core.guard import purge_expired_snapshots
from foodable_api.core.rate_limit import sweep_stale
from foodable_api.migrate.runner import SERVER_KEEPALIVES, with_client_keepalives

logger = logging.getLogger("foodable.jobs")

CONNECT_TIMEOUT_S = 5
# The longest one statement on the lock connection may take (``select 1``, a try-lock,
# an unlock); each answers at once from a live server.
LOCK_STATEMENT_TIMEOUT_S = 5.0
# How often a running job's lock connection is looked at, and how often it is also
# asked ``select 1`` (a half-open connection answers nothing).
WATCH_INTERVAL_S = 0.05
WATCH_PING_EVERY_S = 5.0

type TickOutcome = Literal["ran", "skipped", "failed", "timed_out", "lock_lost"]

# Whether this backend holds the session lock on the key (pg_locks splits the bigint
# into classid and objid).
_HOLDS_LOCK = """
select exists (
    select 1 from pg_locks
    where locktype = 'advisory' and granted and mode = 'ExclusiveLock'
      and pid = %s and objsubid = 1
      and database = (select oid from pg_database where datname = current_database())
      and ((classid::bigint << 32) | objid::bigint) = hashtextextended(%s, 0)
) as held
"""


class JobLockLostError(RuntimeError):
    """A job's transaction found that the scheduler no longer holds the job's lock."""


@dataclass(frozen=True, slots=True)
class Job:
    """A background job: a kebab-case ``name``, how often, the first wait, and
    how long one run may take (``time_limit``; its interval when left out)."""

    name: str
    every: timedelta
    first_after: timedelta
    run: Callable[[], Awaitable[Any]]
    time_limit: timedelta | None = None

    @property
    def limit(self) -> timedelta:
        return self.every if self.time_limit is None else self.time_limit


def job_lock_key(name: str) -> str:
    """The scheduling lock's key."""
    return f"job:{name}"


@dataclass(slots=True)
class _Fence:
    """One run's fence: the job and the lock connection's backend that must hold it."""

    name: str
    pid: int
    lost: bool = False
    # Set when the run's tick returns: a task the run left behind is refused even when
    # a later run of the job has retaken the lock on the same connection.
    ended: bool = False

    async def check(self, tx: Tx) -> None:
        if self.ended:
            raise JobLockLostError(
                f"{self.name}: the run that started this task has ended, so the "
                "transaction was refused and wrote nothing"
            )
        held = await tx.fetch(_HOLDS_LOCK, (self.pid, job_lock_key(self.name)))
        if not held or held[0]["held"] is not True:
            self.lost = True
            raise JobLockLostError(
                f"{self.name}: this replica no longer holds the job's lock, so the "
                "transaction was refused and wrote nothing"
            )


async def _purge_agent_snapshots() -> None:
    await purge_expired_snapshots()


async def _sweep_login_sessions() -> None:
    await sweep_login_sessions()


async def _sweep_site_sessions() -> None:
    await sweep_sessions()


async def _sweep_rate_limits() -> None:
    await sweep_stale()


async def _sweep_oauth_clients() -> None:
    await sweep_unused_clients()


# The api's own jobs, at today's intervals: the agent-action purge runs a minute after
# boot and every 15 minutes (``startAgentActionPurge``); the login-session and
# rate-limit sweeps every 10 minutes, first after 10 (``setInterval`` with no first
# run). The site-session sweep is new with the api's sessions; the OAuth client
# sweep, hourly, drops unused dynamic registrations. The domains add
# theirs through ``Domain.jobs`` (registry.py).
CORE_JOBS: tuple[Job, ...] = (
    Job(
        "agent-action-purge",
        every=timedelta(minutes=15),
        first_after=timedelta(minutes=1),
        run=_purge_agent_snapshots,
    ),
    Job(
        "login-session-sweep",
        every=timedelta(minutes=10),
        first_after=timedelta(minutes=10),
        run=_sweep_login_sessions,
    ),
    Job(
        "site-session-sweep",
        every=timedelta(minutes=10),
        first_after=timedelta(minutes=10),
        run=_sweep_site_sessions,
    ),
    Job(
        "rate-limit-sweep",
        every=timedelta(minutes=10),
        first_after=timedelta(minutes=10),
        run=_sweep_rate_limits,
    ),
    Job(
        "oauth-client-sweep",
        every=timedelta(hours=1),
        first_after=timedelta(minutes=10),
        run=_sweep_oauth_clients,
    ),
)


class Scheduler:
    """Runs ``jobs`` in the background, each only while this replica holds its lock."""

    def __init__(self, jobs: Sequence[Job], owner_url: str) -> None:
        names = [job.name for job in jobs]
        if len(names) != len(set(names)):
            raise ValueError(f"two jobs share a name: {names}")
        self._jobs = {job.name: job for job in jobs}
        self._owner_url = owner_url
        self._connection: psycopg.AsyncConnection[Any] | None = None
        # The jobs whose lock this scheduler's connection holds.
        self._held: set[str] = set()
        # One statement at a time on the lock connection.
        self._mutex = asyncio.Lock()
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        """One task per job. Nothing connects until a job is due."""
        if self._tasks:
            return
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._loop(job), name=f"job:{job.name}")
            for job in self._jobs.values()
        ]

    async def stop(self) -> None:
        """Cancels the jobs and closes the lock connection, which frees its locks."""
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with self._mutex:
            await self._drop_connection()

    async def _loop(self, job: Job) -> None:
        await asyncio.sleep(job.first_after.total_seconds())
        while True:
            try:
                await self.tick(job.name)
            except Exception as err:
                logger.error(
                    "[jobs] %s: unexpected error: %s", job.name, err, exc_info=True
                )
            await asyncio.sleep(job.every.total_seconds())

    async def tick(self, name: str) -> TickOutcome:
        """One wake-up of one job: run it when this replica holds its lock."""
        job = self._jobs[name]
        pid = await self._hold(name)
        if pid is None:
            return "skipped"
        fence = _Fence(name, pid)
        try:
            return await self._tick_fenced(job, fence)
        finally:
            fence.ended = True

    async def _tick_fenced(self, job: Job, fence: _Fence) -> TickOutcome:
        limit = job.limit.total_seconds()
        window = asyncio.timeout(limit)
        try:
            async with window:
                await self._run_fenced(job, fence)
        except TimeoutError as err:
            if not window.expired():
                # The job's own TimeoutError (an upstream call, an inner wait_for).
                return await self._failed(fence, err)
            logger.error("[jobs] %s ran past its %ss limit; stopped", job.name, limit)
            await self._release(job.name)
            return "timed_out"
        except Exception as err:
            return await self._failed(fence, err)
        if fence.lost:
            return await self._failed(fence, None)
        return "ran"

    async def _run_fenced(self, job: Job, fence: _Fence) -> None:
        """Runs the body in its own task, every transaction it opens fenced, while a
        watcher cancels it when the lock connection dies."""

        async def body() -> None:
            await job.run()

        with fenced(fence.check):
            running = asyncio.create_task(body(), name=f"job-body:{job.name}")
        watcher = asyncio.create_task(self._watch(fence, running))
        try:
            await running
        except asyncio.CancelledError:
            this = asyncio.current_task()
            if fence.lost and this is not None and this.cancelling() == 0:
                return  # the watcher stopped it, not a cancel of the tick
            raise
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    async def _failed(self, fence: _Fence, err: BaseException | None) -> TickOutcome:
        if not fence.lost:
            logger.error("[jobs] %s failed: %s", fence.name, err)
            return "failed"
        logger.error("[jobs] %s lost its lock mid-run; stopped", fence.name)
        async with self._mutex:
            connection = self._connection
            if connection is not None and connection.info.backend_pid == fence.pid:
                self._held.discard(fence.name)
        return "lock_lost"

    async def _watch(self, fence: _Fence, running: asyncio.Task[None]) -> None:
        loop = asyncio.get_running_loop()
        next_ping = loop.time() + WATCH_PING_EVERY_S
        while not running.done():
            await asyncio.sleep(WATCH_INTERVAL_S)
            ping = loop.time() >= next_ping
            if ping:
                next_ping = loop.time() + WATCH_PING_EVERY_S
            if not await self._still_holds(fence, ping=ping):
                fence.lost = True
                running.cancel()
                return

    async def _still_holds(self, fence: _Fence, *, ping: bool) -> bool:
        """Whether the lock connection that took the fence's lock is still alive."""
        async with self._mutex:
            connection = self._connection
            if (
                connection is None
                or connection.closed
                or connection.info.backend_pid != fence.pid
                or fence.name not in self._held
            ):
                return False
            # Nothing is in flight on it (the mutex): input now is the server ending
            # the session, or a socket error.
            if not ping and not _has_input(connection.fileno()):
                return True
            try:
                async with asyncio.timeout(LOCK_STATEMENT_TIMEOUT_S):
                    await connection.execute("select 1")
            except (psycopg.Error, OSError, TimeoutError) as err:
                logger.warning("[jobs] the lock connection died: %s", err)
                await self._drop_connection()
                return False
            return True

    async def _release(self, name: str) -> None:
        """Lets go of a job's lock, so any replica may take it at its next wake-up."""
        async with self._mutex:
            if name not in self._held or self._connection is None:
                return
            self._held.discard(name)
            try:
                async with asyncio.timeout(LOCK_STATEMENT_TIMEOUT_S):
                    await self._connection.execute(
                        "select pg_advisory_unlock(hashtextextended(%s, 0))",
                        (job_lock_key(name),),
                    )
            except (psycopg.Error, OSError, TimeoutError) as err:
                # Closing the connection frees every lock it held.
                logger.warning("[jobs] %s: could not free the lock: %s", name, err)
                await self._drop_connection()

    async def _hold(self, name: str) -> int | None:
        """The lock connection's backend pid once it holds the job's lock, else None."""
        async with self._mutex:
            try:
                connection = await self._live_connection()
                pid = connection.info.backend_pid
                if name in self._held:
                    return pid
                async with asyncio.timeout(LOCK_STATEMENT_TIMEOUT_S):
                    cursor = await connection.execute(
                        "select pg_try_advisory_lock(hashtextextended(%s, 0))",
                        (job_lock_key(name),),
                    )
                    row = await cursor.fetchone()
            except (psycopg.Error, OSError, TimeoutError) as err:
                logger.warning("[jobs] %s: could not take the lock: %s", name, err)
                await self._drop_connection()
                return None
            if not row or row[0] is not True:
                return None
            self._held.add(name)
            logger.info("[jobs] %s runs on this replica", name)
            return pid

    async def _live_connection(self) -> psycopg.AsyncConnection[Any]:
        """The lock connection, checked: a dead one has lost every lock it held."""
        if self._connection is not None and not self._connection.closed:
            try:
                async with asyncio.timeout(LOCK_STATEMENT_TIMEOUT_S):
                    await self._connection.execute("select 1")
                return self._connection
            except psycopg.Error, OSError, TimeoutError:
                await self._drop_connection()
        self._held.clear()
        connection = await psycopg.AsyncConnection.connect(
            with_client_keepalives(self._owner_url),
            autocommit=True,
            connect_timeout=CONNECT_TIMEOUT_S,
        )
        try:
            async with asyncio.timeout(LOCK_STATEMENT_TIMEOUT_S):
                await _keep_alive(connection)
        except BaseException:
            await connection.close()
            raise
        self._connection = connection
        return connection

    async def _drop_connection(self) -> None:
        connection, self._connection = self._connection, None
        self._held.clear()
        if connection is not None:
            try:
                await connection.close()
            except psycopg.Error:
                logger.warning(
                    "[jobs] closing the lock connection failed", exc_info=True
                )


async def _keep_alive(connection: psycopg.AsyncConnection[Any]) -> None:
    """Has the server probe this session's client, so a vanished replica's session
    ends, and its scheduling locks with it, within about a minute instead of hours.

    A setting the server refuses (a platform or version without it) is logged and the
    rest still apply.
    """
    for setting, value in SERVER_KEEPALIVES:
        try:
            await connection.execute(
                "select set_config(%s, %s, false)", (setting, value)
            )
        except psycopg.Error as err:
            logger.warning("[jobs] could not set the server's %s: %s", setting, err)


def _has_input(fd: int) -> bool:
    """Whether the socket has something to read (or an error) right now."""
    poller = select.poll()
    poller.register(fd, select.POLLIN | select.POLLERR | select.POLLHUP)
    return bool(poller.poll(0))
