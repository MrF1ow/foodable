"""Shared fixtures: a throwaway Postgres for the tests that need a real database, and
the pinned clock of the tests that compare with TypeScript's recorded answers."""

import ast
from collections.abc import Generator
from functools import cache
from pathlib import Path

import pytest

from foodable_api.core import food_source
from tests.core.conftest import forget_built_app
from tests.support import ts_recorded
from tests.support.off_fixtures import fixture_source
from tests.support.pg import (
    TempPostgres,
    find_pg_bin,
    skip_or_fail_without_postgres,
    temp_postgres,
)


@pytest.fixture(scope="session")
def pg() -> Generator[TempPostgres]:
    pg_bin = find_pg_bin()
    if pg_bin is None:
        skip_or_fail_without_postgres(
            "initdb not found: set PG_BIN to a Postgres bin folder"
        )
    with temp_postgres(pg_bin) as cluster:
        yield cluster


def _sendable(text: str) -> str:
    """``text`` with any lone surrogate written as its ``\\udxxx`` escape."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """A report whose captured output or failure holds a lone surrogate (the api logs
    such text as it came, ``tests/core/test_logs.py``) has it escaped: pytest-xdist
    sends each report to the controller as UTF-8, and one it cannot encode takes its
    worker down."""
    report = yield
    report.sections = [
        (title, content if _encodable(content) else _sendable(content))
        for title, content in report.sections
    ]
    if report.longrepr is not None and not _encodable(str(report.longrepr)):
        report.longrepr = _sendable(str(report.longrepr))
    return report


@pytest.fixture(autouse=True)
def fresh_built_app() -> Generator[None]:
    """No test reuses an app another test built (``tests/core/conftest.py``)."""
    forget_built_app()
    try:
        yield
    finally:
        forget_built_app()


@pytest.fixture(autouse=True)
def off_fixtures() -> Generator[None]:
    """Every test reads Open Food Facts from ``tests/fixtures/off``: none calls it."""
    food_source.install(fixture_source())
    try:
        yield
    finally:
        food_source.install(None)


# What reaches TypeScript's recorded answers (``tests/support/ts_recorded.py``).
_HARNESS = frozenset(
    {"answered", "run_ts", "bun_eval", "ts_answers", "ts_gate_answers",
     "ts_gate_access_lines"}
)  # fmt: skip
_TESTS = Path(__file__).resolve().parent


def _calls(path: Path) -> dict[str, set[str]]:
    """Each function in ``path`` and the names it refers to."""
    out: dict[str, set[str]] = {}
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            names = out.setdefault(node.name, set())
            for inner in ast.walk(node):
                if isinstance(inner, ast.Name):
                    names.add(inner.id)
                elif isinstance(inner, ast.Attribute):
                    names.add(inner.attr)
    return out


def _imported(path: Path) -> list[Path]:
    """The test modules ``path`` imports from (``from tests.x import y``)."""
    if not path.is_file():
        return []
    out: list[Path] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        name = node.module if isinstance(node, ast.ImportFrom) else None
        if name and name.startswith("tests."):
            found = _TESTS.parent.joinpath(*name.split(".")).with_suffix(".py")
            if found.is_file():
                out.append(found)
    return out


@cache
def _replaying(module: Path) -> frozenset[str]:
    """The functions of a test module, its conftests and the support modules that
    reach the recorded answers, directly or through one another."""
    files = [module, *sorted((_TESTS / "support").glob("*.py"))]
    folder = module.parent
    while folder.is_relative_to(_TESTS):
        files.append(folder / "conftest.py")
        folder = folder.parent
    # and the test modules they import from (``from tests.domains.kitchen.conftest
    # import ts``), however far
    for path in files:
        files += [f for f in _imported(path) if f not in files]
    calls: dict[str, set[str]] = {}
    for path in files:
        if path.is_file() and path.name != "ts_recorded.py":
            for name, refs in _calls(path).items():
                calls.setdefault(name, set()).update(refs)
    found = set(_HARNESS)
    while True:
        more = {name for name, refs in calls.items() if refs & found} - found
        if not more:
            return frozenset(found)
        found |= more


def _wide_fixtures(module: Path) -> frozenset[str]:
    """The module- (or wider-) scoped fixtures of a test module and its conftests."""
    files = [module]
    folder = module.parent
    while folder.is_relative_to(_TESTS):
        files.append(folder / "conftest.py")
        folder = folder.parent
    out: set[str] = set()
    for path in files:
        if not path.is_file():
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for deco in node.decorator_list:
                if isinstance(deco, ast.Call) and any(
                    k.arg == "scope"
                    and isinstance(k.value, ast.Constant)
                    and k.value.value != "function"
                    for k in deco.keywords
                ):
                    out.add(node.name)
    return frozenset(out)


@pytest.fixture(scope="module", autouse=True)
def recorded_module(request: pytest.FixtureRequest) -> Generator[None]:
    """A module whose module-wide fixture asks TypeScript (``ts_answers`` for
    every case at once) is pinned for the whole module, from before that fixture
    runs."""
    path = Path(str(request.path))
    if not _wide_fixtures(path) & _replaying(path):
        yield
        return
    ts_recorded.begin()
    try:
        yield
    finally:
        ts_recorded.end()


@pytest.fixture(autouse=True)
def recorded_today(request: pytest.FixtureRequest) -> Generator[None]:
    """A test that compares with TypeScript's recorded answers runs on the day they
    were recorded (``ts_recorded.RECORDED_TODAY``), whatever day it is: the clock is
    pinned there and ticks on, so its dates, keys and answers never age. Only those
    tests: the rest keep the real clock their database's ``now()`` also reads."""
    node = request.node
    replaying = _replaying(Path(str(node.path)))
    name = getattr(node, "originalname", node.name)
    if name not in replaying and not set(request.fixturenames) & replaying:
        yield
        return
    ts_recorded.begin()
    try:
        yield
    finally:
        ts_recorded.end()
