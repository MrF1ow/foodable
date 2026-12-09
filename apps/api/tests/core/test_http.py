"""core/http.py: security headers, body limit, CORS, shutdown gate, access log."""

import logging
from collections.abc import AsyncGenerator

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

from foodable_api.core.errors import CODES, Code
from foodable_api.core.http import (
    BODY_LIMIT_BYTES,
    ShutdownGate,
    mask_ip,
    redact_path_for_access_log,
)
from foodable_api.main import create_app
from tests.support.app import make_settings, serving
from tests.support.pg import TempPostgres


class Item(BaseModel):
    name: str


def app_with_routes(**env: str) -> FastAPI:
    app = create_app(make_settings(**env))

    @app.get("/boom")
    async def boom() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        raise RuntimeError("secret internals")

    @app.post("/items")
    async def items(item: Item) -> dict[str, int]:  # pyright: ignore[reportUnusedFunction]
        return {"length": len(item.name)}

    @app.get("/probe")
    async def probe() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        return {"ok": True}

    @app.get("/own-csp")
    async def own_csp() -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return JSONResponse(
            {}, headers={"Content-Security-Policy": "default-src 'none'"}
        )

    @app.post("/echo")
    async def echo(request: Request) -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        return PlainTextResponse(str(len(await request.body())))

    touched: list[int] = []
    app.state.touched = touched

    @app.post("/touch")
    async def touch(request: Request) -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        touched.append(1)
        return PlainTextResponse(str(len(await request.body())))

    return app


# ---- security headers ----


async def test_every_response_carries_the_security_headers() -> None:
    async with serving(app_with_routes()) as client:
        for path in ("/probe", "/nope", "/healthz"):
            res = await client.get(path)
            assert res.headers["x-content-type-options"] == "nosniff", path
            assert res.headers["x-frame-options"] == "DENY", path
            assert res.headers["referrer-policy"] == "no-referrer", path
            csp = res.headers["content-security-policy"]
            assert "default-src 'self'" in csp, path
            assert "frame-ancestors 'none'" in csp, path


async def test_a_trailing_slash_is_a_404_and_never_a_redirect_to_http() -> None:
    # Starlette's redirect_slashes answers 307 with a Location built from the scheme the
    # api sees (plain HTTP behind Caddy): behind a TLS proxy that sends the client to
    # http://, and a platform edge that upgrades it turns a POST into a GET.
    async with serving(app_with_routes()) as client:
        for method, path in (
            ("GET", "/probe/"),
            ("POST", "/items/"),
            ("GET", "/healthz/"),
        ):
            res = await client.request(
                method,
                path,
                headers={"host": "food.example", "x-forwarded-proto": "https"},
            )
            assert res.status_code == 404, path
            assert "location" not in res.headers, path
            assert res.json()["code"] == "not_found", path


async def test_a_handlers_own_content_security_policy_is_kept() -> None:
    async with serving(app_with_routes()) as client:
        res = await client.get("/own-csp")
    assert res.headers["content-security-policy"] == "default-src 'none'"


# ---- an unhandled error keeps the headers a browser needs ----

ALLOWED = "https://food.example"
# What every answer carries, whatever its status: the security headers and CORS.
STAMPED = (
    "x-content-type-options",
    "x-frame-options",
    "content-security-policy",
    "referrer-policy",
    "access-control-allow-origin",
    "access-control-expose-headers",
    "vary",
)


async def test_an_unhandled_error_answers_500_with_the_same_headers_as_a_404() -> None:
    app = app_with_routes(ALLOWED_ORIGINS=ALLOWED)
    async with serving(app) as client:
        found = await client.get("/nope", headers={"Origin": ALLOWED})
        crashed = await client.get("/boom", headers={"Origin": ALLOWED})
    assert found.status_code == 404
    assert crashed.status_code == 500
    assert crashed.headers["content-type"] == "application/problem+json"
    assert crashed.json()["code"] == "internal"
    assert "secret internals" not in crashed.text
    for name in STAMPED:
        assert crashed.headers[name] == found.headers[name], name
    assert crashed.headers["access-control-allow-origin"] == ALLOWED


async def test_an_unhandled_error_is_logged_with_its_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR, logger="foodable.http"):
        async with serving(app_with_routes()) as client:
            await client.get("/boom")
    # The log handler formats the record with its traceback and the exception line.
    assert "[req] unhandled error on GET /boom" in caplog.text
    assert "RuntimeError: secret internals" in caplog.text


async def test_an_unhandled_error_is_access_logged_as_a_500(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="foodable.http"):
        async with serving(app_with_routes()) as client:
            await client.get("/boom")
    assert any("[req] GET /boom 500 " in r.getMessage() for r in caplog.records)


# ---- body limit ----


async def test_a_body_over_one_megabyte_is_refused_as_problem_json() -> None:
    assert BODY_LIMIT_BYTES == 1024 * 1024
    async with serving(app_with_routes()) as client:
        res = await client.post("/echo", content=b"x" * (BODY_LIMIT_BYTES + 1))
    assert res.status_code == 413
    assert res.headers["content-type"] == "application/problem+json"
    assert res.json()["code"] == "payload_too_large"
    assert res.json()["status"] == CODES[Code.payload_too_large].status


async def test_a_declared_length_over_the_limit_is_refused_before_the_route_runs() -> (
    None
):
    app = app_with_routes()
    async with serving(app) as client:
        res = await client.post("/touch", content=b"x" * (BODY_LIMIT_BYTES + 1))
    assert res.status_code == 413
    assert app.state.touched == []


async def test_a_streamed_body_over_the_limit_is_refused_too() -> None:
    async def chunks() -> AsyncGenerator[bytes]:
        for _ in range(BODY_LIMIT_BYTES // 1000 + 2):
            yield b"x" * 1000

    async with serving(app_with_routes()) as client:
        res = await client.post("/echo", content=chunks())
    assert res.status_code == 413
    assert res.json()["code"] == "payload_too_large"


async def test_a_streamed_json_body_over_the_limit_is_413_not_400() -> None:
    # A route that parses a JSON body (FastAPI) used to turn the refusal into a 400.
    body = b'{"name":"' + b"x" * BODY_LIMIT_BYTES + b'"}'

    async def chunks() -> AsyncGenerator[bytes]:
        for start in range(0, len(body), 65536):
            yield body[start : start + 65536]

    async with serving(app_with_routes()) as client:
        streamed = await client.post(
            "/items", content=chunks(), headers={"content-type": "application/json"}
        )
        declared = await client.post(
            "/items", content=body, headers={"content-type": "application/json"}
        )
    for res in (streamed, declared):
        assert res.status_code == 413
        assert res.headers["content-type"] == "application/problem+json"
        assert res.json()["code"] == "payload_too_large"


async def test_a_json_body_under_the_limit_is_read_by_the_route() -> None:
    async with serving(app_with_routes()) as client:
        res = await client.post("/items", json={"name": "x" * 1000})
    assert res.status_code == 200
    assert res.json() == {"length": 1000}


async def test_a_body_of_exactly_one_megabyte_goes_through() -> None:
    async with serving(app_with_routes()) as client:
        res = await client.post("/echo", content=b"x" * BODY_LIMIT_BYTES)
    assert res.status_code == 200
    assert res.text == str(BODY_LIMIT_BYTES)


# ---- CORS ----


async def test_localhost_and_loopback_origins_are_allowed() -> None:
    async with serving(app_with_routes()) as client:
        for origin in (
            "http://localhost:3000",
            "https://127.0.0.1",
            "http://localhost",
        ):
            res = await client.get("/probe", headers={"origin": origin})
            assert res.headers["access-control-allow-origin"] == origin


async def test_only_listed_origins_are_allowed_besides_loopback() -> None:
    app = app_with_routes(ALLOWED_ORIGINS="https://food.example, https://b.example")
    async with serving(app) as client:
        ok = await client.get("/probe", headers={"origin": "https://food.example"})
        assert ok.headers["access-control-allow-origin"] == "https://food.example"
        bad = await client.get("/probe", headers={"origin": "https://evil.example"})
        assert "access-control-allow-origin" not in bad.headers
        look_alike = await client.get(
            "/probe", headers={"origin": "http://localhost.evil.example"}
        )
        assert "access-control-allow-origin" not in look_alike.headers


# What apps/server's Hono `cors()` answers for the same configuration (Hono 4.13, the
# options in apps/server/src/index.ts), recorded by running it. The api answers the
# same, so a browser or an agent sees one behaviour whichever server it reaches.
HONO_EXPOSE = "Mcp-Session-Id,Mcp-Protocol-Version,Content-Type"
HONO_METHODS = "GET,POST,DELETE,OPTIONS"
HONO_PREFLIGHT_VARY = "Origin, Access-Control-Request-Headers"


def preflight_headers(origin: str | None, requested: str | None) -> dict[str, str]:
    headers = {"access-control-request-method": "POST"}
    if origin is not None:
        headers["origin"] = origin
    if requested is not None:
        headers["access-control-request-headers"] = requested
    return headers


async def test_a_preflight_reflects_the_requested_headers_and_names_the_methods() -> (
    None
):
    async with serving(app_with_routes()) as client:
        res = await client.options(
            "/mcp",
            headers=preflight_headers(
                "http://localhost:3000", "content-type, mcp-param-x"
            ),
        )
    assert res.status_code == 204
    assert res.content == b""
    assert res.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert res.headers["access-control-allow-headers"] == "content-type,mcp-param-x"
    assert res.headers["access-control-allow-methods"] == HONO_METHODS
    assert res.headers["access-control-max-age"] == "86400"
    assert res.headers["access-control-expose-headers"] == HONO_EXPOSE
    assert "access-control-allow-credentials" not in res.headers
    # One Vary header, not one per library layer.
    assert res.headers.get_list("vary") == [HONO_PREFLIGHT_VARY]


async def test_a_preflight_without_requested_headers_varies_on_origin_only() -> None:
    async with serving(app_with_routes()) as client:
        res = await client.options(
            "/mcp", headers=preflight_headers("http://localhost:3000", None)
        )
    assert res.status_code == 204
    assert "access-control-allow-headers" not in res.headers
    assert res.headers.get_list("vary") == ["Origin"]


async def test_a_preflight_from_a_listed_origin_is_allowed() -> None:
    app = app_with_routes(ALLOWED_ORIGINS="https://claude.ai, https://b.example")
    async with serving(app) as client:
        res = await client.options(
            "/mcp", headers=preflight_headers("https://claude.ai", "content-type")
        )
    assert res.status_code == 204
    assert res.headers["access-control-allow-origin"] == "https://claude.ai"


async def test_a_preflight_from_a_disallowed_origin_is_204_without_allow_origin() -> (
    None
):
    # Hono answers 204 and leaves Allow-Origin off, so the browser refuses the call;
    # Starlette's own middleware answers 400 "Disallowed CORS origin".
    async with serving(app_with_routes()) as client:
        evil = await client.options(
            "/mcp", headers=preflight_headers("https://evil.example", "content-type")
        )
        no_origin = await client.options(
            "/mcp", headers=preflight_headers(None, "content-type")
        )
        look_alike = await client.options(
            "/mcp",
            headers=preflight_headers("http://localhost.evil.example", "content-type"),
        )
    for res in (evil, no_origin, look_alike):
        assert res.status_code == 204
        assert res.content == b""
        assert "access-control-allow-origin" not in res.headers
        assert res.headers["access-control-allow-methods"] == HONO_METHODS
        assert res.headers.get_list("vary") == [HONO_PREFLIGHT_VARY]


async def test_every_options_request_is_answered_by_cors_before_routing() -> None:
    # Hono's cors() handles any OPTIONS, with or without Access-Control-Request-Method,
    # on a path that has no route too.
    async with serving(app_with_routes()) as client:
        plain = await client.options("/probe", headers={"origin": "http://localhost"})
        unknown = await client.options("/nope", headers={"origin": "http://localhost"})
    for res in (plain, unknown):
        assert res.status_code == 204
        assert res.headers["access-control-allow-origin"] == "http://localhost"


async def test_a_simple_response_varies_on_origin_whether_or_not_it_is_allowed() -> (
    None
):
    async with serving(app_with_routes()) as client:
        allowed = await client.get("/probe", headers={"origin": "http://localhost"})
        denied = await client.get("/probe", headers={"origin": "https://evil.example"})
        bare = await client.get("/probe")
    assert allowed.headers.get_list("vary") == ["Origin"]
    assert "access-control-allow-origin" not in denied.headers
    assert denied.headers.get_list("vary") == ["Origin"]
    assert bare.headers.get_list("vary") == ["Origin"]
    # Hono sets the exposed headers on every answer.
    assert denied.headers["access-control-expose-headers"] == HONO_EXPOSE


async def test_origin_is_added_to_a_vary_the_route_already_set() -> None:
    app = app_with_routes()

    @app.get("/varies")
    async def varies() -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return JSONResponse({}, headers={"Vary": "Accept-Encoding"})

    async with serving(app) as client:
        res = await client.get("/varies", headers={"origin": "http://localhost"})
    assert res.headers.get_list("vary") == ["Accept-Encoding, Origin"]


async def test_the_mcp_response_headers_are_exposed_to_browsers() -> None:
    async with serving(app_with_routes()) as client:
        res = await client.get("/probe", headers={"origin": "http://localhost:3000"})
    exposed = res.headers["access-control-expose-headers"].lower()
    for name in ("mcp-session-id", "mcp-protocol-version", "content-type"):
        assert name in exposed


# ---- shutdown gate ----


async def test_while_shutting_down_everything_answers_503_with_retry_after() -> None:
    app = app_with_routes()
    gate: ShutdownGate = app.state.shutdown
    async with serving(app) as client:
        assert (await client.get("/healthz")).status_code == 200
        gate.begin()
        health = await client.get("/healthz")
        assert health.status_code == 503
        assert health.headers["retry-after"] == "1"
        assert health.headers["content-type"] == "application/problem+json"
        assert health.json()["code"] == "shutting_down"
        other = await client.get("/probe")
        assert other.status_code == 503
        assert other.json()["code"] == "shutting_down"


async def test_while_shutting_down_mcp_answers_a_json_rpc_error() -> None:
    app = app_with_routes()
    async with serving(app) as client:
        app.state.shutdown.begin()
        res = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"accept": "application/json, text/event-stream"},
        )
    assert res.status_code == 503
    assert res.headers["retry-after"] == "1"
    assert res.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32000, "message": "Server is shutting down, retry shortly"},
    }


async def test_the_shutdown_refusal_still_carries_the_cors_header() -> None:
    app = app_with_routes()
    async with serving(app) as client:
        app.state.shutdown.begin()
        res = await client.get("/probe", headers={"origin": "http://localhost:3000"})
    assert res.status_code == 503
    assert res.headers["access-control-allow-origin"] == "http://localhost:3000"


async def test_a_preflight_is_answered_even_while_shutting_down() -> None:
    app = app_with_routes()
    async with serving(app) as client:
        app.state.shutdown.begin()
        res = await client.options(
            "/probe",
            headers={
                "origin": "http://localhost:3000",
                "access-control-request-method": "GET",
            },
        )
    assert res.status_code == 204


# ---- access log ----


async def test_a_request_is_logged_with_its_status_and_a_masked_address(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="foodable.http")
    async with serving(app_with_routes()) as client:
        await client.get("/nope")
    lines = [m for m in caplog.messages if m.startswith("[req] ")]
    assert len(lines) == 1
    assert lines[0].startswith("[req] GET /nope 404 ")
    assert lines[0].endswith(" ip=127.0.0.x")
    assert "ms ip=" in lines[0]


async def test_health_checks_are_not_logged(
    pg: TempPostgres, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="foodable.http")
    app = app_with_routes(DATABASE_URL=pg.owner_url)
    async with serving(app) as client:
        await client.get("/healthz")
        await client.get("/readyz")
    assert [m for m in caplog.messages if m.startswith("[req] ")] == []


async def test_a_secret_token_in_a_path_is_never_logged(
    pg: TempPostgres, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="foodable.http")
    # A live database: against the dead one the export lookup waits out the pool's
    # connect timeout (15 s) before it answers, and the answer is not the point.
    async with serving(app_with_routes(DATABASE_URL=pg.owner_url)) as client:
        await client.get("/exports/abc.def.secret")
        await client.get("/s/sharetoken123")
    text = "\n".join(caplog.messages)
    assert "secret" not in text
    assert "sharetoken123" not in text
    assert "/exports/[redacted]" in text
    assert "/s/[redacted]" in text


async def test_a_share_view_or_sign_in_handle_in_an_api_path_is_never_logged(
    pg: TempPostgres, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="foodable.http")
    async with serving(app_with_routes(DATABASE_URL=pg.owner_url)) as client:
        await client.get("/api/v1/recipes/share-views/sharetoken123")
        await client.get("/api/v1/recipes/share-views/sharetoken456/document")
        await client.get("/API/v1//Recipes/share-views/sharetoken789")
        await client.get("/api/v1/recipes/%73hare-views/sharetokenabc")
        await client.get("/auth/login-sessions/signinhandle1")
    lines = [m for m in caplog.messages if m.startswith("[req] GET ")]
    assert len(lines) == 5
    text = "\n".join(caplog.messages)
    for secret in ("sharetoken", "signinhandle"):
        assert secret not in text
    assert text.count("/api/v1/recipes/share-views/[redacted]") == 4
    assert "/auth/login-sessions/[redacted]" in text


def test_redact_path_for_access_log_keeps_paths_without_a_secret() -> None:
    for path in (
        "/api/v1/recipes/share-views",
        "/api/v1/recipes/share-links/0b6c2f5e-2f1c-4a52-9d0e-6a0d1f3f7e11",
        "/api/v1/recipes/abc",
        "/auth/login-sessions",
        "/auth/login",
    ):
        assert redact_path_for_access_log(path) == path, path


def test_redact_path_for_access_log_matches_the_bun_app() -> None:
    cases = {
        "/exports/tok": "/exports/[redacted]",
        "//exports/tok": "/exports/[redacted]",
        "/Exports/tok": "/exports/[redacted]",
        "/s/tok": "/s/[redacted]",
        "/%73/tok": "/s/[redacted]",
        "/%2573/tok": "/%2573/tok",
        "/exports": "/exports",
        "/s": "/s",
        "/api/v1/me": "/api/v1/me",
        "/mcp": "/mcp",
    }
    for raw, want in cases.items():
        assert redact_path_for_access_log(raw) == want, raw


def test_mask_ip_keeps_a_subnet_only() -> None:
    assert mask_ip("203.0.113.77") == "203.0.113.x"
    assert mask_ip("::ffff:203.0.113.77") == "203.0.113.x"
    assert mask_ip("2001:db8:85a3:1::7334") == "2001:db8:85a3:x"
    assert mask_ip("unknown") == "-"
    assert mask_ip("") == "-"
    assert mask_ip(None) == "-"
    assert mask_ip("not an ip") == "-"
