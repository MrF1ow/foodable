"""When the throwaway Postgres cannot be started: a skip on a laptop, a failure in CI."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.pg import running_in_ci, skip_or_fail_without_postgres

REASON = "initdb not found: set PG_BIN to a Postgres bin folder"


def test_ci_is_whatever_the_ci_variable_says() -> None:
    assert running_in_ci({"CI": "true"})
    assert running_in_ci({"CI": "1"})
    for off in ({}, {"CI": ""}, {"CI": "0"}, {"CI": "false"}, {"CI": "FALSE"}):
        assert not running_in_ci(off), off


def test_without_a_postgres_the_database_tests_fail_in_ci() -> None:
    # A green api:test that quietly skipped the RLS, readiness and nesting tests would
    # hide a broken Postgres install step.
    with pytest.raises(pytest.fail.Exception, match="initdb not found"):
        skip_or_fail_without_postgres(REASON, {"CI": "true"})


def test_without_a_postgres_the_database_tests_skip_outside_ci() -> None:
    with pytest.raises(pytest.skip.Exception, match="initdb not found"):
        skip_or_fail_without_postgres(REASON, {})
    with pytest.raises(pytest.skip.Exception):
        skip_or_fail_without_postgres(REASON, {"CI": "false"})


# ---- the conftest's ``pg`` fixture, end to end ----

API = Path(__file__).parent.parent.parent


def run_a_database_test_without_postgres(
    tmp_path: Path, ci: str | None
) -> subprocess.CompletedProcess[str]:
    """One real database test in a fresh pytest, on a machine pretended to have no initdb."""
    (tmp_path / "no_postgres.py").write_text(
        "import tests.support.pg as pg\npg.find_pg_bin = lambda: None\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != "CI"}
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(API)])
    if ci is not None:
        env["CI"] = ci
    return subprocess.run(
        [
            sys.executable,
            *("-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no_postgres"),
            "tests/core/test_db.py::test_ping_reaches_both_pools",
        ],
        cwd=API,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_the_conftest_fails_a_database_test_in_ci_when_there_is_no_initdb(
    tmp_path: Path,
) -> None:
    done = run_a_database_test_without_postgres(tmp_path, ci="true")
    assert done.returncode != 0, done.stdout
    assert "initdb not found" in done.stdout
    assert "skipped" not in done.stdout


def test_the_conftest_skips_a_database_test_outside_ci_when_there_is_no_initdb(
    tmp_path: Path,
) -> None:
    done = run_a_database_test_without_postgres(tmp_path, ci=None)
    assert done.returncode == 0, done.stdout
    assert "1 skipped" in done.stdout
