"""The ``/mcp`` auth gate, pinned to TS's middleware on a real database.

TS's route is ``banRepeatAuthFailures``, ``authenticateBearer``, ``rateLimit``, then
``handleMcp``: a client banned for repeated failures gets 429 before its token is
read, a missing or bad token gets 401 with the resource metadata link (and a strike),
and a good one is counted against its per-minute budget. All of it runs before the
body is read, so an unauthenticated request with a bad body still gets the 401.

Each scenario is a run of raw requests sent to TS's real app, ``index.ts`` with every
middleware (``tests.support.ts_mcp.ts_gate_answers``), and then to the api on the same
database,
with the strike and bucket tables emptied between the two, and the answers must agree
on the status, the gate's headers and the body.
"""

import json
import logging
import re
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from foodable_api.core import db
from foodable_api.core.auth import bearer
from foodable_api.core.auth.bearer import BearerRefused
from foodable_api.core.db import Pools
from tests.core.auth.test_bearer import (
    HOUSEHOLD_TOKEN,
    ts_rotate_household_token,
    ts_store_token,
)
from tests.core.conftest import (
    CLIENT_ID,
    CLIENT_SECRET,
    MEMBER_ID,
    SECRET,
    RealDb,
    auth_app,
    seed_household,
    served,
)
from tests.support.mcp import ERA_2026
from tests.support.ts_mcp import (
    Answer,
    RawRequest,
    ts_gate_access_lines,
    ts_gate_answers,
)

_URL = "http://parity.local/mcp"
_PING = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
_GOOD = [
    ("host", "parity.local"),
    ("accept", "application/json, text/event-stream"),
    ("content-type", "application/json"),
    ("mcp-protocol-version", "2025-11-25"),
]
# What TS's app needs to load, the values ``auth_app`` gives the api.
_TS_ENV = {
    "SESSION_SECRET": SECRET,
    "OAUTH_CLIENT_ID": CLIENT_ID,
    "OAUTH_CLIENT_SECRET": CLIENT_SECRET,
}
# The gate's own headers, compared on every answer.
_GATE_HEADERS = (
    "www-authenticate",
    "retry-after",
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
)


def _ping(
    *auth: tuple[str, str], body: bytes = _PING, method: str = "POST"
) -> RawRequest:
    return RawRequest(method=method, headers=[*_GOOD, *auth], body=body, url=_URL)


def _bearer(token: str) -> tuple[str, str]:
    return ("authorization", f"Bearer {token}")


def _forget_strikes(real: RealDb) -> None:
    real.execute("delete from public.auth_bans")
    real.execute("delete from public.rate_limit_buckets")


async def _chunks(body: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(body), 65536):
        yield body[start : start + 65536]


async def _api_answers(real: RealDb, requests: Sequence[RawRequest]) -> list[Answer]:
    out: list[Answer] = []
    async with served(auth_app(real), real, base_url="http://parity.local") as client:
        for r in requests:
            content = _chunks(r.body) if r.streamed and r.body is not None else r.body
            got = await client.request(
                r.method, "/mcp", headers=r.headers, content=content
            )
            if r.streamed:
                assert "content-length" not in got.request.headers
            out.append(Answer(got.status_code, dict(got.headers), got.text))
    return out


def _gate_view(answer: Answer) -> dict[str, Any]:
    view: dict[str, Any] = {
        "status": answer.status,
        **{h: answer.headers.get(h) for h in _GATE_HEADERS},
    }
    if answer.status in (401, 429, 503):
        view["body"] = json.loads(answer.body)
    return view


def _unclocked(view: dict[str, Any]) -> dict[str, Any]:
    """A view with its wait in seconds taken out, checked to be most of a minute: how
    long a rate-limit window has left depends on how fast the requests ran."""
    retry = view.get("retry-after")
    if retry is None:
        return view
    assert 50 <= int(retry) <= 60
    body = view["body"]
    return {
        **view,
        "retry-after": "<s>",
        "body": {
            **body,
            "error_description": re.sub(
                r"Retry after \d+s", "Retry after <s>", body["error_description"]
            ),
        },
    }


async def _both(
    real: RealDb, requests: list[RawRequest], *, clocked: bool = False
) -> list[dict[str, Any]]:
    return (await _both_answers(real, requests, clocked=clocked))[1]


async def _both_answers(
    real: RealDb, requests: list[RawRequest], *, clocked: bool = False
) -> tuple[list[Answer], list[dict[str, Any]]]:
    """TS's answers and the gate view both servers agree on."""
    _forget_strikes(real)
    ts = ts_gate_answers(real.owner_url, real.app_url, requests, _TS_ENV)
    _forget_strikes(real)
    api = await _api_answers(real, requests)
    want = [_gate_view(a) for a in ts]
    got = [_gate_view(a) for a in api]
    if clocked:
        want, got = [_unclocked(v) for v in want], [_unclocked(v) for v in got]
    assert got == want
    return ts, want


async def test_no_token_or_a_bad_one_is_typescript_s_401(real_db: RealDb) -> None:
    seed_household(real_db)
    got = await _both(
        real_db,
        [
            _ping(),
            _ping(("authorization", "Basic abc")),
            _ping(("authorization", "bearer lowercase")),
            _ping(_bearer("nobody")),
            # The gate answers before the body or the method is looked at.
            _ping(body=b"{not json"),
            RawRequest(method="GET", headers=[("host", "parity.local")], url=_URL),
            RawRequest(
                headers=[("host", "parity.local"), ("content-type", "text/plain")],
                body=b"x",
                url=_URL,
            ),
        ],
    )
    assert [a["status"] for a in got] == [401] * 7
    assert got[0]["body"]["error"] == "unauthorized"
    assert got[3]["body"]["error"] == "invalid_token"
    assert got[0]["www-authenticate"] is not None


async def test_a_token_is_counted_against_its_minute(real_db: RealDb) -> None:
    seed_household(real_db)
    member = ts_store_token(real_db, MEMBER_ID)
    ts_rotate_household_token(real_db)
    got = await _both(
        real_db,
        [
            _ping(_bearer(member)),
            _ping(_bearer(member)),
            _ping(_bearer(HOUSEHOLD_TOKEN)),
        ],
    )
    assert [a["status"] for a in got] == [200, 200, 200]


_DISCOVER = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "server/discover",
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": ERA_2026,
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        },
    }
).encode()


def _sent(
    auth: tuple[str, str], body: bytes | None, *headers: tuple[str, str]
) -> RawRequest:
    return RawRequest(
        headers=[("host", "parity.local"), auth, *headers], body=body, url=_URL
    )


async def test_the_budget_headers_ride_every_answer_past_the_limiter(
    real_db: RealDb,
) -> None:
    """In TS's real app ``cors()`` touches the answer before the route, so Hono merges
    the limiter's ``X-RateLimit-*`` headers into whatever ``handleMcp`` answers: the
    SDK's served answers and refusals as well as the 405. The 401 comes before the
    limiter and the preflight never reaches the route, so neither carries them."""
    seed_household(real_db)
    member = ts_store_token(real_db, MEMBER_ID)
    auth = _bearer(member)
    accept = ("accept", "application/json, text/event-stream")
    json_body = ("content-type", "application/json")
    legacy = ("mcp-protocol-version", "2025-11-25")
    requests = {
        "sse": _ping(auth),
        "json": _sent(
            auth,
            _DISCOVER,
            accept,
            json_body,
            ("mcp-protocol-version", ERA_2026),
            ("mcp-method", "server/discover"),
        ),
        "notification": _sent(
            auth,
            json.dumps(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}
            ).encode(),
            accept,
            json_body,
            legacy,
        ),
        "get": RawRequest(
            method="GET", headers=[("host", "parity.local"), auth], url=_URL
        ),
        "content type": _sent(auth, b"x", ("content-type", "text/plain")),
        "accept": _sent(auth, _PING, ("accept", "text/html"), json_body, legacy),
        "parse error": _ping(auth, body=b"{bad"),
        "no token": _ping(),
        "preflight": RawRequest(
            method="OPTIONS",
            headers=[
                ("host", "parity.local"),
                ("origin", "http://localhost:3000"),
                ("access-control-request-method", "POST"),
                ("access-control-request-headers", "authorization,content-type"),
            ],
            url=_URL,
        ),
    }
    ts, got = await _both_answers(real_db, list(requests.values()))
    media = {
        name: a.headers.get("content-type", "").split(";")[0]
        for name, a in zip(requests, ts, strict=True)
    }
    assert (media["sse"], media["json"]) == ("text/event-stream", "application/json")
    seen = {
        name: (view["status"], view["x-ratelimit-limit"], view["x-ratelimit-remaining"])
        for name, view in zip(requests, got, strict=True)
    }
    assert seen == {
        "sse": (200, "60", "59"),
        "json": (200, "60", "58"),
        "notification": (202, "60", "57"),
        "get": (405, "60", "56"),
        "content type": (415, "60", "55"),
        "accept": (406, "60", "54"),
        "parse error": (400, "60", "53"),
        "no token": (401, None, None),
        "preflight": (204, None, None),
    }


async def test_the_sixty_first_request_in_a_minute_is_429(real_db: RealDb) -> None:
    seed_household(real_db)
    member = ts_store_token(real_db, MEMBER_ID)
    got = await _both(real_db, [_ping(_bearer(member))] * 61, clocked=True)
    assert [a["status"] for a in got] == [200] * 60 + [429]
    assert got[-1]["body"]["error"] == "rate_limited"


async def test_twenty_failures_in_a_row_ban_the_address(real_db: RealDb) -> None:
    """The twentieth failure trips the ban and is still a 401; the next request is
    shed with 429 before its token is read, even a good one."""
    seed_household(real_db)
    member = ts_store_token(real_db, MEMBER_ID)
    got = await _both(
        real_db, [*[_ping(_bearer("nobody"))] * 20, _ping(_bearer(member))]
    )
    assert [a["status"] for a in got] == [401] * 20 + [429]
    assert got[-1]["retry-after"] == "300"


async def test_a_success_clears_the_strikes(real_db: RealDb) -> None:
    seed_household(real_db)
    member = ts_store_token(real_db, MEMBER_ID)
    got = await _both(
        real_db,
        [
            *[_ping(_bearer("nobody"))] * 19,
            _ping(_bearer(member)),
            *[_ping(_bearer("nobody"))] * 2,
        ],
    )
    assert [a["status"] for a in got] == [401] * 19 + [200, 401, 401]


async def test_a_ban_is_left_out_of_the_access_log(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    seed_household(real_db)
    _forget_strikes(real_db)
    caplog.set_level(logging.INFO, logger="foodable.http")
    answers = await _api_answers(real_db, [_ping(_bearer("nobody"))] * 21)
    assert [a.status for a in answers] == [401] * 20 + [429]
    lines = [r.getMessage() for r in caplog.records if "[req]" in r.getMessage()]
    assert sum(" 401 " in line for line in lines) == 20
    assert not any(" 429 " in line for line in lines)


# TS's answers when the store cannot be reached, which a test cannot provoke in TS
# without breaking its database for the ban read too (``middleware.ts``).
_BAN_STORE_DOWN = {
    "error": "temporarily_unavailable",
    "error_description": "Unable to check authentication state, try again",
}
_CANNOT_VERIFY = {
    "error": "invalid_token",
    "error_description": "Unable to verify token, try again",
}


async def test_a_ban_store_that_cannot_answer_is_503(real_db: RealDb) -> None:
    app = auth_app(real_db)
    async with served(app, real_db, base_url="http://parity.local") as client:
        dead = await Pools.open(
            "postgresql://postgres@127.0.0.1:1/foodable", None, connect_timeout=0.5
        )
        db.install(dead)
        try:
            got = await client.post("/mcp", headers=dict(_GOOD), content=_PING)
        finally:
            db.install(real_db.pools)
            await dead.close()
    assert got.status_code == 503
    assert got.headers["retry-after"] == "5"
    assert got.json() == _BAN_STORE_DOWN


async def test_a_token_that_cannot_be_checked_is_401_without_a_strike(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_household(real_db)
    _forget_strikes(real_db)

    async def unavailable(_: str) -> BearerRefused:
        return BearerRefused("unavailable")

    monkeypatch.setattr(bearer, "lookup_bearer", unavailable)
    async with served(auth_app(real_db), real_db, "http://parity.local") as client:
        got = await client.post(
            "/mcp", headers={**dict(_GOOD), "authorization": "Bearer x"}, content=_PING
        )
    assert got.status_code == 401
    assert got.json() == _CANNOT_VERIFY
    assert got.headers["www-authenticate"].startswith("Bearer resource_metadata=")
    assert real_db.scalar("select count(*) from public.auth_bans") == 0


def _delete_water(token: str, entry_id: str) -> RawRequest:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "delete_water", "arguments": {"id": entry_id}},
    }
    return RawRequest(
        headers=[*_GOOD, _bearer(token)], body=json.dumps(body).encode(), url=_URL
    )


def _water_entry(real: RealDb) -> str:
    return str(
        real.scalar(
            "insert into public.water_log (user_id, amount_ml) values (%s, 250) "
            "returning id",
            (MEMBER_ID,),
        )
    )


async def test_an_agent_write_names_its_connection_as_typescript_does(
    real_db: RealDb,
) -> None:
    """The activity list's ``connection`` is TS's ``tokenClient``: the OAuth app's
    name, else its client id, cut to 80 UTF-16 units; a token with no client has
    none ("OAuth app"). Each token deletes one water entry through TS's real app
    and one through the api, and both rows name the same connection."""
    seed_household(real_db)
    real_db.execute("update public.household_members set agents_can_delete = true")
    named, nameless = (
        "00000000-0000-4000-8000-1a0000000002",
        "00000000-0000-4000-8000-1a0000000003",
    )
    real_db.execute(
        "insert into public.registered_clients (id, client_name, redirect_uris) "
        "values (%s, %s, array['https://x.example/cb']), "
        "(%s, null, array['https://x.example/cb'])",
        # 60 astral characters: 120 UTF-16 units, cut to 40 of them as JS counts.
        (named, "\U0001f966" * 60, nameless),
    )
    tokens = [
        ts_store_token(real_db, MEMBER_ID, "deploy-wide-client"),
        ts_store_token(real_db, MEMBER_ID, named),
        ts_store_token(real_db, MEMBER_ID, nameless),
        ts_store_token(real_db, MEMBER_ID, None),
    ]

    def connections() -> list[str]:
        got = real_db.rows(
            "select connection from public.agent_actions order by created_at, id"
        )
        real_db.execute("delete from public.agent_actions")
        return [row[0] for row in got]

    real_db.execute("delete from public.agent_actions")
    for answer in ts_gate_answers(
        real_db.owner_url,
        real_db.app_url,
        [_delete_water(t, _water_entry(real_db)) for t in tokens],
        _TS_ENV,
    ):
        assert answer.status == 200, answer.body
    ts = connections()
    _forget_strikes(real_db)
    for answer in await _api_answers(
        real_db, [_delete_water(t, _water_entry(real_db)) for t in tokens]
    ):
        assert answer.status == 200, answer.body
    assert connections() == ts
    assert ts == [
        "deploy-wide-client",
        "\U0001f966" * 40,
        nameless,
        "OAuth app",
    ]


_ACCEPT_BOTH = ("accept", "application/json, text/event-stream")
_JSON = ("content-type", "application/json")


def _legacy(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    notification: bool = False,
    accept: str = "application/json, text/event-stream",
) -> RawRequest:
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if not notification:
        body["id"] = 1
    if params is not None:
        body["params"] = params
    return RawRequest(
        headers=[
            ("host", "parity.local"),
            _bearer(HOUSEHOLD_TOKEN),
            ("accept", accept),
            _JSON,
            ("mcp-protocol-version", "2025-11-25"),
        ],
        body=json.dumps(body).encode(),
        url=_URL,
    )


def _modern(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    client: Any = None,
    notification: bool = False,
    version: str = ERA_2026,
) -> RawRequest:
    meta: dict[str, Any] = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    if client is not None:
        meta["io.modelcontextprotocol/clientInfo"] = client
    body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "method": method,
        "params": {**(params or {}), "_meta": meta},
    }
    if not notification:
        body["id"] = 1
    headers = [
        ("host", "parity.local"),
        _bearer(HOUSEHOLD_TOKEN),
        _ACCEPT_BOTH,
        _JSON,
        ("mcp-protocol-version", version),
        ("mcp-method", method),
    ]
    if method == "tools/call":
        headers.append(("mcp-name", (params or {})["name"]))
    return RawRequest(headers=headers, body=json.dumps(body).encode(), url=_URL)


def _initialize(client: Any) -> RawRequest:
    return _legacy(
        "initialize",
        {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": client},
    )


def _comparable(line: str) -> str:
    """An access line without its duration and address, which differ by run."""
    return re.sub(r" \d+ms ip=\S+", " <ms> ip=<ip>", line)


async def test_the_access_line_names_the_era_and_the_client_as_typescript_does(
    real_db: RealDb, caplog: pytest.LogCaptureFixture
) -> None:
    """TS's ``[req]`` line adds ` era=legacy|modern` once the SDK picked the era and
    ` client=<name/version>` when the protocol carried the client's identity (a
    legacy ``initialize``, every modern request), cleaned of anything that could
    break the line. Requests refused before the era is known carry neither."""
    seed_household(real_db)
    ts_rotate_household_token(real_db)
    get_profile: dict[str, Any] = {"name": "get_profile", "arguments": {}}
    requests = [
        _initialize({"name": "claude-ai", "version": "0.1.0"}),
        _initialize({"name": "grok cli\nx", "version": ""}),
        _initialize({"name": "\u00e9\U0001f966" + "n" * 60, "version": "1.2.3  beta"}),
        _initialize({"name": "", "version": "1"}),
        _initialize({"name": "no-version"}),
        _legacy("tools/list"),
        _legacy("tools/call", get_profile),
        _legacy("notifications/initialized", notification=True),
        _legacy("tools/list", accept="text/html"),
        RawRequest(
            headers=[
                *_GOOD[:3],
                ("mcp-protocol-version", "1999-01-01"),
                _bearer(HOUSEHOLD_TOKEN),
            ],
            body=_PING,
            url=_URL,
        ),
        _legacy("tools/call", {"name": "get_profile", "arguments": None}),
        RawRequest(headers=[*_GOOD, _bearer(HOUSEHOLD_TOKEN)], body=b"{x", url=_URL),
        RawRequest(
            headers=[
                ("host", "parity.local"),
                _bearer(HOUSEHOLD_TOKEN),
                ("accept", "text/html"),
                _JSON,
            ],
            body=b"{x",
            url=_URL,
        ),
        RawRequest(
            headers=[
                ("host", "parity.local"),
                _bearer(HOUSEHOLD_TOKEN),
                _ACCEPT_BOTH,
                ("content-type", "text/plain"),
            ],
            body=b"{}",
            url=_URL,
        ),
        RawRequest(method="GET", headers=[*_GOOD, _bearer(HOUSEHOLD_TOKEN)], url=_URL),
        _ping(),
        _modern("server/discover", client={"name": "claude-ai", "version": "2.0"}),
        _modern("server/discover"),
        _modern("tools/list", client={"name": "ChatGPT", "version": "1"}),
        _modern("tools/call", get_profile, client={"name": "x y", "version": "1"}),
        _modern("prompts/list", client={"name": "u", "version": "1"}),
        _modern(
            "tools/list", client={"name": "z", "version": "1"}, version="2099-01-01"
        ),
        _modern("subscriptions/listen", client={"name": "z", "version": "1"}),
        _modern(
            "notifications/cancelled",
            {"requestId": 3},
            client={"name": "n", "version": "1"},
            notification=True,
        ),
        _modern("tools/list", client={"name": "a\tb   c\u00e9", "version": "9 9"}),
    ]
    ts = ts_gate_access_lines(real_db.owner_url, real_db.app_url, requests, _TS_ENV)
    assert len(ts) == len(requests)
    _forget_strikes(real_db)
    caplog.set_level(logging.INFO, logger="foodable.http")
    await _api_answers(real_db, requests)
    api = [m for m in caplog.messages if m.startswith("[req] ")]
    assert [_comparable(line) for line in api] == [_comparable(line) for line in ts]
    assert " era=legacy client=claude-ai/0.1.0" in ts[0]
    assert ts[1].endswith(" era=legacy client=grok_cli_x")
    assert not any(HOUSEHOLD_TOKEN in line for line in api)


def _too_large_view(answer: Answer) -> tuple[int, str | None, str]:
    return (answer.status, answer.headers.get("content-type"), answer.body)


async def test_a_body_over_a_megabyte_is_typescript_s_flat_413(
    real_db: RealDb,
) -> None:
    """TS's body limit answers ``{"error":"payload_too_large"}`` as ``application/json``
    before the auth gate reads the token: with none, a bad one or a good one alike.
    The api's other paths keep their problem document."""
    seed_household(real_db)
    member = ts_store_token(real_db, MEMBER_ID)
    big = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "get_current_time",
                "arguments": {"pad": "x" * (1024 * 1024 + 10)},
            },
        }
    ).encode()
    requests = [
        RawRequest(headers=[*_GOOD, *auth], body=big, url=_URL)
        for auth in ([], [_bearer("nobody")], [_bearer(member)])
    ]
    _forget_strikes(real_db)
    ts = ts_gate_answers(real_db.owner_url, real_db.app_url, requests, _TS_ENV)
    _forget_strikes(real_db)
    api = await _api_answers(real_db, requests)
    assert [_too_large_view(a) for a in api] == [_too_large_view(a) for a in ts]
    assert json.loads(ts[0].body) == {"error": "payload_too_large"}

    async def chunks() -> AsyncIterator[bytes]:
        for start in range(0, len(big), 65536):
            yield big[start : start + 65536]

    async with served(auth_app(real_db), real_db, "http://parity.local") as client:
        streamed = await client.post(
            "/mcp", headers=[*_GOOD, _bearer(member)], content=chunks()
        )
        elsewhere = await client.post("/api/v1/water", headers=dict(_GOOD), content=big)
    assert "content-length" not in streamed.request.headers
    assert _too_large_view(
        Answer(streamed.status_code, dict(streamed.headers), streamed.text)
    ) == _too_large_view(ts[2])
    assert elsewhere.status_code == 413
    assert elsewhere.headers["content-type"] == "application/problem+json"


# Set by the transport, not by what answered.
_UNCOMPARED = {"date", "content-length", "transfer-encoding", "connection"}


def _whole(answer: Answer) -> tuple[int, dict[str, str], str]:
    headers = {k: v for k, v in answer.headers.items() if k not in _UNCOMPARED}
    return (answer.status, headers, answer.body)


def _strikes_and_budget(real: RealDb) -> tuple[int, int]:
    bans = real.scalar("select count(*) from public.auth_bans")
    budget = real.scalar("select count(*) from public.rate_limit_buckets")
    return (bans, budget)


async def test_a_streamed_body_over_a_megabyte_is_refused_before_the_gate(
    real_db: RealDb,
) -> None:
    """TS's body limit reads a body sent with no Content-Length before the auth gate
    runs: over 1 MB is its flat 413 with no token, a bad one or a good one, on POST
    and DELETE alike, with no CORS or budget headers, no strike and no budget unit."""
    seed_household(real_db)
    member = ts_store_token(real_db, MEMBER_ID)
    big = b"x" * (1024 * 1024 + 10)
    requests = [
        RawRequest(
            method=method,
            headers=[*_GOOD, ("origin", "http://localhost:3000"), *auth],
            body=big,
            url=_URL,
            streamed=True,
        )
        for method in ("POST", "DELETE")
        for auth in ([], [_bearer("nobody")], [_bearer(member)])
    ]
    _forget_strikes(real_db)
    ts = ts_gate_answers(real_db.owner_url, real_db.app_url, requests, _TS_ENV)
    ts_left = _strikes_and_budget(real_db)
    _forget_strikes(real_db)
    api = await _api_answers(real_db, requests)
    assert [_whole(a) for a in api] == [_whole(a) for a in ts]
    assert {a.status for a in ts} == {413}
    assert _strikes_and_budget(real_db) == ts_left == (0, 0)
