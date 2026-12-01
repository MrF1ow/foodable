"""A throwaway Postgres cluster for the tests: its own folder, port and sockets.

Never the user's dev database and never production: ``initdb`` makes a new cluster
under a temporary folder, ``pg_ctl`` starts it on a free local port, and it is
stopped and deleted at the end of the session. Needs ``initdb`` (``PG_BIN`` or on
``PATH``), as the TypeScript database tests do.
"""

import glob
import os
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Generator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

import psycopg
import pytest
from psycopg import sql

APP_ROLE = "foodable_app"
DATABASE = "foodable"


def find_pg_bin() -> Path | None:
    """The folder holding initdb: ``PG_BIN``, ``PATH``, then the usual install paths."""
    candidates: list[Path] = []
    if os.environ.get("PG_BIN"):
        candidates.append(Path(os.environ["PG_BIN"]))
    on_path = shutil.which("initdb")
    if on_path:
        candidates.append(Path(on_path).resolve().parent)
    candidates += [
        Path(p).parent for p in sorted(glob.glob("/usr/lib/postgresql/*/bin/initdb"))
    ]
    for folder in candidates:
        if (folder / "initdb").is_file() and (folder / "pg_ctl").is_file():
            return folder
    return None


def running_in_ci(environ: Mapping[str, str] | None = None) -> bool:
    """``CI`` is set (GitHub Actions sets it to ``true``); ``0`` and ``false`` mean not."""
    value = (os.environ if environ is None else environ).get("CI", "")
    return value.lower() not in ("", "0", "false")


def skip_or_fail_without_postgres(
    reason: str, environ: Mapping[str, str] | None = None
) -> NoReturn:
    """Skip the database tests on a machine without Postgres; fail them in CI.

    CI installs Postgres itself, so a missing ``initdb`` there is a broken step: skipping
    would leave ``api:test`` green without running the RLS, readiness and nesting tests.
    """
    if running_in_ci(environ):
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


def free_port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass(frozen=True, slots=True)
class TempPostgres:
    bin: Path
    data: Path
    port: int
    owner_url: str
    app_url: str

    def url_for(self, role: str, database: str = DATABASE) -> str:
        return f"postgresql://{role}@127.0.0.1:{self.port}/{database}"

    @contextmanager
    def admin(self) -> Generator[psycopg.Connection]:
        with psycopg.connect(self.owner_url, autocommit=True) as conn:
            yield conn


@contextmanager
def temp_postgres(pg_bin: Path) -> Generator[TempPostgres]:
    root = Path(tempfile.mkdtemp(prefix="foodable-api-pg-"))
    data = root / "data"
    port = free_port()
    started = False
    try:
        subprocess.run(
            [
                str(pg_bin / "initdb"),
                *("-D", str(data), "-U", "postgres", "-A", "trust"),
                *("--no-sync", "-E", "UTF8", "--no-locale"),
            ],
            check=True,
            capture_output=True,
        )
        options = " ".join(
            [
                f"-p {port}",
                "-c listen_addresses=127.0.0.1",
                f"-c unix_socket_directories={root}",
                "-c fsync=off",
                "-c synchronous_commit=off",
                "-c full_page_writes=off",
                "-c shared_buffers=32MB",
            ]
        )
        subprocess.run(
            [
                str(pg_bin / "pg_ctl"),
                *("-D", str(data), "-o", options),
                *("-l", str(root / "postgres.log"), "-w", "start"),
            ],
            check=True,
            capture_output=True,
        )
        started = True
        admin_url = f"postgresql://postgres@127.0.0.1:{port}/postgres"
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(
                sql.SQL("create role {} login nobypassrls").format(
                    sql.Identifier(APP_ROLE)
                )
            )
            conn.execute(sql.SQL("create database {}").format(sql.Identifier(DATABASE)))
        yield TempPostgres(
            bin=pg_bin,
            data=data,
            port=port,
            owner_url=f"postgresql://postgres@127.0.0.1:{port}/{DATABASE}",
            app_url=f"postgresql://{APP_ROLE}@127.0.0.1:{port}/{DATABASE}",
        )
    finally:
        if started:
            subprocess.run(
                [str(pg_bin / "pg_ctl"), "-D", str(data), "-m", "immediate", "stop"],
                check=False,
                capture_output=True,
            )
        shutil.rmtree(root, ignore_errors=True)
