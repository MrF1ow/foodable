"""Shared fixtures: a throwaway Postgres for the tests that need a real database."""

from collections.abc import Generator

import pytest

from foodable_api.core import food_source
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


@pytest.fixture(autouse=True)
def off_fixtures() -> Generator[None]:
    """Every test reads Open Food Facts from ``tests/fixtures/off``: none calls it."""
    food_source.install(fixture_source())
    try:
        yield
    finally:
        food_source.install(None)
