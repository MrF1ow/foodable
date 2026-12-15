"""``create_app``: the api's one entry point.

The FastAPI app owns ``/api/v1`` (the registry's domain routers), the health routes,
the errors, and at the root the sign-in, OAuth and discovery routes and ``/api/v1/me``
(``core/auth/routes.py``). Its lifespan opens the pools and starts the
background jobs: the core ones and every domain's (``core/jobs.py``). FastMCP's routes are added to the same root
app, not mounted, so ``POST /mcp`` answers 200 without a redirect; its
``tools/list`` is decided per bearer token (``core/auth/bearer.py``).
"""

import logging
import os
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastmcp.server.http import RequestContextMiddleware
from fastmcp.utilities.lifespan import combine_lifespans
from starlette.middleware import Middleware

from foodable_api.core import db, flags, food_source, off_sync, person_removal
from foodable_api.core.auth.bearer import McpAuthGate, bearer_viewer
from foodable_api.core.auth.routes import FORM_BODY_MODELS
from foodable_api.core.auth.routes import router as auth_router
from foodable_api.core.auth.viewer import SessionCookieMiddleware
from foodable_api.core.clock import assert_parity_seams_allowed, parity_run
from foodable_api.core.config import Settings
from foodable_api.core.errors import install_error_handlers, install_problem_schema
from foodable_api.core.health import router as health_router
from foodable_api.core.http import (
    McpBodyTextMiddleware,
    ShutdownGate,
    middleware_stack,
)
from foodable_api.core.jobs import CORE_JOBS, Scheduler
from foodable_api.core.mcp import ViewerResolver, build_mcp
from foodable_api.core.off_sync import OFF_SYNC_JOB
from foodable_api.domains.views.routes import router as views_router
from foodable_api.registry import DOMAINS, Domain
from foodable_api.version import repo_root

logger = logging.getLogger("foodable.app")

# The version of the contract (the paths under /api/v1), not of the release: a release
# bump must not make ``contract:gen`` produce a diff.
API_VERSION = "1"


def create_app(
    settings: Settings | None = None,
    *,
    domains: Sequence[Domain] | None = None,
    migrations_dir: Path | None = None,
    viewer_resolver: ViewerResolver | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    # A frozen clock or repeatable ids in the running service is refused, not ignored.
    assert_parity_seams_allowed({**os.environ, "APP_ENV": settings.app_env})
    domains = DOMAINS if domains is None else domains
    off_sync.configure(settings.off_region, settings.off_user_agent)
    folder = os.environ.get(food_source.PARITY_OFF_DIR_ENV)
    if folder and not parity_run():
        food_source.log.warning(
            "FOODABLE_PARITY_OFF_DIR is ignored outside a parity run"
        )
    if settings.app_env == "production" and not settings.jobs_enabled:
        off_sync.log.warning(
            "off-sync: jobs are off, so the Open Food Facts copy will not fill"
        )
    # FOODABLE_FLAGS overlays flag values on a local stack, as on the Bun app.
    flags.configure_overlay(flags.env_overlay(settings.foodable_flags))
    # A person leaves through every domain the app was built with, in their order.
    person_removal.install(
        [
            person_removal.NamedRemoval(d.name, d.person_removal)
            for d in domains
            if d.person_removal is not None
        ]
    )
    gate = ShutdownGate()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        pools = await db.Pools.open(settings.database_url, settings.database_app_url)
        db.install(pools)
        app.state.pools = pools
        jobs = (
            []
            if parity_run() or not settings.jobs_enabled
            else [
                *CORE_JOBS,
                *(job for domain in domains for job in domain.jobs),
                *([OFF_SYNC_JOB] if settings.app_env == "production" else []),
            ]
        )
        if parity_run():
            canned = os.environ.get(food_source.PARITY_OFF_DIR_ENV)
            if canned:
                await food_source.load_canned_off(Path(canned))
        scheduler = Scheduler(jobs, settings.database_url)
        app.state.scheduler = scheduler
        scheduler.start()
        try:
            yield
        finally:
            # The jobs stop before the pools close: a job runs on them.
            await scheduler.stop()
            db.uninstall()
            await pools.close()

    # FastMCP's routes go on the root app (not a Mount, which would answer POST /mcp
    # with a redirect). Its lifespan starts the session manager; its request-context
    # middleware makes the request visible to the per-viewer tool middleware.
    mcp_app = build_mcp(domains, viewer_resolver or bearer_viewer, settings).http_app(
        path="/mcp", stateless_http=True, host_origin_protection=False
    )
    app = FastAPI(
        title="Foodable api",
        version=API_VERSION,
        lifespan=combine_lifespans(lifespan, mcp_app.lifespan),
        middleware=[
            *middleware_stack(settings, gate),
            # TS's order: the auth gate answers before the body is read. A test's own
            # resolver stands in for the bearer, so it has no gate.
            *(
                [Middleware(McpAuthGate, settings=settings)]
                if viewer_resolver is None
                else []
            ),
            Middleware(SessionCookieMiddleware, settings=settings),
            Middleware(McpBodyTextMiddleware),
            Middleware(RequestContextMiddleware),
        ],
        # The OpenAPI document is for a developer's machine, not the deploy. There is
        # no docs page: it loads scripts the content security policy forbids.
        docs_url=None,
        redoc_url=None,
        # No slash redirects: they name http:// behind a TLS proxy (the api sees plain
        # HTTP from Caddy) and turn a POST into a GET on an edge that upgrades them.
        # The TypeScript app does not match /mcp/ either, so it is a 404 here too.
        redirect_slashes=False,
        openapi_url=None
        if settings.app_env == "production"
        else "/api/v1/openapi.json",
    )
    app.state.settings = settings
    app.state.transport_type = mcp_app.state.transport_type
    app.state.shutdown = gate
    app.state.migrations_dir = migrations_dir or repo_root() / "db" / "migrations"
    install_error_handlers(app)
    install_problem_schema(app, FORM_BODY_MODELS)
    app.include_router(health_router)
    app.include_router(auth_router)
    for domain in domains:
        if domain.router is not None:
            app.include_router(domain.router)
    # The composite page reads answer from the domains' routes; they are
    # included here, beside the domains, until the registry lists them.
    app.include_router(views_router)
    app.router.routes.extend(mcp_app.routes)
    return app
