"""Fixtures for the migration runner tests: empty and fully migrated databases.

Each test gets a database of its own on the session's throwaway cluster, so a failed
or half-applied run never touches another test's tables. The fully migrated ones are
copies of one template, built once by the runner itself.
"""

import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, LiteralString, cast

import psycopg
import pytest
from psycopg import sql

from foodable_api.core.db import Pool, Pools
from foodable_api.migrate.runner import migrate
from tests.support.pg import TempPostgres


def create_database(pg: TempPostgres, template: str | None = None) -> str:
    name = f"mig_{uuid.uuid4().hex[:10]}"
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


def rows(url: str, query: str) -> list[tuple[Any, ...]]:
    """Every row of a query, read on a connection of its own."""
    with psycopg.connect(url, autocommit=True) as conn:
        return conn.execute(cast("LiteralString", query)).fetchall()


def scalar(url: str, query: str) -> Any:
    """The first column of the first row, or None."""
    found = rows(url, query)
    return found[0][0] if found else None


def execute(url: str, query: str) -> None:
    """Run SQL (several statements are fine) on a connection of its own."""
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(cast("LiteralString", query))


@pytest.fixture
def empty_url(pg: TempPostgres) -> Iterator[str]:
    """The owner URL of a brand new, empty database."""
    name = create_database(pg)
    try:
        yield pg.url_for("postgres", name)
    finally:
        drop_database(pg, name)


@pytest.fixture
async def pool(empty_url: str) -> AsyncIterator[Pool]:
    pools = await Pools.open(empty_url, None)
    try:
        yield pools.owner
    finally:
        await pools.close()


@pytest.fixture(scope="session")
async def migrated_template(pg: TempPostgres) -> AsyncIterator[str]:
    """A database with every migration applied, built by the runner (never connected to)."""
    name = create_database(pg)
    pools = await Pools.open(pg.url_for("postgres", name), None)
    try:
        await migrate(pools.owner)
    finally:
        await pools.close()
    try:
        yield name
    finally:
        drop_database(pg, name)


@pytest.fixture
def migrated_url(pg: TempPostgres, migrated_template: str) -> Iterator[str]:
    name = create_database(pg, template=migrated_template)
    try:
        yield pg.url_for("postgres", name)
    finally:
        drop_database(pg, name)


@pytest.fixture
def migrations(tmp_path: Path) -> Path:
    """An empty folder for a test's own migration files."""
    folder = tmp_path / "migrations"
    folder.mkdir()
    return folder
