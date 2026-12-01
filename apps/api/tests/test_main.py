"""main.py: create_app wires the pieces and nothing else (I2)."""

import re
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fastapi import APIRouter
from fastmcp import FastMCP

from foodable_api.core import db
from foodable_api.main import create_app
from foodable_api.registry import DOMAINS, Domain
from tests.support.app import make_settings, serving

CADDYFILE = Path(__file__).parents[3] / "deploy" / "Caddyfile"
# The api's own namespaces: Caddy sends everything under them to the api, even a path
# with no route yet (it answers 404 there, which is the api's answer to give).
API_NAMESPACES = ("/api/v1/", "/mcp")


@dataclass
class CaddyNode:
    """One Caddyfile line: its words, and the lines inside its ``{ ... }`` block."""

    args: list[str]
    children: list[CaddyNode] = field(default_factory=lambda: [])


def parse_caddyfile(text: str) -> CaddyNode:
    """The Caddyfile as a tree. A word that is exactly ``{`` or ``}`` opens or closes
    a block; ``{$VAR:default}`` inside a word is a placeholder, not a block."""
    root = CaddyNode([])
    stack = [root]
    for raw in text.splitlines():
        words = re.sub(r"(^|\s)#.*$", "", raw).split()
        if not words:
            continue
        if words == ["}"]:
            assert len(stack) > 1, "deploy/Caddyfile closes a block it never opened"
            stack.pop()
            continue
        if words[-1] == "{":
            node = CaddyNode(words[:-1])
            stack[-1].children.append(node)
            stack.append(node)
        else:
            stack[-1].children.append(CaddyNode(words))
    assert len(stack) == 1, "deploy/Caddyfile leaves a block open"
    return root


def named_matchers(node: CaddyNode, found: dict[str, list[str]]) -> None:
    """Every ``@name`` matcher's paths, as one line (``@api path /a /b``) or a block
    (``@api { path /a }``), several lines adding up. A matcher with no ``path`` (a
    ``not path``, a header) can match any path, so it counts as ``*``."""
    for child in node.children:
        head = child.args[:1]
        if head and head[0].startswith("@"):
            paths = found.setdefault(head[0], [])
            lines = [child.args[1:]] if len(child.args) > 1 else []
            lines += [grand.args for grand in child.children]
            wanted = [line[1:] for line in lines if line[:1] == ["path"]]
            paths.extend(p for line in wanted for p in line)
            if not wanted:
                paths.append("*")
        else:
            named_matchers(child, found)


def is_matcher(word: str) -> bool:
    return word.startswith(("@", "/", "*"))


def reaches_api(node: CaddyNode) -> bool:
    """Whether a ``reverse_proxy`` line sends to the api upstream, on its own line or
    through a ``to`` line in its block."""
    words = node.args + [
        w for c in node.children if c.args[:1] == ["to"] for w in c.args
    ]
    return any("API_UPSTREAM" in word for word in words)


def collect_api_paths(
    node: CaddyNode,
    matchers: dict[str, list[str]],
    scope: list[str],
    found: list[str],
) -> None:
    for child in node.children:
        head, rest = child.args[:1], child.args[1:]
        own: list[str] = []
        if rest and is_matcher(rest[0]):
            if rest[0].startswith("@"):
                assert rest[0] in matchers, f"deploy/Caddyfile never defines {rest[0]}"
                own = matchers[rest[0]]
            else:
                own = [rest[0]]
        if head == ["reverse_proxy"]:
            if reaches_api(child):
                found.extend(p for p in own or scope or ["*"] if p not in found)
        elif head and head[0].startswith("@"):
            continue
        else:
            inner = own if head in (["handle"], ["handle_path"], ["route"]) else scope
            collect_api_paths(child, matchers, inner or scope, found)


def caddy_api_paths(text: str | None = None) -> list[str]:
    """Every path pattern the Caddyfile sends to the api upstream, wherever it routes
    it: ``handle @name``, ``handle /path``, ``route``, a ``reverse_proxy`` with its own
    matcher, or an unmatched one (``*``)."""
    source = text if text is not None else CADDYFILE.read_text(encoding="utf-8")
    tree = parse_caddyfile(source)
    matchers: dict[str, list[str]] = {}
    named_matchers(tree, matchers)
    found: list[str] = []
    collect_api_paths(tree, matchers, [], found)
    return found


def test_the_registry_is_empty_until_a_domain_lands() -> None:
    assert DOMAINS == []


async def test_the_lifespan_installs_the_pools_and_takes_them_away() -> None:
    app = create_app(make_settings())
    db.uninstall()
    async with serving(app):
        assert db.current_pools() is app.state.pools
    try:
        db.current_pools()
    except RuntimeError:
        pass
    else:
        raise AssertionError("the pools outlived the app")


async def test_a_domain_adds_its_router_and_its_tools() -> None:
    router = APIRouter(prefix="/api/v1/things", tags=["things"])
    registered: list[FastMCP] = []

    @router.get("", operation_id="things_list_things")
    async def list_things() -> list[str]:  # pyright: ignore[reportUnusedFunction]
        return ["a"]

    domain = Domain(
        name="things", router=router, register_tools=lambda mcp: registered.append(mcp)
    )
    app = create_app(make_settings(), domains=[domain])
    async with serving(app) as client:
        assert (await client.get("/api/v1/things")).json() == ["a"]
    assert len(registered) == 1


async def test_the_openapi_document_exists_off_production_and_not_in_it() -> None:
    local = create_app(make_settings(APP_ENV="local"))
    production = create_app(make_settings(APP_ENV="production"))
    async with serving(local) as client:
        assert (await client.get("/api/v1/openapi.json")).status_code == 200
        # no docs page: it loads scripts the content security policy forbids
        assert (await client.get("/api/v1/docs")).status_code == 404
    async with serving(production) as client:
        for path in ("/api/v1/openapi.json", "/api/v1/docs", "/docs", "/redoc"):
            res = await client.get(path)
            assert res.status_code == 404, path
            assert res.headers["content-type"] == "application/problem+json"


def test_no_api_route_exists_besides_the_health_routes_until_a_domain_lands() -> None:
    app = create_app(make_settings(APP_ENV="production"))
    assert sorted(app.openapi()["paths"]) == ["/healthz", "/readyz"]


def unserved_api_paths(patterns: list[str]) -> list[str]:
    """The patterns Caddy sends to the api that the api has no route for."""
    app = create_app(make_settings())
    served = [getattr(route, "path", "") for route in app.router.routes]
    unserved: list[str] = []
    for pattern in patterns:
        if any(
            pattern.startswith(ns) or pattern == ns.rstrip("/") for ns in API_NAMESPACES
        ):
            continue
        if pattern.endswith("/*"):
            prefix = pattern.removesuffix("*")
            if not any(path.startswith(prefix) for path in served):
                unserved.append(pattern)
        elif pattern not in served:
            unserved.append(pattern)
    return unserved


def test_caddy_sends_the_api_only_paths_it_serves_now() -> None:
    # The strangler order: a path moves to the api in the phase that ports it and
    # stays on the web until then. Sending /approve or /.well-known/* here before the
    # api serves them breaks sign-in on the reference stack.
    patterns = caddy_api_paths()
    assert patterns, "no path reaches the api upstream"
    unserved = unserved_api_paths(patterns)
    assert unserved == [], (
        f"Caddy sends {unserved} to the api, which has no route for them: "
        "leave them on the web until the phase that ports them"
    )


def test_the_caddy_guard_sees_the_paths_it_exists_for() -> None:
    patterns = caddy_api_paths()
    assert "/mcp" in patterns
    assert "/api/v1/*" in patterns


SITE = """
:{$PORT:8080} {
	@api path /mcp /mcp/* /api/v1/*
	%s
	handle @api {
		reverse_proxy {$API_UPSTREAM:api:8080} {
			flush_interval -1
		}
	}
	handle {
		reverse_proxy {$WEB_UPSTREAM:web:8080}
	}
}
"""


def test_the_caddy_guard_finds_a_path_routed_by_its_own_handle_block() -> None:
    text = SITE % "handle /approve {\n\t\treverse_proxy {$API_UPSTREAM:api:8080}\n\t}"
    assert caddy_api_paths(text) == ["/approve", "/mcp", "/mcp/*", "/api/v1/*"]
    assert unserved_api_paths(caddy_api_paths(text)) == ["/approve"]


def test_the_caddy_guard_adds_up_every_line_of_a_matcher_and_its_block_form() -> None:
    second_line = SITE % "@api path /approve"
    assert caddy_api_paths(second_line) == ["/mcp", "/mcp/*", "/api/v1/*", "/approve"]
    block_form = SITE % "@api {\n\t\tpath /token\n\t}"
    assert caddy_api_paths(block_form) == ["/mcp", "/mcp/*", "/api/v1/*", "/token"]


def test_the_caddy_guard_follows_a_route_and_a_second_site() -> None:
    routed = (
        SITE
        % "@auth path /auth/*\n\troute @auth {\n\t\treverse_proxy {$API_UPSTREAM}\n\t}"
    )
    assert sorted(caddy_api_paths(routed)) == sorted(
        ["/mcp", "/mcp/*", "/api/v1/*", "/auth/*"]
    )
    second_site = SITE % "" + ":9090 {\n\treverse_proxy /register {$API_UPSTREAM}\n}\n"
    assert sorted(caddy_api_paths(second_site)) == sorted(
        ["/mcp", "/mcp/*", "/api/v1/*", "/register"]
    )


def test_the_caddy_guard_refuses_a_matcher_nobody_defined() -> None:
    text = SITE % "handle @ghost {\n\t\treverse_proxy {$API_UPSTREAM}\n\t}"
    with pytest.raises(AssertionError, match="@ghost"):
        caddy_api_paths(text)


def test_the_caddy_guard_finds_a_reverse_proxy_with_its_own_matcher() -> None:
    text = SITE % "reverse_proxy /approve {$API_UPSTREAM:api:8080}"
    assert "/approve" in caddy_api_paths(text)
    text = SITE % "reverse_proxy {\n\t\tto {$API_UPSTREAM:api:8080}\n\t}"
    assert "*" in caddy_api_paths(text)


def test_the_caddy_guard_ignores_what_goes_to_the_web_and_comments() -> None:
    text = SITE % (
        "# handle /approve { reverse_proxy {$API_UPSTREAM} }\n"
        "\thandle /approve {\n\t\treverse_proxy {$WEB_UPSTREAM:web:8080}\n\t}"
    )
    assert caddy_api_paths(text) == ["/mcp", "/mcp/*", "/api/v1/*"]
