"""core/health.py: /healthz says the process serves, /readyz that it can work (I17)."""

from collections.abc import Generator
from pathlib import Path

import pytest

from foodable_api.core.health import newest_migration_file
from foodable_api.main import create_app
from tests.support.app import make_settings, serving
from tests.support.pg import TempPostgres


@pytest.fixture
def migrations(tmp_path: Path) -> Path:
    folder = tmp_path / "migrations"
    folder.mkdir()
    for name in (
        "20261101000000_create_users.sql",
        "20261128120000_alter_households.sql",
        "20261124150000_add_recipes.sql",
    ):
        (folder / name).write_text("select 1;")
    (folder / "README.md").write_text("not a migration")
    return folder


@pytest.fixture
def ledger(pg: TempPostgres) -> Generator[None]:
    with pg.admin() as conn:
        conn.execute("create schema if not exists foodable_migrations")
        conn.execute(
            "create table if not exists foodable_migrations.schema_migrations ("
            "version text primary key, statements text[], name text)"
        )
        conn.execute("truncate foodable_migrations.schema_migrations")
    yield
    with pg.admin() as conn:
        conn.execute("truncate foodable_migrations.schema_migrations")


def record(pg: TempPostgres, *versions: str) -> None:
    with pg.admin() as conn:
        for version in versions:
            conn.execute(
                "insert into foodable_migrations.schema_migrations (version, name)"
                " values (%s, 'x')",
                (version,),
            )


def app_for(pg: TempPostgres, migrations: Path):
    settings = make_settings(DATABASE_URL=pg.owner_url, DATABASE_APP_URL=pg.app_url)
    return create_app(settings, migrations_dir=migrations)


def test_the_newest_file_is_the_largest_version_prefix(migrations: Path) -> None:
    assert newest_migration_file(migrations) == "20261128120000"


def test_no_files_means_no_newest(tmp_path: Path) -> None:
    assert newest_migration_file(tmp_path) is None
    assert newest_migration_file(tmp_path / "missing") is None


async def test_healthz_answers_ok_without_a_database() -> None:
    async with serving(create_app(make_settings())) as client:
        res = await client.get("/healthz")
    assert res.status_code == 200
    assert res.text == "ok"
    assert res.headers["content-type"].startswith("text/plain")


async def test_readyz_is_200_when_the_ledger_has_the_newest_file(
    pg: TempPostgres, migrations: Path, ledger: None
) -> None:
    record(pg, "20261101000000", "20261124150000", "20261128120000")
    async with serving(app_for(pg, migrations)) as client:
        res = await client.get("/readyz")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "migration": "20261128120000"}


async def test_readyz_is_503_while_a_migration_is_pending(
    pg: TempPostgres, migrations: Path, ledger: None
) -> None:
    record(pg, "20261101000000", "20261124150000")
    async with serving(app_for(pg, migrations)) as client:
        res = await client.get("/readyz")
    assert res.status_code == 503
    assert res.headers["content-type"] == "application/problem+json"
    body = res.json()
    assert body["code"] == "not_ready"
    assert "20261124150000" in body["detail"]
    assert "20261128120000" in body["detail"]


async def test_readyz_is_503_when_the_ledger_is_ahead_of_the_files(
    pg: TempPostgres, migrations: Path, ledger: None
) -> None:
    record(pg, "20261128120000", "20261201000000")
    async with serving(app_for(pg, migrations)) as client:
        res = await client.get("/readyz")
    assert res.status_code == 503
    assert res.json()["code"] == "not_ready"


async def test_readyz_is_503_when_the_ledger_is_empty(
    pg: TempPostgres, migrations: Path, ledger: None
) -> None:
    async with serving(app_for(pg, migrations)) as client:
        res = await client.get("/readyz")
    assert res.status_code == 503


async def test_readyz_is_503_when_there_is_no_ledger_at_all(
    pg: TempPostgres, migrations: Path
) -> None:
    with pg.admin() as conn:
        conn.execute("drop schema if exists foodable_migrations cascade")
    async with serving(app_for(pg, migrations)) as client:
        res = await client.get("/readyz")
    assert res.status_code == 503
    assert res.json()["detail"] == "the migration ledger is missing"


async def test_readyz_is_503_when_there_are_no_migration_files(
    pg: TempPostgres, tmp_path: Path, ledger: None
) -> None:
    record(pg, "20261128120000")
    async with serving(app_for(pg, tmp_path)) as client:
        res = await client.get("/readyz")
    assert res.status_code == 503
    assert res.json()["code"] == "not_ready"


async def test_readyz_is_503_when_the_database_is_down_and_leaks_no_url(
    migrations: Path,
) -> None:
    secret_url = "postgresql://owner:hunter2@127.0.0.1:1/foodable"
    app = create_app(make_settings(DATABASE_URL=secret_url), migrations_dir=migrations)
    async with serving(app) as client:
        res = await client.get("/readyz")
    assert res.status_code == 503
    assert res.json()["detail"] == "the database is not reachable"
    assert "hunter2" not in res.text
    assert "127.0.0.1" not in res.text
