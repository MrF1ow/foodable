"""core/auth/discovery.py: ``discovery.test.ts`` ported (bug #51).

The byte-for-byte comparison with the TS server's recording is in ``test_routes.py``.
"""

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from foodable_api.core.auth.discovery import MCP_PATH, resource_metadata_url
from foodable_api.main import create_app
from tests.support.app import make_settings, serving
from tests.support.sample_tools import SAMPLE_DOMAIN

HOST = "foodable.test"
ORIGIN = f"https://{HOST}"
PROTECTED_RESOURCE_PATHS = (
    "/.well-known/oauth-protected-resource/mcp",
    "/mcp/.well-known/oauth-protected-resource",
)
AUTHORIZATION_SERVER_PATHS = (
    "/.well-known/oauth-authorization-server/mcp",
    "/mcp/.well-known/oauth-authorization-server",
)
FORWARDED = {"x-forwarded-proto": "https", "x-forwarded-host": HOST}


@pytest.fixture
def app() -> FastAPI:
    # The app as main builds it, with a tool domain so /mcp itself is a route too.
    return create_app(make_settings(), domains=[SAMPLE_DOMAIN])


async def fetch(client: httpx.AsyncClient, path: str) -> dict[str, Any]:
    res = await client.get(path, headers=FORWARDED)
    assert res.status_code == 200, f"{path} should be served"
    return res.json()


async def test_every_discovery_url_a_client_may_derive_from_mcp_is_served(
    app: FastAPI,
) -> None:
    async with serving(app) as client:
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-authorization-server",
            *PROTECTED_RESOURCE_PATHS,
            *AUTHORIZATION_SERVER_PATHS,
        ):
            assert (await client.get(path, headers=FORWARDED)).status_code == 200, path


async def test_protected_resource_metadata_echoes_the_identifier_its_url_came_from(
    app: FastAPI,
) -> None:
    async with serving(app) as client:
        root = await fetch(client, "/.well-known/oauth-protected-resource")
        assert root["resource"] == ORIGIN
        for path in PROTECTED_RESOURCE_PATHS:
            assert (await fetch(client, path))["resource"] == f"{ORIGIN}{MCP_PATH}"


async def test_protected_resource_metadata_names_this_origin_as_the_auth_server(
    app: FastAPI,
) -> None:
    async with serving(app) as client:
        for path in (
            "/.well-known/oauth-protected-resource",
            *PROTECTED_RESOURCE_PATHS,
        ):
            assert (await fetch(client, path))["authorization_servers"] == [ORIGIN]


async def test_authorization_server_metadata_is_identical_on_every_route(
    app: FastAPI,
) -> None:
    async with serving(app) as client:
        canonical = await fetch(client, "/.well-known/oauth-authorization-server")
        assert canonical["issuer"] == ORIGIN
        assert canonical["token_endpoint"] == f"{ORIGIN}/token"
        for path in AUTHORIZATION_SERVER_PATHS:
            assert await fetch(client, path) == canonical


async def test_the_advertised_resource_metadata_url_serves_a_document_naming_mcp(
    app: FastAPI,
) -> None:
    advertised = resource_metadata_url(ORIGIN)
    assert advertised.startswith(ORIGIN)
    async with serving(app) as client:
        body = await fetch(client, advertised.removeprefix(ORIGIN))
    assert body["resource"] == f"{ORIGIN}{MCP_PATH}"


async def test_the_mcp_route_does_not_swallow_its_well_known_aliases(
    app: FastAPI,
) -> None:
    async with serving(app) as client:
        for path in (
            f"{MCP_PATH}/.well-known/oauth-protected-resource",
            f"{MCP_PATH}/.well-known/oauth-authorization-server",
        ):
            res = await client.get(path, headers=FORWARDED)
            assert res.status_code == 200, path
            assert res.headers["content-type"] == "application/json"


async def test_discovery_documents_are_built_from_the_requesting_host(
    app: FastAPI,
) -> None:
    async with serving(app) as client:
        res = await client.get(
            "/.well-known/oauth-protected-resource/mcp",
            headers={"host": "localhost:8080"},
        )
    body = res.json()
    assert body["resource"] == "http://localhost:8080/mcp"
    assert body["authorization_servers"] == ["http://localhost:8080"]
