"""Build the app and talk to it in-process, running its lifespan."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI

from foodable_api.core.config import Settings

SECRET = "t" * 32
DEAD_DATABASE = "postgresql://postgres@127.0.0.1:1/foodable"


def make_settings(**env: str) -> Settings:
    """Settings for a test: a database nobody listens on unless the test names one."""
    base = {"DATABASE_URL": DEAD_DATABASE, "SESSION_SECRET": SECRET, "APP_ENV": "test"}
    merged = {**base, **env}
    # Production refuses to boot without an explicit source or an app URL; a test
    # that is about something else gets the socket, the default everywhere else,
    # and the same dead database as the app role.
    if merged["APP_ENV"] == "production":
        merged.setdefault("CLIENT_IP_SOURCE", "socket")
        merged.setdefault("DATABASE_APP_URL", DEAD_DATABASE)
    return Settings.from_env(merged)


@asynccontextmanager
async def serving(
    app: FastAPI, **client_args: Any
) -> AsyncGenerator[httpx.AsyncClient]:
    """The app's lifespan running, and a client that calls it without a socket."""
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://api.test", **client_args
        ) as client:
            yield client
