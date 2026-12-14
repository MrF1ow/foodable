"""Fixtures for core tests that need the real schema.

``real_db`` is a database of its own with every migration applied (by the Python
runner), copied from one template built per session, with the api's pools
installed on it: the owner pool as the superuser, the app pool as ``foodable_app``,
which row level security binds, as in production.
"""

import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, LiteralString, cast

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from psycopg import sql

from foodable_api.core import db
from foodable_api.core.config import Settings
from foodable_api.core.db import Pools
from foodable_api.main import create_app
from foodable_api.migrate.runner import migrate
from foodable_api.registry import DOMAINS, Domain
from tests.support.pg import (
    APP_ROLE,
    FOLLOW_TEST_CLOCK,
    TempPostgres,
    follow_test_clock,
)

OWNER_ID = "00000000-0000-4000-8000-010000000001"
ADMIN_ID = "00000000-0000-4000-8000-010000000002"
MEMBER_ID = "00000000-0000-4000-8000-010000000003"
LONER_ID = "00000000-0000-4000-8000-010000000009"
HOUSEHOLD_ID = "00000000-0000-4000-8000-020000000001"
OTHER_HOUSEHOLD_ID = "00000000-0000-4000-8000-020000000002"
OTHER_OWNER_ID = "00000000-0000-4000-8000-010000000004"


def _create_database(pg: TempPostgres, template: str | None = None) -> str:
    name = f"core_{uuid.uuid4().hex[:10]}"
    query = sql.SQL("create database {}").format(sql.Identifier(name))
    if template is not None:
        query = sql.SQL("{} template {}").format(query, sql.Identifier(template))
    with pg.admin() as conn:
        conn.execute(query)
    if template is not None:
        follow_test_clock(pg, name)
    return name


def _drop_database(pg: TempPostgres, name: str) -> None:
    with pg.admin() as conn:
        conn.execute(
            sql.SQL("drop database if exists {} with (force)").format(
                sql.Identifier(name)
            )
        )


@dataclass(frozen=True, slots=True)
class RealDb:
    owner_url: str
    app_url: str
    pools: Pools

    def execute(self, query: str, params: Any = None) -> None:
        with psycopg.connect(self.owner_url, autocommit=True) as conn:
            conn.execute(cast("LiteralString", query), params)

    def rows(self, query: str, params: Any = None) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.owner_url, autocommit=True) as conn:
            return conn.execute(cast("LiteralString", query), params).fetchall()

    def scalar(self, query: str, params: Any = None) -> Any:
        found = self.rows(query, params)
        return found[0][0] if found else None


@pytest.fixture(scope="session")
async def migrated_core_template(pg: TempPostgres) -> AsyncIterator[str]:
    name = _create_database(pg)
    pools = await Pools.open(pg.url_for("postgres", name), None)
    try:
        await migrate(pools.owner)
    finally:
        await pools.close()
    from tests.support.off_fixtures import canned_products, seed_off_products

    with psycopg.connect(pg.url_for("postgres", name), autocommit=True) as conn:

        class _Seed:
            def execute(self, query: str, params: Any = None) -> None:
                conn.execute(cast("LiteralString", query), params)

            def scalar(self, query: str, params: Any = None) -> Any:
                row = conn.execute(cast("LiteralString", query), params).fetchone()
                return None if row is None else row[0]

        seed_off_products(_Seed(), canned_products())
    with psycopg.connect(pg.url_for("postgres", name), autocommit=True) as conn:
        conn.execute(cast("LiteralString", FOLLOW_TEST_CLOCK))
    try:
        yield name
    finally:
        _drop_database(pg, name)


@pytest.fixture
def real_db_name(pg: TempPostgres, migrated_core_template: str) -> Iterator[str]:
    name = _create_database(pg, template=migrated_core_template)
    try:
        yield name
    finally:
        _drop_database(pg, name)


@pytest.fixture
async def real_db(pg: TempPostgres, real_db_name: str) -> AsyncIterator[RealDb]:
    owner_url = pg.url_for("postgres", real_db_name)
    app_url = pg.url_for(APP_ROLE, real_db_name)
    pools = await Pools.open(owner_url, app_url)
    db.install(pools)
    try:
        yield RealDb(owner_url=owner_url, app_url=app_url, pools=pools)
    finally:
        db.uninstall()
        await pools.close()


def seed_household(real: RealDb) -> None:
    """One household (owner, admin, member), a person with no household, and a second
    household with its own owner, so a test can check nothing crosses over."""
    ids = {
        "owner": OWNER_ID,
        "admin": ADMIN_ID,
        "member": MEMBER_ID,
        "loner": LONER_ID,
        "other_owner": OTHER_OWNER_ID,
        "household": HOUSEHOLD_ID,
        "other_household": OTHER_HOUSEHOLD_ID,
    }
    # A deploy holds one household; the throwaway database lifts the index for two.
    real.execute("drop index if exists public.households_singleton")
    real.execute(
        "insert into public.users (id, email) values "
        "(%(owner)s, 'owner@example.invalid'), (%(admin)s, 'admin@example.invalid'), "
        "(%(member)s, 'member@example.invalid'), (%(loner)s, 'loner@example.invalid'), "
        "(%(other_owner)s, 'other@example.invalid')",
        ids,
    )
    real.execute(
        "insert into public.households (id, name) values "
        "(%(household)s, 'Home'), (%(other_household)s, 'Elsewhere')",
        ids,
    )
    real.execute(
        "insert into public.household_members "
        "(household_id, user_id, role, display_name) values "
        "(%(household)s, %(owner)s, 'owner', 'Olive'), "
        "(%(household)s, %(admin)s, 'admin', 'Ada'), "
        "(%(household)s, %(member)s, 'member', 'Max'), "
        "(%(other_household)s, %(other_owner)s, 'owner', 'Otto')",
        ids,
    )


SECRET = "s" * 32
CLIENT_ID = "deploy-client"
CLIENT_SECRET = "deploy-client-secret-0123456789abcdef"


# The app ``auth_app`` built last, by what it was built from. A route test asks for
# the app once per request; FastAPI resolves an app's routes and their models on its
# first request (about 0.2 s), so building a new one each time made that most of a
# route test's run. Only the same build twice in a row is reused, so ``create_app``'s
# process-wide setup (the flag overlay, the person-removal hooks) is always the one
# the returned app made; each test starts with none (``tests/conftest.py``).
_LAST_APP: dict[str, tuple[Any, FastAPI]] = {}


def forget_built_app() -> None:
    _LAST_APP.clear()


def auth_app(real: RealDb, *extra_domains: Domain, **env: str) -> FastAPI:
    """The api as ``main.create_app`` builds it (the registry's domains, the sign-in,
    OAuth and discovery routes, the bearer viewer for ``/mcp``), on ``real``, plus any
    sample domains a test adds. Each ``served`` still runs its own lifespan (pools,
    jobs); the same build asked for twice in a row is the same app."""
    key = (
        real.owner_url,
        real.app_url,
        tuple(id(d) for d in extra_domains),
        tuple(sorted(env.items())),
    )
    last = _LAST_APP.get("app")
    if last is not None and last[0] == key:
        return last[1]
    app = _build_auth_app(real, *extra_domains, **env)
    _LAST_APP["app"] = (key, app)
    return app


def _build_auth_app(real: RealDb, *extra_domains: Domain, **env: str) -> FastAPI:
    settings = Settings.from_env(
        {
            "DATABASE_URL": real.owner_url,
            "DATABASE_APP_URL": real.app_url,
            "SESSION_SECRET": SECRET,
            "OAUTH_CLIENT_ID": CLIENT_ID,
            "OAUTH_CLIENT_SECRET": CLIENT_SECRET,
            "APP_ENV": "test",
            **env,
        }
    )
    return create_app(settings, domains=[*DOMAINS, *extra_domains])


@asynccontextmanager
async def served(
    app: FastAPI, real: RealDb, base_url: str = "http://api.test"
) -> AsyncGenerator[httpx.AsyncClient]:
    """The app's lifespan running and an in-process client; afterwards the test's own
    pools are installed again, so the test can keep reading through ``run``."""
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(
                transport=transport, base_url=base_url
            ) as client:
                yield client
    finally:
        db.install(real.pools)


@pytest.fixture(autouse=True)
def fresh_flag_cache() -> Iterator[None]:
    """Each test reads flag values from its own database, never a cached one."""
    from foodable_api.core.flags import CACHE

    CACHE.invalidate()
    yield
    CACHE.invalidate()
