"""migrate/cli.py: ``python -m foodable_api.migrate`` as the deploy runs it, in a process."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

from foodable_api.migrate.files import list_migration_files
from tests.migrate.conftest import scalar

API_DIR = Path(__file__).parents[2]
MODULE = [sys.executable, "-m", "foodable_api.migrate"]


def env_for(url: str | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    if url is not None:
        env["DATABASE_URL"] = url
    return env


def run_cli(url: str | None, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*MODULE, *args],
        cwd=API_DIR,
        env=env_for(url),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def write(folder: Path, name: str, text: str) -> None:
    (folder / f"{name}.sql").write_text(text, encoding="utf-8")


def test_it_needs_a_database_url() -> None:
    done = run_cli(None)
    assert done.returncode == 1
    assert "DATABASE_URL is not set" in done.stderr
    assert done.stdout == ""


def test_list_prints_pending_then_nothing_pending_once_applied(
    empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_first", "create table public.cli_a (id int);")
    write(migrations, "20260101130000_second", "create table public.cli_b (id int);")

    before = run_cli(empty_url, "--list", "--dir", str(migrations))
    assert before.returncode == 0
    assert before.stdout.splitlines() == [
        "pending  20260101120000_first",
        "pending  20260101130000_second",
    ]
    # Listing changed nothing.
    assert scalar(empty_url, "select to_regnamespace('foodable_migrations') is null")

    run = run_cli(empty_url, "--dir", str(migrations))
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == [
        "ok bootstrap",
        "ok 20260101120000_first",
        "ok 20260101130000_second",
    ]

    after = run_cli(empty_url, "--list", "--dir", str(migrations))
    assert after.stdout.splitlines() == [
        "applied  20260101120000_first",
        "applied  20260101130000_second",
    ]
    again = run_cli(empty_url, "--dir", str(migrations))
    assert again.returncode == 0
    assert again.stdout.splitlines() == ["nothing to apply"]


def test_list_on_a_fully_migrated_database_shows_nothing_pending(
    migrated_url: str,
) -> None:
    done = run_cli(migrated_url, "--list")
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines == [f"applied  {f.label}" for f in list_migration_files()]
    assert not any(line.startswith("pending") for line in lines)


def test_a_failing_file_exits_1_and_says_which(
    empty_url: str, migrations: Path
) -> None:
    write(migrations, "20260101120000_bad", "select * from table_does_not_exist;")
    done = run_cli(empty_url, "--dir", str(migrations))
    assert done.returncode == 1
    assert done.stderr.startswith("error: Migration 20260101120000_bad failed:")
    assert "table_does_not_exist" in done.stderr
    assert "Traceback" not in done.stderr


def test_a_diverged_history_exits_1(migrated_url: str, migrations: Path) -> None:
    write(migrations, "20260101120000_only", "select 1;")
    done = run_cli(migrated_url, "--dir", str(migrations))
    assert done.returncode == 1
    assert "Migration history diverged" in done.stderr
    listed = run_cli(migrated_url, "--list", "--dir", str(migrations))
    assert listed.returncode == 1
    assert "Migration history diverged" in listed.stderr


def test_a_missing_dir_prints_one_error_line_and_exits_1(
    empty_url: str, tmp_path: Path
) -> None:
    for args in (
        ("--dir", str(tmp_path / "nope")),
        ("--list", "--dir", str(tmp_path / "nope")),
    ):
        done = run_cli(empty_url, *args)
        assert done.returncode == 1
        assert done.stdout == ""
        assert done.stderr.startswith("error: ")
        assert "nope" in done.stderr
        assert len(done.stderr.splitlines()) == 1
        assert "Traceback" not in done.stderr


def test_a_dir_that_is_a_file_is_one_error_line_too(
    empty_url: str, tmp_path: Path
) -> None:
    not_a_dir = tmp_path / "file.sql"
    not_a_dir.write_text("select 1;")
    done = run_cli(empty_url, "--dir", str(not_a_dir))
    assert done.returncode == 1
    assert done.stderr.startswith("error: ")
    assert len(done.stderr.splitlines()) == 1
    assert "Traceback" not in done.stderr


def test_two_files_with_one_version_exit_1_naming_both(
    empty_url: str, migrations: Path
) -> None:
    write(
        migrations,
        "29990101000000_create_qa_one",
        "create table public.qa_one (id int);",
    )
    write(
        migrations,
        "29990101000000_create_qa_two",
        "create table public.qa_two (id int);",
    )
    done = run_cli(empty_url, "--dir", str(migrations))
    assert done.returncode == 1
    assert done.stdout == ""
    assert done.stderr.startswith("error: ")
    assert "29990101000000_create_qa_one.sql" in done.stderr
    assert "29990101000000_create_qa_two.sql" in done.stderr
    assert "Traceback" not in done.stderr
    # Refused before anything ran: not even the ledger exists.
    assert scalar(empty_url, "select to_regnamespace('foodable_migrations') is null")


async def test_two_processes_race_one_waits_and_one_applies(
    empty_url: str, migrations: Path
) -> None:
    write(
        migrations,
        "20260101120000_race",
        "create table public.cli_race (id int);\nselect pg_sleep(1.5);",
    )

    async def start() -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            *MODULE,
            "--dir",
            str(migrations),
            cwd=API_DIR,
            env=env_for(empty_url),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    async def until(query: str, want: object) -> None:
        for _ in range(300):
            if scalar(empty_url, query) == want:
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f"timed out waiting for {query}")

    first = await start()
    await until(
        "select count(*) from pg_locks where locktype = 'advisory' and granted", 1
    )
    second = await start()
    await until(
        "select count(*) from pg_locks where locktype = 'advisory' and not granted", 1
    )
    (out_a, err_a), (out_b, err_b) = await asyncio.gather(
        first.communicate(), second.communicate()
    )
    assert (first.returncode, second.returncode) == (0, 0), (err_a, err_b)
    assert b"ok 20260101120000_race" in out_a
    assert b"waiting for another migration run to finish" not in out_a
    assert b"waiting for another migration run to finish" in out_b
    assert b"nothing to apply" in out_b
    assert (
        scalar(empty_url, "select count(*) from foodable_migrations.schema_migrations")
        == 1
    )


async def test_a_runner_killed_mid_statement_frees_the_lock_within_seconds(
    empty_url: str, migrations: Path
) -> None:
    # A killed pre-deploy (OOM, SIGKILL) must not hold the lock for the rest of a long
    # statement: client_connection_check_interval ends the orphaned statement.
    write(
        migrations,
        "20260101120000_slow",
        "create table public.cli_slow (id int);\nselect pg_sleep(30);",
    )
    proc = await asyncio.create_subprocess_exec(
        *MODULE,
        "--dir",
        str(migrations),
        cwd=API_DIR,
        env=env_for(empty_url),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    held = "select count(*) from pg_locks where locktype = 'advisory' and granted"
    sleeping = "select count(*) from pg_stat_activity where query like '%pg_sleep(30)%' and state = 'active' and pid <> pg_backend_pid()"
    for _ in range(300):
        if scalar(empty_url, sleeping) == 1:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("the slow file never started")
    assert scalar(empty_url, held) == 1
    proc.kill()
    await proc.wait()
    loop = asyncio.get_running_loop()
    killed_at = loop.time()
    while scalar(empty_url, held) != 0:
        assert loop.time() - killed_at < 10, "the lock outlived its runner"
        await asyncio.sleep(0.1)
    # The file rolled back: no table, no ledger row.
    assert scalar(empty_url, "select to_regclass('public.cli_slow') is null")
    assert (
        scalar(empty_url, "select count(*) from foodable_migrations.schema_migrations")
        == 0
    )


def test_ctrl_c_prints_one_error_line_and_exits_130(
    empty_url: str, migrations: Path
) -> None:
    import signal
    import time

    write(migrations, "20260101120000_slow", "select pg_sleep(30);")
    proc = subprocess.Popen(
        [*MODULE, "--dir", str(migrations)],
        cwd=API_DIR,
        env=env_for(empty_url),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    sleeping = "select count(*) from pg_stat_activity where query like '%pg_sleep(30)%' and state = 'active' and pid <> pg_backend_pid()"
    deadline = time.monotonic() + 15
    while scalar(empty_url, sleeping) != 1:
        assert time.monotonic() < deadline, "the slow file never started"
        time.sleep(0.05)
    proc.send_signal(signal.SIGINT)
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 130
    assert err.strip().splitlines()[-1] == "error: interrupted"
    assert "Traceback" not in err
