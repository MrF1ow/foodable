"""POST /mcp over HTTP: both protocol eras answer, with no redirect (Q7, Q37)."""

from collections.abc import AsyncGenerator

from foodable_api.core.http import BODY_LIMIT_BYTES
from foodable_api.main import create_app
from foodable_api.version import version
from tests.support.app import make_settings, serving
from tests.support.mcp import (
    ERA_2025,
    ERA_2026,
    ERAS,
    initialize_params,
    parse_body,
    result,
    rpc,
)


async def test_post_mcp_answers_200_with_no_redirect() -> None:
    async with serving(create_app(make_settings())) as client:
        res = await rpc(client, "initialize", initialize_params(), era=ERA_2025)
    assert res.status_code == 200
    assert "location" not in res.headers
    assert not res.is_redirect


async def test_a_2025_11_25_client_can_initialize() -> None:
    async with serving(create_app(make_settings())) as client:
        init = await result(client, "initialize", initialize_params(), era=ERA_2025)
    assert init["protocolVersion"] == ERA_2025
    assert init["serverInfo"]["name"] == "Foodable"
    assert init["serverInfo"]["version"] == version()
    assert "tools" in init["capabilities"]


async def test_a_2026_07_28_client_can_discover_the_server() -> None:
    async with serving(create_app(make_settings())) as client:
        found = await result(client, "server/discover", era=ERA_2026)
    assert ERA_2026 in found["supportedVersions"]
    assert found["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "Foodable"
    assert "tools" in found["capabilities"]


async def test_both_eras_list_zero_tools_until_a_domain_registers_some() -> None:
    async with serving(create_app(make_settings())) as client:
        for era in ERAS:
            listed = await result(client, "tools/list", era=era)
            assert listed["tools"] == [], era


async def test_the_server_is_stateless_so_no_session_id_is_issued() -> None:
    async with serving(create_app(make_settings())) as client:
        res = await rpc(client, "initialize", initialize_params(), era=ERA_2025)
    assert "mcp-session-id" not in res.headers


async def test_get_mcp_is_not_allowed_in_stateless_mode() -> None:
    async with serving(create_app(make_settings())) as client:
        res = await client.get("/mcp", headers={"accept": "text/event-stream"})
    assert res.status_code == 405
    assert res.json()["code"] == "method_not_allowed"


async def test_a_trailing_slash_is_not_a_second_endpoint_and_never_a_redirect() -> None:
    # Behind a TLS proxy a slash redirect would name http:// (the api sees plain HTTP
    # from Caddy), and a platform edge that upgrades it turns the POST into a GET. The
    # TypeScript app does not match /mcp/ either (Hono's strict routing).
    async with serving(create_app(make_settings())) as client:
        res = await client.post(
            "/mcp/",
            json={},
            headers={"host": "food.example", "x-forwarded-proto": "https"},
        )
    assert res.status_code == 404
    assert "location" not in res.headers
    assert res.headers["content-type"].startswith("application/problem+json")
    assert res.json()["code"] == "not_found"


async def test_a_malformed_body_is_a_json_rpc_error_not_a_crash() -> None:
    async with serving(create_app(make_settings())) as client:
        res = await client.post(
            "/mcp",
            content=b"{not json",
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
            },
        )
    assert res.status_code == 400
    assert parse_body(res)["error"]["code"] == -32700


async def test_a_streamed_body_over_one_megabyte_is_413_on_mcp_too() -> None:
    async def chunks() -> AsyncGenerator[bytes]:
        for _ in range(BODY_LIMIT_BYTES // 1000 + 2):
            yield b" " * 1000

    async with serving(create_app(make_settings())) as client:
        res = await client.post(
            "/mcp",
            content=chunks(),
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
            },
        )
    assert res.status_code == 413
    assert res.json()["code"] == "payload_too_large"
