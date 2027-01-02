"""core/jobs.py: background jobs, one replica at a time.

Two schedulers on one database stand in for two api replicas. A job's lock is a
session advisory lock on ``hashtextextended('job:' || name, 0)``, taken on each
scheduler's own owner connection and kept while that scheduler lives, so one scheduler
runs a job and the other skips it, every interval, until the first one goes. A job's
body opens its own runs, each its own transaction and commit, as in TypeScript; every
transaction a run opens first checks that the scheduler's lock connection still holds
the job's lock, and the scheduler stops a run whose lock connection died.
"""

import asyncio
import contextlib
import logging
import sys
from datetime import timedelta

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from foodable_api.core import jobs
from foodable_api.core.actor import HouseholdActor, SystemActor
from foodable_api.core.db import ABORTED_TRANSACTION_MESSAGE, run
from foodable_api.core.jobs import (
    CORE_JOBS,
    Job,
    Scheduler,
    TickOutcome,
    job_lock_key,
)
from tests.core.conftest import HOUSEHOLD_ID, RealDb, seed_household


def counting_job(name: str = "test-job") -> tuple[Job, list[str]]:
    runs: list[str] = []

    async def body() -> None:
        runs.append("ran")

    return Job(
        name, every=timedelta(minutes=10), first_after=timedelta(0), run=body
    ), runs


def lock_holders(real: RealDb, name: str) -> int:
    return int(
        real.scalar(
            "select count(*) from pg_locks where locktype = 'advisory' and granted "
            "and ((classid::bigint << 32) | objid::bigint) = "
            "hashtextextended(%s, 0)",
            (job_lock_key(name),),
        )
    )


async def until_lock_is_free(real: RealDb, name: str) -> None:
    """Waits until no backend holds the job's lock: a terminated backend frees it only
    once it has exited, which takes longer on a busy machine than any fixed sleep."""
    async with asyncio.timeout(10):
        while lock_holders(real, name):  # noqa: ASYNC110 - Postgres's state, no Event
            await asyncio.sleep(0.01)


async def test_two_schedulers_on_one_database_run_each_job_once_per_interval(
    real_db: RealDb,
) -> None:
    job, runs = counting_job()
    first = Scheduler([job], real_db.owner_url)
    second = Scheduler([job], real_db.owner_url)
    try:
        # Each interval, both replicas wake up; only one runs the job.
        outcomes: list[str] = []
        for _ in range(5):
            outcomes.append(await first.tick(job.name))
            outcomes.append(await second.tick(job.name))
        assert outcomes == ["ran", "skipped"] * 5
        assert runs == ["ran"] * 5
        assert lock_holders(real_db, job.name) == 1
    finally:
        await first.stop()
        await second.stop()


async def test_the_other_replica_takes_over_when_the_holder_stops(
    real_db: RealDb,
) -> None:
    job, runs = counting_job()
    first = Scheduler([job], real_db.owner_url)
    second = Scheduler([job], real_db.owner_url)
    try:
        assert await first.tick(job.name) == "ran"
        assert await second.tick(job.name) == "skipped"
        await first.stop()
        assert lock_holders(real_db, job.name) == 0
        assert await second.tick(job.name) == "ran"
        assert runs == ["ran", "ran"]
    finally:
        await second.stop()


async def test_a_lost_connection_lets_the_other_replica_take_over(
    real_db: RealDb,
) -> None:
    job, runs = counting_job()
    first = Scheduler([job], real_db.owner_url)
    second = Scheduler([job], real_db.owner_url)
    try:
        assert await first.tick(job.name) == "ran"
        # The holder's connection dies (a restart, a network cut): Postgres frees its
        # locks with it.
        real_db.execute(
            "select pg_terminate_backend(pid) from pg_locks where locktype = 'advisory' "
            "and granted and ((classid::bigint << 32) | objid::bigint) = "
            "hashtextextended(%s, 0)",
            (job_lock_key(job.name),),
        )
        await until_lock_is_free(real_db, job.name)
        assert await second.tick(job.name) == "ran"
        # The first one reconnects and finds the job taken.
        assert await first.tick(job.name) == "skipped"
        assert runs == ["ran", "ran"]
    finally:
        await first.stop()
        await second.stop()


async def test_jobs_lock_one_by_one_so_replicas_can_share_them(real_db: RealDb) -> None:
    a, runs_a = counting_job("job-a")
    b, runs_b = counting_job("job-b")
    first = Scheduler([a, b], real_db.owner_url)
    second = Scheduler([a, b], real_db.owner_url)
    try:
        assert await first.tick("job-a") == "ran"
        assert await second.tick("job-b") == "ran"
        assert await first.tick("job-b") == "skipped"
        assert await second.tick("job-a") == "skipped"
        assert (runs_a, runs_b) == (["ran"], ["ran"])
    finally:
        await first.stop()
        await second.stop()


async def test_a_failing_job_is_logged_and_runs_again_next_time(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[int] = []

    async def body() -> None:
        calls.append(1)
        raise RuntimeError("sweep broke")

    job = Job("flaky", every=timedelta(minutes=1), first_after=timedelta(0), run=body)
    scheduler = Scheduler([job], real_db.owner_url)
    try:
        with caplog.at_level(logging.ERROR, logger="foodable.jobs"):
            assert await scheduler.tick("flaky") == "failed"
        assert "[jobs] flaky failed: sweep broke" in caplog.text
        assert await scheduler.tick("flaky") == "failed"
        assert len(calls) == 2
    finally:
        await scheduler.stop()


async def test_a_database_that_cannot_be_reached_skips_the_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    job, runs = counting_job()
    scheduler = Scheduler([job], "postgresql://postgres@127.0.0.1:1/foodable")
    try:
        with caplog.at_level(logging.WARNING, logger="foodable.jobs"):
            assert await scheduler.tick(job.name) == "skipped"
        assert runs == []
        assert "could not take the lock" in caplog.text
    finally:
        await scheduler.stop()


async def test_the_loop_runs_a_job_after_first_after_then_every_interval(
    real_db: RealDb,
) -> None:
    runs: list[str] = []

    async def body() -> None:
        runs.append("ran")

    job = Job(
        "quick",
        every=timedelta(milliseconds=50),
        first_after=timedelta(milliseconds=20),
        run=body,
    )
    first = Scheduler([job], real_db.owner_url)
    second = Scheduler([job], real_db.owner_url)
    first.start()
    second.start()
    try:
        await asyncio.sleep(0.4)
    finally:
        await first.stop()
        await second.stop()
    # About eight intervals: never twice per interval, and never both replicas.
    assert 3 <= len(runs) <= 9
    assert lock_holders(real_db, "quick") == 0


async def test_an_unexpected_error_never_ends_a_job_s_loop(
    real_db: RealDb, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs: list[str] = []

    async def body() -> None:
        runs.append("ran")

    job = Job(
        "sturdy",
        every=timedelta(milliseconds=30),
        first_after=timedelta(0),
        run=body,
    )
    scheduler = Scheduler([job], real_db.owner_url)
    tick = scheduler.tick
    wakes: list[int] = []

    async def breaks_once(name: str) -> TickOutcome:
        wakes.append(1)
        if len(wakes) == 1:
            raise RuntimeError("something nobody expected")
        return await tick(name)

    monkeypatch.setattr(scheduler, "tick", breaks_once)
    with caplog.at_level(logging.ERROR, logger="foodable.jobs"):
        scheduler.start()
        try:
            await asyncio.sleep(0.3)
        finally:
            await scheduler.stop()
    assert "[jobs] sturdy: unexpected error: something nobody expected" in caplog.text
    # The loop kept its interval after the error.
    assert len(runs) >= 3


async def test_a_run_past_its_time_limit_is_stopped_and_frees_the_lock(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    runs: list[str] = []

    async def hangs_once() -> None:
        runs.append("started")
        if len(runs) == 1:
            await asyncio.sleep(30)

    job = Job(
        "hangs",
        every=timedelta(minutes=10),
        first_after=timedelta(0),
        run=hangs_once,
        time_limit=timedelta(milliseconds=200),
    )
    first = Scheduler([job], real_db.owner_url)
    second = Scheduler([job], real_db.owner_url)
    try:
        with caplog.at_level(logging.ERROR, logger="foodable.jobs"):
            outcome = await asyncio.wait_for(first.tick("hangs"), timeout=5)
        assert outcome == "timed_out"
        assert "[jobs] hangs ran past its 0.2s limit" in caplog.text
        # The hung run no longer keeps the job from every replica.
        assert lock_holders(real_db, "hangs") == 0
        assert await second.tick("hangs") == "ran"
        assert runs == ["started", "started"]
    finally:
        await first.stop()
        await second.stop()


def test_a_job_s_time_limit_defaults_to_its_interval() -> None:
    job, _ = counting_job()
    assert job.time_limit is None
    assert job.limit == job.every == timedelta(minutes=10)
    assert all(core.limit == core.every for core in CORE_JOBS)


async def test_stop_is_safe_before_start_and_twice(real_db: RealDb) -> None:
    job, _ = counting_job()
    scheduler = Scheduler([job], real_db.owner_url)
    await scheduler.stop()
    scheduler.start()
    await scheduler.stop()
    await scheduler.stop()


def test_job_names_are_kebab_case_and_unique() -> None:
    names = [job.name for job in CORE_JOBS]
    assert len(names) == len(set(names))
    for name in names:
        assert name == name.lower()
        assert "_" not in name
        assert " " not in name
    assert names == [
        "agent-action-purge",
        "login-session-sweep",
        "site-session-sweep",
        "rate-limit-sweep",
        "oauth-client-sweep",
    ]


def test_the_core_jobs_keep_today_s_intervals() -> None:
    by_name = {job.name: job for job in CORE_JOBS}
    assert by_name["agent-action-purge"].every == timedelta(minutes=15)
    assert by_name["agent-action-purge"].first_after == timedelta(minutes=1)
    assert by_name["login-session-sweep"].every == timedelta(minutes=10)
    assert by_name["login-session-sweep"].first_after == timedelta(minutes=10)
    assert by_name["rate-limit-sweep"].every == timedelta(minutes=10)
    assert by_name["rate-limit-sweep"].first_after == timedelta(minutes=10)
    assert by_name["site-session-sweep"].every == timedelta(minutes=10)
    assert by_name["oauth-client-sweep"].every == timedelta(hours=1)
    assert by_name["oauth-client-sweep"].first_after == timedelta(minutes=10)


def test_the_lock_key_is_the_job_name_under_job() -> None:
    assert job_lock_key("rate-limit-sweep") == "job:rate-limit-sweep"


async def test_the_lock_is_hashtextextended_of_the_key(real_db: RealDb) -> None:
    job, _ = counting_job("hash-check")
    scheduler = Scheduler([job], real_db.owner_url)
    try:
        await scheduler.tick("hash-check")
        with psycopg.connect(real_db.owner_url, autocommit=True) as conn:
            taken = conn.execute(
                "select pg_try_advisory_lock(hashtextextended('job:' || %s, 0))",
                ("hash-check",),
            ).fetchone()
        assert taken == (False,)
    finally:
        await scheduler.stop()


def kill_lock_connection(real: RealDb, name: str) -> int:
    """Ends the backend that holds the job's scheduling lock (a network cut, an idle
    timeout, a pooler restart), and waits until it has gone: without a timeout
    ``pg_terminate_backend`` only signals, and the lock can still read as held."""
    return len(
        real.rows(
            "select pg_terminate_backend(pid, 10000) from pg_locks "
            "where locktype = 'advisory' "
            "and granted and ((classid::bigint << 32) | objid::bigint) = "
            "hashtextextended(%s, 0)",
            (job_lock_key(name),),
        )
    )


async def test_a_lock_connection_lost_mid_run_stops_the_run_before_another_replica_starts(
    real_db: RealDb,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    active = 0
    overlap: list[int] = []

    async def body() -> None:
        nonlocal active
        active += 1
        overlap.append(active)
        started.set()
        try:
            async with run(SystemActor()) as tx:
                await tx.execute("select 1")
            await release.wait()
        finally:
            active -= 1

    job = Job("slow", every=timedelta(minutes=10), first_after=timedelta(0), run=body)
    first = Scheduler([job], real_db.owner_url)
    second = Scheduler([job], real_db.owner_url)
    try:
        running = asyncio.create_task(first.tick("slow"))
        await asyncio.wait_for(started.wait(), 5)
        assert kill_lock_connection(real_db, "slow") == 1
        # The first replica sees its lock connection die and stops its run (within
        # about WATCH_INTERVAL_S; awaited, not slept for, so a busy machine is only
        # slower), and the second takes the job over.
        assert await asyncio.wait_for(asyncio.shield(running), 5) == "lock_lost"
        await until_lock_is_free(real_db, "slow")
        taking_over = asyncio.create_task(second.tick("slow"))
        release.set()
        assert await asyncio.wait_for(taking_over, 5) == "ran"
        assert overlap == [1, 1]
    finally:
        release.set()
        await first.stop()
        await second.stop()


async def test_the_scheduler_cancels_a_run_whose_lock_connection_died(
    real_db: RealDb,
) -> None:
    between_writes = asyncio.Event()
    cancelled: list[str] = []

    async def body() -> None:
        async with run(SystemActor()) as tx:
            await tx.execute("select 1")
        between_writes.set()
        try:
            await asyncio.sleep(30)  # no transaction open: only the watcher sees it
        except asyncio.CancelledError:
            cancelled.append("cancelled")
            raise

    job = Job("idle", every=timedelta(minutes=10), first_after=timedelta(0), run=body)
    scheduler = Scheduler([job], real_db.owner_url)
    try:
        running = asyncio.create_task(scheduler.tick("idle"))
        await asyncio.wait_for(between_writes.wait(), 5)
        assert kill_lock_connection(real_db, "idle") == 1
        started = asyncio.get_running_loop().time()
        assert await asyncio.wait_for(running, 5) == "lock_lost"
        assert asyncio.get_running_loop().time() - started < 1
        assert cancelled == ["cancelled"]
        # The next wake-up takes the lock again on a new connection.
        assert lock_holders(real_db, "idle") == 0
    finally:
        await scheduler.stop()


def probe_table(real: RealDb, ids: tuple[int, ...] = (1, 2, 3)) -> None:
    real.execute("create table public.job_probe (id int primary key, v text)")
    real.execute("grant all on public.job_probe to public")
    for i in ids:
        real.execute("insert into public.job_probe values (%s, 'new')", (i,))


def probe_rows(real: RealDb) -> list[tuple[int, str]]:
    return [
        (r[0], r[1])
        for r in real.rows("select id, v from public.job_probe order by id")
    ]


async def test_a_run_opened_after_the_lock_is_lost_writes_nothing(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The scheduler has not noticed yet (it watches only every minute here): the
    # transaction itself refuses.
    monkeypatch.setattr(jobs, "WATCH_INTERVAL_S", 60.0)
    probe_table(real_db, ())
    wrote_one = asyncio.Event()
    go_on = asyncio.Event()
    errors: list[str] = []

    async def body() -> None:
        async with run(SystemActor()) as tx:
            await tx.execute("insert into public.job_probe values (1, 'before')")
        wrote_one.set()
        await go_on.wait()
        try:
            async with run(SystemActor()) as tx:
                await tx.execute("insert into public.job_probe values (2, 'after')")
        except Exception as err:
            # A sweep that logs a failed item and goes on, as TypeScript's do.
            errors.append(type(err).__name__)

    job = Job("fenced", every=timedelta(minutes=10), first_after=timedelta(0), run=body)
    scheduler = Scheduler([job], real_db.owner_url)
    try:
        running = asyncio.create_task(scheduler.tick("fenced"))
        await asyncio.wait_for(wrote_one.wait(), 5)
        assert kill_lock_connection(real_db, "fenced") == 1
        go_on.set()
        # Even though the body swallowed the refusal, the run is not reported as ran.
        assert await asyncio.wait_for(running, 5) == "lock_lost"
        assert errors == ["JobLockLostError"]
        assert probe_rows(real_db) == [(1, "before")]
    finally:
        go_on.set()
        await scheduler.stop()


async def test_a_task_a_timed_out_run_left_behind_cannot_write_in_the_next_run(
    real_db: RealDb,
) -> None:
    # The next run retakes the lock on the same connection, so the lock alone would let
    # the leftover task through: the fence belongs to the run, and ends with it.
    probe_table(real_db, ())
    gate = asyncio.Event()
    left_behind: list[asyncio.Task[None]] = []
    in_second_run = asyncio.Event()
    calls = {"n": 0}

    async def leftover() -> None:
        await gate.wait()
        async with run(SystemActor()) as tx:
            await tx.execute("insert into public.job_probe values (1, 'left behind')")

    async def body() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            left_behind.append(asyncio.create_task(leftover()))
            await asyncio.sleep(30)
        else:
            in_second_run.set()
            await asyncio.wait_for(
                asyncio.gather(*left_behind, return_exceptions=True), 5
            )

    job = Job(
        "leftover",
        every=timedelta(minutes=10),
        first_after=timedelta(0),
        run=body,
        time_limit=timedelta(seconds=1),
    )
    scheduler = Scheduler([job], real_db.owner_url)
    try:
        assert await scheduler.tick("leftover") == "timed_out"
        second = asyncio.create_task(scheduler.tick("leftover"))
        await asyncio.wait_for(in_second_run.wait(), 5)
        gate.set()
        assert await asyncio.wait_for(second, 5) == "ran"
        assert isinstance(left_behind[0].exception(), jobs.JobLockLostError)
        assert probe_rows(real_db) == []
    finally:
        gate.set()
        await scheduler.stop()


async def test_each_item_of_a_sweep_commits_on_its_own(real_db: RealDb) -> None:
    probe_table(real_db)
    errors: list[str] = []

    async def sweep() -> None:
        # TypeScript's draft sweep: one delete per item, a failing item is logged and
        # the others still go.
        for i in (1, 2, 3):
            try:
                async with run(SystemActor()) as tx:
                    if i == 1:
                        await tx.execute("select 1/0")
                    await tx.execute("delete from public.job_probe where id = %s", (i,))
            except Exception as err:
                errors.append(type(err).__name__)

    job = Job(
        "draft-sweep", every=timedelta(minutes=10), first_after=timedelta(0), run=sweep
    )
    scheduler = Scheduler([job], real_db.owner_url)
    try:
        assert await scheduler.tick("draft-sweep") == "ran"
    finally:
        await scheduler.stop()
    assert errors == ["DivisionByZero"]
    assert probe_rows(real_db) == [(1, "new")]


async def test_a_job_runs_each_household_as_that_household(real_db: RealDb) -> None:
    seed_household(real_db)
    seen: list[tuple[str, str]] = []

    async def restock_like() -> None:
        # TypeScript's restock runner: withActor({kind: "household"}) per household.
        async with run(HouseholdActor(HOUSEHOLD_ID)) as tx:
            got = await tx.fetch(
                "select current_user as role, "
                "current_setting('app.household_id') as household"
            )
            seen.append((got[0]["role"], got[0]["household"]))

    job = Job(
        "restock",
        every=timedelta(minutes=10),
        first_after=timedelta(0),
        run=restock_like,
    )
    scheduler = Scheduler([job], real_db.owner_url)
    try:
        assert await scheduler.tick("restock") == "ran"
    finally:
        await scheduler.stop()
    assert seen == [("foodable_app", HOUSEHOLD_ID)]


async def test_a_sweep_holds_a_row_only_while_its_own_write_runs(
    real_db: RealDb,
) -> None:
    probe_table(real_db)
    swept = asyncio.Event()
    finish = asyncio.Event()

    async def slow_sweep() -> None:
        async with run(SystemActor()) as tx:
            await tx.execute("update public.job_probe set v = 'swept' where id = 1")
        swept.set()
        await finish.wait()  # the other households' work

    job = Job(
        "sweep", every=timedelta(minutes=10), first_after=timedelta(0), run=slow_sweep
    )
    scheduler = Scheduler([job], real_db.owner_url)
    try:
        running = asyncio.create_task(scheduler.tick("sweep"))
        await asyncio.wait_for(swept.wait(), 5)
        # A person's write to the swept row goes through while the sweep goes on.
        async with run(SystemActor(), timeout_ms=1500) as tx:
            await tx.execute("update public.job_probe set v = 'person' where id = 1")
        assert not running.done()
        finish.set()
        assert await asyncio.wait_for(running, 5) == "ran"
    finally:
        finish.set()
        await scheduler.stop()
    assert probe_rows(real_db)[0] == (1, "person")


async def test_a_run_a_caught_error_aborted_is_reported_failed_with_the_reason(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    probe_table(real_db, ())

    async def swallows() -> None:
        async with run(SystemActor()) as tx:
            await tx.execute("insert into public.job_probe values (10, 'lost')")
            with contextlib.suppress(psycopg.errors.DivisionByZero):
                await tx.execute("select 1/0")

    job = Job(
        "swallows", every=timedelta(minutes=10), first_after=timedelta(0), run=swallows
    )
    scheduler = Scheduler([job], real_db.owner_url)
    try:
        with caplog.at_level(logging.ERROR, logger="foodable.jobs"):
            assert await scheduler.tick("swallows") == "failed"
    finally:
        await scheduler.stop()
    assert f"[jobs] swallows failed: {ABORTED_TRANSACTION_MESSAGE}" in caplog.text
    assert probe_rows(real_db) == []


async def test_a_job_s_own_timeout_error_is_a_failure_and_keeps_the_lock(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[int] = []

    async def upstream_times_out() -> None:
        calls.append(1)
        raise TimeoutError("upstream api timed out")

    job = Job(
        "upstream",
        every=timedelta(seconds=30),
        first_after=timedelta(0),
        run=upstream_times_out,
    )
    first = Scheduler([job], real_db.owner_url)
    second = Scheduler([job], real_db.owner_url)
    try:
        with caplog.at_level(logging.ERROR, logger="foodable.jobs"):
            assert await first.tick("upstream") == "failed"
        assert "ran past" not in caplog.text
        assert "[jobs] upstream failed: upstream api timed out" in caplog.text
        assert await second.tick("upstream") == "skipped"
        assert calls == [1]
        assert lock_holders(real_db, "upstream") == 1
    finally:
        await first.stop()
        await second.stop()


# macOS has no TCP_USER_TIMEOUT, so Postgres reports ``tcp_user_timeout`` as 0 there
# whatever the client asks for; Linux holds the 60000 ms the client sets.
USER_TIMEOUT = "0" if sys.platform == "darwin" else "60000"


async def test_the_lock_connection_has_tcp_keepalives(real_db: RealDb) -> None:
    job, _ = counting_job("keepalive-check")
    scheduler = Scheduler([job], real_db.owner_url)
    try:
        await scheduler.tick("keepalive-check")
        connection = scheduler._connection  # pyright: ignore[reportPrivateUsage]
        assert connection is not None
        cursor = await connection.execute(
            "select current_setting('tcp_keepalives_idle'), "
            "current_setting('tcp_keepalives_interval'), "
            "current_setting('tcp_keepalives_count'), "
            "current_setting('tcp_user_timeout'), "
            "current_setting('client_connection_check_interval')"
        )
        assert await cursor.fetchone() == ("30", "10", "3", USER_TIMEOUT, "2s")
        info = connection.info.get_parameters()
        assert info["keepalives"] == "1"
        assert info["keepalives_idle"] == "30"
    finally:
        await scheduler.stop()


class FreezingProxy:
    """A TCP proxy to Postgres that can stop passing bytes while keeping its sockets
    open: what a half-open connection looks like from the client's side."""

    def __init__(self, target_host: str, target_port: int) -> None:
        self._target = (target_host, target_port)
        self._thawed = asyncio.Event()
        self._thawed.set()
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return int(self._server.sockets[0].getsockname()[1])

    async def _serve(
        self, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter
    ) -> None:
        if not self._thawed.is_set():
            client_w.close()
            return
        server_r, server_w = await asyncio.open_connection(*self._target)
        self._writers += [client_w, server_w]

        async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            while data := await r.read(65536):
                await self._thawed.wait()
                w.write(data)
                await w.drain()

        await asyncio.gather(
            pipe(client_r, server_w), pipe(server_r, client_w), return_exceptions=True
        )

    def freeze(self) -> None:
        self._thawed.clear()

    async def close(self) -> None:
        self._thawed.set()
        for writer in self._writers:
            writer.close()
        if self._server is not None:
            self._server.close()


async def test_a_half_open_lock_connection_holds_up_the_jobs_only_briefly(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = conninfo_to_dict(real_db.owner_url)
    proxy = FreezingProxy(str(info.get("host") or "127.0.0.1"), int(str(info["port"])))
    port = await proxy.start()
    monkeypatch.setattr(jobs, "LOCK_STATEMENT_TIMEOUT_S", 0.3)
    job, runs = counting_job("half-open")
    scheduler = Scheduler([job], make_conninfo(real_db.owner_url, port=port))
    try:
        assert await scheduler.tick("half-open") == "ran"
        proxy.freeze()
        # The server never answers: the check gives up instead of waiting forever,
        # and the next wake-up starts on a new connection.
        started = asyncio.get_running_loop().time()
        assert await asyncio.wait_for(scheduler.tick("half-open"), 20) == "skipped"
        assert asyncio.get_running_loop().time() - started < 12
        assert runs == ["ran"]
    finally:
        await scheduler.stop()
        await proxy.close()
