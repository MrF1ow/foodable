"""The server's identity and capabilities, as TS's ``newMcpServer`` gives them.

The handshake of each era is held to ``protocol/handshake.json``: capabilities are
exactly ``tools`` and ``resources`` with ``listChanged: false``, the instructions are
TS's, and ``serverInfo`` carries a title and three icons under the request's origin.
"""

import json
from typing import Any

import pytest
from starlette.requests import Request

from foodable_api import version as package_version
from foodable_api.core import mcp as mcp_core
from foodable_api.core.actor import HouseholdActor
from foodable_api.core.mcp import McpViewer
from foodable_api.core.mcp_instructions import SERVER_INSTRUCTIONS
from foodable_api.main import create_app
from tests.mcp.conftest import NEEDS_MACROS_LINE, with_the_needs_macros_line
from tests.support.app import make_settings, serving
from tests.support.bun_eval import bun_eval
from tests.support.mcp import (
    ERA_2025,
    ERA_2026,
    ERAS,
    initialize_params,
    parse_body,
    rpc,
)
from tests.support.parity_replay import GOLDENS, handshake_as_running

_HANDSHAKE: dict[str, Any] = json.loads(
    (GOLDENS / "protocol" / "handshake.json").read_text("utf-8")
)
_SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"


async def _household(_: Request) -> McpViewer:
    return McpViewer(
        kind="household", widgets=True, goals=True, actor=HouseholdActor("h1")
    )


async def _handshake(era: str, headers: dict[str, str], **env: str) -> dict[str, Any]:
    app = create_app(make_settings(**env), viewer_resolver=_household)
    async with serving(app) as client:
        if era == ERA_2025:
            res = await rpc(
                client,
                "initialize",
                {**initialize_params(), "protocolVersion": ERA_2025},
                era=era,
                headers=headers,
            )
        else:
            res = await rpc(client, "server/discover", era=era, headers=headers)
    assert res.status_code == 200, res.text
    return parse_body(res)["result"]


def _server_info(era: str, result: dict[str, Any]) -> Any:
    if era == ERA_2025:
        return result["serverInfo"]
    return result["_meta"][_SERVER_INFO_KEY]


def _icons(origin: str) -> list[dict[str, Any]]:
    return [
        {"src": f"{origin}/favicon.ico", "mimeType": "image/x-icon"},
        {
            "src": f"{origin}/brand/icon-light.svg",
            "mimeType": "image/svg+xml",
            "sizes": ["any"],
            "theme": "light",
        },
        {
            "src": f"{origin}/brand/icon-dark.svg",
            "mimeType": "image/svg+xml",
            "sizes": ["any"],
            "theme": "dark",
        },
    ]


@pytest.mark.parametrize("era", ERAS)
async def test_the_handshake_is_the_recorded_one(era: str) -> None:
    got = await _handshake(era, {"host": "parity.local"})
    assert got == handshake_as_running(_HANDSHAKE[era]["result"])


@pytest.mark.parametrize("era", ERAS)
async def test_a_release_bump_keeps_the_handshake_the_recorded_one(
    era: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``bun run release`` bumps the root package.json, which both servers read: the
    handshake then carries the new version and every other field as recorded."""
    monkeypatch.setattr(package_version, "version", lambda: "0.2.1")
    monkeypatch.setattr(mcp_core, "version", lambda: "0.2.1")
    got = await _handshake(era, {"host": "parity.local"})
    assert _server_info(era, got)["version"] == "0.2.1"
    assert got == handshake_as_running(_HANDSHAKE[era]["result"])


@pytest.mark.parametrize("era", ERAS)
async def test_the_icons_follow_the_forwarding_headers(era: str) -> None:
    got = await _handshake(
        era,
        {
            "host": "internal:8000",
            "x-forwarded-proto": "https",
            "x-forwarded-host": "food.example",
        },
    )
    assert _server_info(era, got)["icons"] == _icons("https://food.example")


@pytest.mark.parametrize("era", ERAS)
async def test_a_public_origin_pins_the_icons(era: str) -> None:
    got = await _handshake(
        era,
        {"host": "parity.local", "x-forwarded-host": "evil.example"},
        PUBLIC_ORIGIN="https://kitchen.example/",
    )
    assert _server_info(era, got)["icons"] == _icons("https://kitchen.example")


async def test_every_modern_result_carries_the_request_s_identity() -> None:
    app = create_app(make_settings(), viewer_resolver=_household)
    async with serving(app) as client:
        res = await rpc(
            client,
            "resources/templates/list",
            era=ERA_2026,
            headers={"host": "food.example"},
        )
    stamp = parse_body(res)["result"]["_meta"][_SERVER_INFO_KEY]
    assert stamp["title"] == "Foodable"
    assert stamp["icons"] == _icons("http://food.example")


def test_the_instructions_are_typescript_s() -> None:
    """The recorded text, with the one line the api added for ``needs_macros`` at its
    end: the first 4096 characters, which some clients keep, are the recorded ones."""
    ts = bun_eval(
        'const m = await import(server + "/src/mcp/server.ts");'
        " return m.SERVER_INSTRUCTIONS;"
    )
    assert SERVER_INSTRUCTIONS.count(NEEDS_MACROS_LINE) == 1
    assert SERVER_INSTRUCTIONS[:4096] == ts[:4096]
    assert with_the_needs_macros_line(ts) == SERVER_INSTRUCTIONS
