"""``/healthz`` and ``/readyz`` (I17, Q35).

``/healthz`` says the process serves. ``/readyz`` says it can do its job: both pools
answer ``select 1`` and the migration ledger's newest version is the newest file in
``db/migrations``. The platform health-checks each service directly; no health path is
routed through Caddy. Neither depends on background jobs.
"""

import logging
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from psycopg import errors as pg_errors
from pydantic import BaseModel

from foodable_api.core.actor import SystemActor
from foodable_api.core.db import Pools, run
from foodable_api.core.errors import ApiError, Code, problem_responses

logger = logging.getLogger("foodable.health")

READINESS_TIMEOUT_MS = 5_000

router = APIRouter(tags=["health"])


class Ready(BaseModel):
    status: str
    migration: str


def newest_migration_file(migrations_dir: Path) -> str | None:
    """The version (first 14 characters) of the newest ``*.sql`` file, if any."""
    versions = [path.name[:14] for path in migrations_dir.glob("*.sql")]
    return max(versions) if versions else None


@router.get(
    "/healthz",
    operation_id="health_get_liveness",
    response_class=PlainTextResponse,
    summary="The process is serving",
)
async def healthz() -> PlainTextResponse:
    return PlainTextResponse("ok")


@router.get(
    "/readyz",
    operation_id="health_get_readiness",
    summary="The database answers and its migrations are current",
    responses=problem_responses(Code.not_ready),
)
async def readyz(request: Request) -> Ready:
    pools: Pools = request.app.state.pools
    migrations_dir: Path = request.app.state.migrations_dir
    try:
        await pools.ping()
        async with run(SystemActor(), timeout_ms=READINESS_TIMEOUT_MS) as tx:
            rows = await tx.fetch(
                "select max(version) as version from foodable_migrations.schema_migrations"
            )
    except pg_errors.UndefinedTable as error:
        logger.warning("[readyz] the migration ledger is missing: %s", error)
        raise ApiError(Code.not_ready, "the migration ledger is missing") from error
    except Exception as error:
        logger.warning("[readyz] the database is not ready: %s", error)
        raise ApiError(Code.not_ready, "the database is not reachable") from error

    applied: str | None = rows[0]["version"] if rows else None
    newest = newest_migration_file(migrations_dir)
    if newest is None:
        raise ApiError(Code.not_ready, "no migration files were found")
    if applied != newest:
        raise ApiError(
            Code.not_ready,
            f"the migrations are not current: applied {applied}, newest file {newest}",
        )
    return Ready(status="ok", migration=newest)
