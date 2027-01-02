"""core/auth/routes.py: OAuth, discovery, sign-in, logout, revoke-all and ``/me``.

Through the app over HTTP (in process), against a migrated database. The discovery
documents and the ``/register`` body are compared with what was recorded from the
TypeScript server, byte for byte.
"""

import asyncio
import base64
import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx
import psycopg
import pytest

from foodable_api.core.auth import oauth
from foodable_api.core.auth.login_sessions import (
    LoginSession,
    put_login_session,
)
from foodable_api.core.auth.oauth import (
    REGISTER_REDIRECT_URI_MAX,
    REGISTER_REDIRECT_URIS_MAX,
    sweep_unused_clients,
    token_hash,
)
from foodable_api.core.auth.passwords import hash_password
from foodable_api.core.auth.site_sessions import session_id_for
from foodable_api.core.rate_limit import (
    AUTH_LIMIT_PER_WINDOW,
    LOGIN_PAGE_LIMIT_PER_WINDOW,
    RateLimiter,
)
from tests.core.auth.test_oauth import ESCAPING_CHATGPT_CALLBACKS
from tests.core.conftest import (
    CLIENT_ID,
    CLIENT_SECRET,
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)

GOLDENS = Path(__file__).parents[2] / "parity" / "goldens" / "oauth"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
BROWSER = {"origin": "http://localhost:6274"}
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest())
    .rstrip(b"=")
    .decode()
)
PASSWORD = "correct horse battery"
FORM = {"content-type": "application/x-www-form-urlencoded"}


def recorded() -> dict[str, Any]:
    return json.loads((GOLDENS / "discovery.json").read_text("utf-8"))


async def set_password(real: RealDb, user_id: str, password: str = PASSWORD) -> None:
    real.execute(
        "update public.users set password_hash = %s where id = %s",
        (await hash_password(password), user_id),
    )


@pytest.fixture
def app(real_db: RealDb) -> Any:
    seed_household(real_db)
    return auth_app(real_db)


# --- discovery and registration, as recorded


async def test_every_discovery_document_is_byte_equal_to_the_recording(
    real_db: RealDb, app: Any
) -> None:
    golden = recorded()
    paths = [key.split(" ", 1)[1] for key in golden if key.startswith("GET ")]
    assert len(paths) == 6
    async with served(app, real_db, base_url="http://parity.local") as client:
        for path in paths:
            res = await client.get(path, headers=BROWSER)
            want = golden[f"GET {path}"]
            assert res.status_code == want["status"], path
            assert res.text == want["body"], path
            assert res.headers["content-type"] == want["headers"]["content-type"]
            for name, value in want["headers"].items():
                if name.startswith("access-control-"):
                    assert res.headers[name] == value, (path, name)


async def test_the_register_body_is_byte_equal_to_the_recording(
    real_db: RealDb, app: Any
) -> None:
    golden = recorded()
    async with served(app, real_db, base_url="http://parity.local") as client:
        ok = await client.post(
            "/register",
            headers={**BROWSER, "content-type": "application/json"},
            content=json.dumps(
                {"client_name": "Parity Agent", "redirect_uris": [CLAUDE]}
            ),
        )
        outside = await client.post(
            "/register",
            headers={**BROWSER, "content-type": "application/json"},
            content=json.dumps(
                {
                    "client_name": "Parity Agent",
                    "redirect_uris": ["https://evil.example/callback"],
                }
            ),
        )
        not_json = await client.post(
            "/register",
            headers={**BROWSER, "content-type": "application/json"},
            content="not json",
        )
    client_id = ok.json()["client_id"]
    assert re.fullmatch(r"[0-9a-f-]{36}", client_id)
    want = golden["POST /register"]
    assert ok.status_code == want["status"]
    assert ok.text == want["body"].replace("{{id:1}}", client_id)
    for res, key in (
        (outside, "POST /register (redirect outside the allowlist)"),
        (not_json, "POST /register (not JSON)"),
    ):
        assert (res.status_code, res.text) == (
            golden[key]["status"],
            golden[key]["body"],
        )
    assert (
        real_db.scalar(
            "select client_name from public.registered_clients where id = %s",
            (client_id,),
        )
        == "Parity Agent"
    )


async def test_the_discovery_issuer_follows_public_origin_over_forwarded_headers(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    app = auth_app(real_db, PUBLIC_ORIGIN="https://food.example/")
    async with served(app, real_db) as client:
        res = await client.get(
            "/.well-known/oauth-authorization-server",
            headers={"x-forwarded-host": "evil.example", "x-forwarded-proto": "http"},
        )
    assert res.json()["issuer"] == "https://food.example"
    assert res.json()["token_endpoint"] == "https://food.example/token"


# --- the OAuth round trip


async def authorize(client: httpx.AsyncClient, **overrides: str) -> httpx.Response:
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": CLAUDE,
        "state": "st-1",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        **overrides,
    }
    return await client.get("/authorize", params=params)


async def test_a_full_code_pkce_and_refresh_round_trip(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        registered = await client.post("/register", json={"redirect_uris": [CLAUDE]})
        client_id = registered.json()["client_id"]

        start = await authorize(client, client_id=client_id)
        assert start.status_code == 302
        location = urlsplit(start.headers["location"])
        assert location.path == "/login"
        ls = parse_qs(location.query)["ls"][0]

        page = await client.get(f"/auth/login-sessions/{ls}")
        assert page.json() == {
            "purpose": "oauth",
            "client_name": None,
            "redirect_host": "claude.ai",
            "redirect_uri": CLAUDE,
            "next": None,
            "signup_policy": "closed",
        }

        approved = await client.post(
            "/approve",
            headers=FORM,
            content=f"session_id={ls}&email=member%40example.invalid&password={PASSWORD.replace(' ', '+')}",
        )
        assert approved.status_code == 303
        back = urlsplit(approved.headers["location"])
        assert f"{back.scheme}://{back.netloc}{back.path}" == CLAUDE
        query = parse_qs(back.query)
        assert query["state"] == ["st-1"]
        code = query["code"][0]

        token = await client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": CLAUDE,
                "client_id": client_id,
                "code_verifier": VERIFIER,
            },
        )
        assert token.status_code == 200
        pair = token.json()
        assert pair["token_type"] == "Bearer"
        assert pair["expires_in"] == 60 * 60

        # the code is spent
        again = await client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": CLAUDE,
                "code_verifier": VERIFIER,
            },
        )
        assert (again.status_code, again.json()) == (400, {"error": "invalid_grant"})

        refreshed = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": pair["refresh_token"],
                "client_id": client_id,
            },
        )
        assert refreshed.status_code == 200
        new_pair = refreshed.json()
        assert new_pair["access_token"] != pair["access_token"]
        reused = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": pair["refresh_token"],
            },
        )
        assert (reused.status_code, reused.json()) == (400, {"error": "invalid_grant"})

    # The refresh ended the access token issued beside the refresh token it spent.
    rows = real_db.rows(
        "select token, user_id::text, client_id from public.oauth_tokens "
        "order by created_at"
    )
    assert rows == [(token_hash(new_pair["access_token"]), MEMBER_ID, client_id)]
    assert await oauth.lookup_oauth_token(pair["access_token"]) is None
    assert await oauth.lookup_oauth_token(new_pair["access_token"]) is not None
    # Only hashes are stored; the access token lives an hour, the refresh token 30 days.
    [(refresh, access, refresh_left, access_left)] = real_db.rows(
        "select r.token, r.access_token, "
        "extract(epoch from r.expires_at - now())::int, "
        "extract(epoch from t.expires_at - now())::int "
        "from public.refresh_tokens r join public.oauth_tokens t "
        "on t.token = r.access_token"
    )
    assert refresh == token_hash(new_pair["refresh_token"])
    assert access == token_hash(new_pair["access_token"])
    assert 29 * 86400 < refresh_left <= 30 * 86400
    assert 3500 < access_left <= 3600
    # The refresh keeps when the app first connected.
    [(same_start,)] = real_db.rows(
        "select r.created_at < t.created_at from public.refresh_tokens r "
        "join public.oauth_tokens t on t.token = r.access_token"
    )
    assert same_start


async def test_a_callback_that_has_code_and_state_gets_them_replaced(
    real_db: RealDb, app: Any
) -> None:
    # TS sets them with URLSearchParams.set: the first one takes the value in place,
    # later copies go, and every other parameter stays where it was.
    callback = "http://127.0.0.1:9999/cb?code=evil&state=evil&x=a+b&code=again"
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        registered = await client.post("/register", json={"redirect_uris": [callback]})
        client_id = registered.json()["client_id"]
        start = await authorize(client, client_id=client_id, redirect_uri=callback)
        ls = parse_qs(urlsplit(start.headers["location"]).query)["ls"][0]
        approved = await client.post(
            "/approve",
            data={
                "session_id": ls,
                "email": "member@example.invalid",
                "password": PASSWORD,
            },
        )
    assert approved.status_code == 303
    code = real_db.scalar("select code from public.auth_codes")
    assert (
        approved.headers["location"]
        == f"http://127.0.0.1:9999/cb?code={code}&state=st-1&x=a+b"
    )


async def test_a_wrong_verifier_spends_the_code_and_issues_nothing(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        ls = parse_qs(urlsplit((await authorize(client)).headers["location"]).query)[
            "ls"
        ][0]
        approved = await client.post(
            "/approve",
            data={
                "session_id": ls,
                "email": "member@example.invalid",
                "password": PASSWORD,
            },
        )
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        wrong = await client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": CLAUDE,
                "code_verifier": "w" * 64,
            },
        )
        assert (wrong.status_code, wrong.json()) == (400, {"error": "invalid_grant"})
    assert real_db.scalar("select count(*) from public.oauth_tokens") == 0
    assert real_db.scalar("select count(*) from public.auth_codes") == 0


async def test_the_deploy_wide_client_records_no_client_on_its_tokens(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        ls = parse_qs(urlsplit((await authorize(client)).headers["location"]).query)[
            "ls"
        ][0]
        approved = await client.post(
            "/approve",
            data={
                "session_id": ls,
                "email": "member@example.invalid",
                "password": PASSWORD,
            },
        )
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        token = await client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": CLAUDE,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "code_verifier": VERIFIER,
            },
        )
        assert token.status_code == 200
    assert real_db.scalar("select client_id from public.oauth_tokens") is None


async def test_a_non_ascii_callback_is_percent_encoded_as_ts_spells_it(
    real_db: RealDb, app: Any
) -> None:
    # TS: new URL("http://localhost:9/漢") plus searchParams.set gives
    # http://localhost:9/%E6%BC%A2?code=...&state=s (bun 1.4.4).
    callback = "http://localhost:9/漢"
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        registered = await client.post("/register", json={"redirect_uris": [callback]})
        client_id = registered.json()["client_id"]
        start = await authorize(
            client, client_id=client_id, redirect_uri=callback, state="s"
        )
        ls = parse_qs(urlsplit(start.headers["location"]).query)["ls"][0]
        signed_in = await client.post(
            "/auth/login",
            data={
                "session_id": ls,
                "email": "member@example.invalid",
                "password": PASSWORD,
            },
        )
    code = real_db.scalar("select code from public.auth_codes")
    assert signed_in.status_code == 303
    assert signed_in.headers["location"] == (
        f"http://localhost:9/%E6%BC%A2?code={code}&state=s"
    )


# --- the token endpoint's rules, one test each


async def mint_code(
    client: httpx.AsyncClient, redirect_uri: str = CLAUDE
) -> tuple[str, str]:
    """A registered client and a code issued to it for the member."""
    registered = await client.post("/register", json={"redirect_uris": [redirect_uri]})
    client_id = registered.json()["client_id"]
    start = await authorize(client, client_id=client_id, redirect_uri=redirect_uri)
    ls = parse_qs(urlsplit(start.headers["location"]).query)["ls"][0]
    approved = await client.post(
        "/approve",
        data={
            "session_id": ls,
            "email": "member@example.invalid",
            "password": PASSWORD,
        },
    )
    return client_id, parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]


def redeem(code: str, client_id: str, redirect_uri: str = CLAUDE) -> dict[str, str]:
    return {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": VERIFIER,
    }


async def mint_pair(client: httpx.AsyncClient) -> tuple[str, dict[str, Any]]:
    client_id, code = await mint_code(client)
    token = await client.post("/token", data=redeem(code, client_id))
    assert token.status_code == 200
    return client_id, token.json()


INVALID_GRANT = (400, {"error": "invalid_grant"})


async def test_a_code_redeemed_with_another_redirect_uri_is_refused(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        client_id, code = await mint_code(client)
        res = await client.post(
            "/token",
            data=redeem(code, client_id, "https://claude.com/api/mcp/auth_callback"),
        )
    assert (res.status_code, res.json()) == INVALID_GRANT
    assert real_db.scalar("select count(*) from public.oauth_tokens") == 0


async def test_a_code_redeemed_by_another_client_is_refused(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        _, code = await mint_code(client)
        other = await client.post("/register", json={"redirect_uris": [CLAUDE]})
        res = await client.post("/token", data=redeem(code, other.json()["client_id"]))
    assert (res.status_code, res.json()) == INVALID_GRANT
    assert real_db.scalar("select count(*) from public.oauth_tokens") == 0


async def test_a_refresh_by_another_client_is_refused(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        _, pair = await mint_pair(client)
        other = await client.post("/register", json={"redirect_uris": [CLAUDE]})
        res = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": pair["refresh_token"],
                "client_id": other.json()["client_id"],
            },
        )
    assert (res.status_code, res.json()) == INVALID_GRANT
    assert real_db.scalar("select count(*) from public.oauth_tokens") == 1


async def test_token_reads_its_body_as_hono_does(real_db: RealDb, app: Any) -> None:
    # Hono lowercases the media type, and a client_id sent as a file part is not a
    # credential (TS answers 401 invalid_client).
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        client_id, code = await mint_code(client)
        redeemed = await client.post(
            "/token",
            content=urlencode(redeem(code, client_id)),
            headers={
                "content-type": " Application/X-WWW-Form-Urlencoded ; charset=UTF-8"
            },
        )
        refreshed = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": redeemed.json().get("refresh_token", "-"),
            },
            files={"client_id": ("id.txt", client_id.encode())},
        )
    assert redeemed.status_code == 200, redeemed.text
    assert (refreshed.status_code, refreshed.json()) == (
        401,
        {"error": "invalid_client"},
    )


async def test_authorize_reads_the_first_of_a_repeated_parameter_as_hono_does(
    real_db: RealDb, app: Any
) -> None:
    async with served(app, real_db) as client:
        res = await client.get(
            "/authorize",
            params=[
                ("response_type", "code"),
                ("response_type", "token"),
                ("client_id", CLIENT_ID),
                ("client_id", "nobody"),
                ("redirect_uri", CLAUDE),
                ("redirect_uri", "https://evil.example/cb"),
                ("state", "st-1"),
                ("state", ""),
                ("code_challenge", CHALLENGE),
                ("code_challenge", "short"),
                ("code_challenge_method", "S256"),
                ("code_challenge_method", "plain"),
            ],
        )
    assert res.status_code == 302, res.text
    ls = parse_qs(urlsplit(res.headers["location"]).query)["ls"][0]
    assert (
        real_db.scalar(
            "select (payload->>'redirectUri') || ' ' || (payload->>'state') "
            "|| ' ' || (payload->>'codeChallenge') "
            "from public.oauth_login_sessions where id = %s",
            (ls,),
        )
        == f"{CLAUDE} st-1 {CHALLENGE}"
    )


async def test_an_expired_code_is_refused(real_db: RealDb, app: Any) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        client_id, code = await mint_code(client)
        real_db.execute(
            "update public.auth_codes set expires_at = now() - interval '1 second'"
        )
        res = await client.post("/token", data=redeem(code, client_id))
    assert (res.status_code, res.json()) == INVALID_GRANT
    assert real_db.scalar("select count(*) from public.oauth_tokens") == 0


async def test_an_expired_refresh_token_is_refused(real_db: RealDb, app: Any) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        client_id, pair = await mint_pair(client)
        real_db.execute(
            "update public.refresh_tokens set expires_at = now() - interval '1 second'"
        )
        res = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": pair["refresh_token"],
                "client_id": client_id,
            },
        )
    assert (res.status_code, res.json()) == INVALID_GRANT
    assert real_db.scalar("select count(*) from public.oauth_tokens") == 1


async def test_a_redeem_and_a_refresh_wait_for_the_members_token_lock(
    real_db: RealDb, app: Any
) -> None:
    # Whoever holds oauth-tokens:<user id> (a Disconnect, another redeem or refresh)
    # finishes before a mint for that member starts, so no live pair is left behind.
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        client_id, pair = await mint_pair(client)
        _, code = await mint_code(client)
        code_client = real_db.scalar("select client_id from public.auth_codes")
        async with await psycopg.AsyncConnection.connect(
            real_db.owner_url, autocommit=True
        ) as holder:
            await holder.execute(
                "select pg_advisory_lock(hashtextextended(%s::text, 0))",
                (f"oauth-tokens:{MEMBER_ID}",),
            )
            refresh = asyncio.ensure_future(
                client.post(
                    "/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": pair["refresh_token"],
                        "client_id": client_id,
                    },
                )
            )
            redeemed = asyncio.ensure_future(
                client.post("/token", data=redeem(code, code_client))
            )
            done, _ = await asyncio.wait({refresh, redeemed}, timeout=1.0)
            assert not done, "a mint went ahead while the member's lock was held"
            await holder.execute(
                "select pg_advisory_unlock(hashtextextended(%s::text, 0))",
                (f"oauth-tokens:{MEMBER_ID}",),
            )
            answers = await asyncio.gather(refresh, redeemed)
    assert [a.status_code for a in answers] == [200, 200]


@pytest.mark.parametrize(
    ("overrides", "status", "body"),
    [
        ({"response_type": "token"}, 400, {"error": "unsupported_response_type"}),
        (
            {"state": ""},
            400,
            {
                "error": "invalid_request",
                "error_description": "client_id, redirect_uri, and state are required",
            },
        ),
        ({"client_id": "nobody"}, 400, {"error": "invalid_client"}),
        (
            {"redirect_uri": "https://evil.example/cb"},
            400,
            {
                "error": "invalid_request",
                "error_description": "redirect_uri is not allowed",
            },
        ),
        (
            {"code_challenge": ""},
            400,
            {
                "error": "invalid_request",
                "error_description": "code_challenge is required",
            },
        ),
        (
            {"code_challenge_method": "plain"},
            400,
            {
                "error": "invalid_request",
                "error_description": "code_challenge_method must be S256",
            },
        ),
        ({"code_challenge": "short"}, 400, {"error": "invalid_request"}),
        # JS's /^...$/ refuses a final newline; so must the api.
        ({"code_challenge": CHALLENGE + "\n"}, 400, {"error": "invalid_request"}),
    ],
)
async def test_authorize_refuses_as_today(
    real_db: RealDb,
    app: Any,
    overrides: dict[str, str],
    status: int,
    body: dict[str, str],
) -> None:
    async with served(app, real_db) as client:
        res = await authorize(client, **overrides)
    assert (res.status_code, res.json()) == (status, body)


# Every spelling is checked against the rule itself in test_oauth.py; here, that
# /register and /authorize both apply it, to a plain spelling and to one whose dots
# are percent-encoded (the query string is decoded before the check).
@pytest.mark.parametrize(
    "uri", [ESCAPING_CHATGPT_CALLBACKS[0], ESCAPING_CHATGPT_CALLBACKS[1]]
)
async def test_a_chatgpt_callback_that_resolves_out_of_its_prefix_is_refused_as_ts_does(
    real_db: RealDb, app: Any, uri: str
) -> None:
    # TS answers both with 400: the code must never go to the resolved path.
    async with served(app, real_db) as client:
        registered = await client.post("/register", json={"redirect_uris": [uri]})
        started = await authorize(client, redirect_uri=uri)
    assert (registered.status_code, registered.json()) == (
        400,
        {"error": "invalid_redirect_uri"},
    )
    assert (started.status_code, started.json()) == (
        400,
        {
            "error": "invalid_request",
            "error_description": "redirect_uri is not allowed",
        },
    )


CONNECTOR = "https://chatgpt.com/connector/oauth/x123"


async def test_an_unlisted_chatgpt_connector_callback_is_refused(
    real_db: RealDb, app: Any
) -> None:
    # Anyone can make a ChatGPT connector; only the owner's listed ones may register.
    async with served(app, real_db) as client:
        registered = await client.post("/register", json={"redirect_uris": [CONNECTOR]})
        started = await authorize(client, redirect_uri=CONNECTOR)
    assert (registered.status_code, registered.json()) == (
        400,
        {"error": "invalid_redirect_uri"},
    )
    assert started.status_code == 400


async def test_a_listed_chatgpt_connector_callback_is_shown_whole_on_the_sign_in_page(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    app = auth_app(real_db, ALLOWED_REDIRECT_URIS=CONNECTOR)
    async with served(app, real_db) as client:
        registered = await client.post(
            "/register",
            json={"client_name": "ChatGPT", "redirect_uris": [CONNECTOR]},
        )
        assert registered.status_code == 200
        start = await authorize(
            client,
            client_id=registered.json()["client_id"],
            redirect_uri=CONNECTOR,
        )
        ls = parse_qs(urlsplit(start.headers["location"]).query)["ls"][0]
        page = (await client.get(f"/auth/login-sessions/{ls}")).json()
    assert (page["client_name"], page["redirect_host"], page["redirect_uri"]) == (
        "ChatGPT",
        "chatgpt.com",
        CONNECTOR,
    )


async def test_the_sign_in_page_names_the_host_the_code_will_go_to(
    real_db: RealDb, app: Any
) -> None:
    # TS shows new URL(redirectUri).hostname: the parse the code is sent to.
    hosts: list[str | None] = []
    async with served(app, real_db) as client:
        for uri in ("http:LOCALHOST:9/cb", "http://127.1:9/cb", "http://[0:0::1]/cb"):
            start = await authorize(client, redirect_uri=uri)
            ls = parse_qs(urlsplit(start.headers["location"]).query)["ls"][0]
            page = await client.get(f"/auth/login-sessions/{ls}")
            hosts.append(page.json()["redirect_host"])
    assert hosts == ["localhost", "127.0.0.1", "[::1]"]


@pytest.mark.parametrize(
    ("data", "status", "body"),
    [
        ({"grant_type": "password"}, 400, {"error": "unsupported_grant_type"}),
        ({"grant_type": "authorization_code"}, 400, {"error": "invalid_request"}),
        (
            {"grant_type": "authorization_code", "code": "x" * 600},
            400,
            {"error": "invalid_grant"},
        ),
        (
            {"grant_type": "authorization_code", "code": "c", "client_id": "nobody"},
            401,
            {"error": "invalid_client"},
        ),
        (
            {
                "grant_type": "authorization_code",
                "code": "c",
                "client_id": CLIENT_ID,
                "client_secret": "wrong",
            },
            401,
            {"error": "invalid_client"},
        ),
        ({"grant_type": "refresh_token"}, 400, {"error": "invalid_request"}),
        (
            {"grant_type": "refresh_token", "refresh_token": "unknown"},
            400,
            {"error": "invalid_grant"},
        ),
    ],
)
async def test_token_refuses_as_today(
    real_db: RealDb, app: Any, data: dict[str, str], status: int, body: dict[str, str]
) -> None:
    async with served(app, real_db) as client:
        res = await client.post("/token", data=data)
    assert (res.status_code, res.json()) == (status, body)


async def test_register_and_token_answer_odd_bodies_as_today(
    real_db: RealDb, app: Any
) -> None:
    # TS reads /register's JSON and then its redirect_uris, so any JSON that is not
    # an object has none; it reads /token with parseBody, which ignores a JSON body.
    async with served(app, real_db) as client:
        for body in ([], [CLAUDE], "x", 1, True):
            res = await client.post("/register", json=body)
            assert (res.status_code, res.json()) == (
                400,
                {"error": "invalid_redirect_uri"},
            ), body
        token = await client.post(
            "/token", json={"grant_type": "refresh_token", "refresh_token": "x"}
        )
    assert (token.status_code, token.json()) == (
        400,
        {"error": "unsupported_grant_type"},
    )


async def test_register_stores_a_lone_surrogate_as_ts_does_and_never_falls_back(
    real_db: RealDb, app: Any
) -> None:
    # Bun.sql writes a lone surrogate as U+FFFD, so TS registers a row; only a NUL,
    # which Postgres text cannot hold, falls back to the deploy-wide id (both sides).
    as_json = {"content-type": "application/json"}
    cb = "http://localhost:9/cb"

    async def register(name: str, uris: list[str]) -> httpx.Response:
        body = json.dumps({"redirect_uris": uris, "client_name": name})
        return await client.post("/register", content=body, headers=as_json)

    async with served(app, real_db) as client:
        named = await register("\ud800", [cb])
        odd_uri = await register("ok", ["http://localhost:9/\ud800"])
        nul = await register("a\x00b", [cb])
    for res in (named, odd_uri):
        assert res.status_code == 200, res.text
        assert res.json()["client_id"] != CLIENT_ID
    # The callback is echoed as JSON.stringify spells it: the surrogate escaped.
    assert '"redirect_uris":["http://localhost:9/\\ud800"]' in odd_uri.text
    assert (nul.status_code, nul.json()["client_id"]) == (200, CLIENT_ID)
    rows = real_db.rows(
        "select client_name, redirect_uris from public.registered_clients"
    )
    assert sorted(rows) == [
        ("ok", ["http://localhost:9/\ufffd"]),
        ("\ufffd", [cb]),
    ]


async def test_the_root_oauth_routes_answer_and_none_redirects(
    real_db: RealDb, app: Any
) -> None:
    async with served(app, real_db) as client:
        for method, path in (
            ("POST", "/register"),
            ("GET", "/authorize"),
            ("POST", "/token"),
            ("POST", "/approve"),
        ):
            res = await client.request(method, path)
            assert res.status_code in (303, 400), (path, res.status_code)


# --- sign-in pages: the form-post contract and login sessions


async def test_a_wrong_password_form_post_goes_back_to_the_login_page(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        ls = (await client.post("/auth/login-sessions", json={})).json()["id"]
        res = await client.post(
            "/approve",
            data={
                "session_id": ls,
                "email": "member@example.invalid",
                "password": "nope",
            },
        )
        assert res.status_code == 303
        assert res.headers["location"] == f"/login?ls={ls}&error=invalid_credentials"
        assert "set-cookie" not in res.headers
        # the login session is still there for the next try
        assert (await client.get(f"/auth/login-sessions/{ls}")).status_code == 200


async def test_a_json_caller_gets_problem_json_not_a_redirect(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        res = await client.post(
            "/auth/login",
            json={"email": "member@example.invalid", "password": "nope"},
        )
    assert res.status_code == 401
    assert res.headers["content-type"] == "application/problem+json"
    assert res.json()["code"] == "invalid_credentials"
    assert res.json()["detail"] == "Wrong email, username or password."


async def test_text_postgres_or_argon2_cannot_take_is_a_refusal_not_a_crash(
    real_db: RealDb,
) -> None:
    # A JSON body can carry a NUL or a lone surrogate. A lone surrogate in a password
    # cannot be hashed, and neither fits Postgres text in an email: each is a 4xx.
    # (A NUL in a password hashes fine, in Bun too.)
    seed_household(real_db)
    app = auth_app(real_db, FOODABLE_SIGNUP_POLICY="open")
    await set_password(real_db, MEMBER_ID)  # an argon2id hash

    def post(path: str, email: str, password: str) -> Any:
        return client.post(
            path,
            # json.dumps escapes a lone surrogate; httpx's json= cannot.
            content=json.dumps({"email": email, "password": password}),
            headers={"content-type": "application/json"},
        )

    async with served(app, real_db) as client:
        responses = [
            await post("/auth/login", "member@example.invalid", "long-enough\ud800"),
            await post("/auth/signup", "s1@example.com", "long-enough-pass\ud800"),
        ]
        for bad in ("\x00", "\ud800"):
            responses.append(
                await post("/auth/login", f"member{bad}@example.invalid", PASSWORD)
            )
            responses.append(
                await post("/auth/signup", f"s{bad}1@example.com", PASSWORD)
            )
    answers = [(r.status_code, r.json().get("code", r.text)) for r in responses]
    assert answers == [
        (401, "invalid_credentials"),
        (422, "weak_password"),
        (401, "invalid_credentials"),
        (422, "invalid_email"),
        (401, "invalid_credentials"),
        (422, "invalid_email"),
    ]
    assert (
        real_db.scalar("select count(*) from public.users where email like 's%'") == 0
    )


async def test_a_site_sign_in_returns_to_its_share_path_with_a_session(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        created = await client.post(
            "/auth/login-sessions", json={"next": "/share?url=https%3A%2F%2Fx.test"}
        )
        assert created.status_code == 201
        ls = created.json()["id"]
        view = await client.get(f"/auth/login-sessions/{ls}")
        assert view.json() == {
            "purpose": "site",
            "client_name": None,
            "redirect_host": None,
            "redirect_uri": None,
            "next": "/share?url=https%3A%2F%2Fx.test",
            "signup_policy": "closed",
        }
        res = await client.post(
            "/approve",
            data={
                "session_id": ls,
                "email": "MEMBER@example.invalid",
                "password": PASSWORD,
            },
        )
        assert res.status_code == 303
        assert res.headers["location"] == "/share?url=https%3A%2F%2Fx.test"
        cookie = res.headers["set-cookie"]
        assert cookie.startswith("nm_session=")
        assert "HttpOnly" in cookie
        assert "SameSite=Lax" in cookie
        assert "Path=/" in cookie
        # the session is spent
        assert (await client.get(f"/auth/login-sessions/{ls}")).status_code == 404
    assert real_db.scalar("select count(*) from public.site_sessions") == 1


async def test_a_non_ascii_share_path_is_percent_encoded_into_location(
    real_db: RealDb, app: Any
) -> None:
    # TS returns url.pathname + url.search, which WHATWG URL percent-encodes; a raw
    # non-ASCII Location cannot be sent at all, so the sign-in would end in a 500
    # after its session row was written.
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        res = await client.post(
            "/auth/login",
            data={
                "email": "member@example.invalid",
                "password": PASSWORD,
                "next": "/share?t=漢字 \"<'>&u=%E2%9C%93",
            },
        )
    assert res.status_code == 303
    assert (
        res.headers["location"]
        == "/share?t=%E6%BC%A2%E5%AD%97%20%22%3C%27%3E&u=%E2%9C%93"
    )
    assert res.headers["set-cookie"].startswith("nm_session=")
    assert real_db.scalar("select count(*) from public.site_sessions") == 1


@pytest.mark.parametrize("policy", ["invite", "open"])
async def test_signup_answers_an_existing_email_as_a_wrong_password(
    real_db: RealDb, policy: str
) -> None:
    # TS's one sign-in form tells an existing login "invalid credentials" whatever
    # the invite field holds; /auth/signup must not say "already registered", or one
    # invite code probes any number of emails.
    seed_household(real_db)
    app = auth_app(real_db, FOODABLE_SIGNUP_POLICY=policy)
    await set_password(real_db, MEMBER_ID)
    code = "INV-123"
    real_db.execute(
        "insert into public.household_invites (household_id, code_hash, expires_at) "
        "values (%s, %s, now() + interval '7 days')",
        (HOUSEHOLD_ID, hashlib.sha256(code.encode()).hexdigest()),
    )
    async with served(app, real_db) as client:
        wrong = await client.post(
            "/auth/login",
            json={"email": "member@example.invalid", "password": "not-the-password"},
        )
        res = await client.post(
            "/auth/signup",
            json={
                "email": "MEMBER@example.invalid",
                "password": "long-enough-pass",
                "invite_code": code,
            },
        )
    assert res.status_code == wrong.status_code == 401
    assert res.headers["content-type"] == "application/problem+json"
    assert (res.json()["code"], res.json()["detail"]) == (
        wrong.json()["code"],
        wrong.json()["detail"],
    )
    assert "set-cookie" not in res.headers
    assert real_db.scalar(
        "select used_at is null and used_by is null from public.household_invites"
    )
    assert real_db.scalar("select count(*) from public.site_sessions") == 0


async def test_a_login_session_never_returns_off_site(
    real_db: RealDb, app: Any
) -> None:
    async with served(app, real_db) as client:
        for nxt in (
            "https://evil.example/",
            "//evil.example",
            "/settings",
            "/share/../x",
        ):
            ls = (await client.post("/auth/login-sessions", json={"next": nxt})).json()[
                "id"
            ]
            assert (await client.get(f"/auth/login-sessions/{ls}")).json()[
                "next"
            ] == "/"


async def test_an_expired_login_session_goes_to_a_fresh_login(
    real_db: RealDb, app: Any
) -> None:
    async with served(app, real_db) as client:
        res = await client.post(
            "/approve",
            data={
                "session_id": "gone",
                "email": "member@example.invalid",
                "password": "x",
            },
        )
    assert res.status_code == 303
    assert res.headers["location"] == "/login?error=login_session_expired"


async def test_site_login_sessions_are_capped_and_the_oldest_evicted(
    real_db: RealDb, app: Any
) -> None:
    from foodable_api.core.auth.login_sessions import (
        put_site_login_session,
    )

    real_db.execute(
        "insert into public.oauth_login_sessions (id, payload, expires_at) "
        "select 'site-' || n, jsonb_build_object('purpose', 'site', 'state', 'site', "
        "'redirectUri', '/', 'clientId', 'x'), now() + make_interval(secs => n) "
        "from generate_series(1, 1000) n"
    )
    await put_login_session(
        "agent", LoginSession("s", CLAUDE, CLIENT_ID, "mcp", CHALLENGE), ttl_seconds=1
    )
    await put_site_login_session("newest", LoginSession("site", "/", CLIENT_ID, "site"))
    live_site = real_db.scalar(
        "select count(*) from public.oauth_login_sessions "
        "where payload->>'purpose' = 'site'"
    )
    assert live_site == 1000
    assert (
        real_db.scalar(
            "select count(*) from public.oauth_login_sessions where id = 'site-1'"
        )
        == 0
    )
    # an agent's authorization is never evicted
    assert (
        real_db.scalar(
            "select count(*) from public.oauth_login_sessions where id = 'agent'"
        )
        == 1
    )


async def test_creating_a_login_session_takes_lock_7314002(
    real_db: RealDb, app: Any
) -> None:
    import asyncio

    import psycopg

    from foodable_api.core.auth.login_sessions import (
        put_site_login_session,
    )

    holder = await psycopg.AsyncConnection.connect(real_db.owner_url)
    try:
        await holder.execute("begin")
        await holder.execute("select pg_advisory_xact_lock(7314002)")
        pending = asyncio.ensure_future(
            put_site_login_session("waits", LoginSession("site", "/", "x", "site"))
        )
        await asyncio.sleep(0.5)
        assert not pending.done()
        await holder.execute("commit")
        await asyncio.wait_for(pending, 10)
    finally:
        await holder.close()


async def test_sign_in_is_rate_limited_per_ip(real_db: RealDb, app: Any) -> None:
    app.state.rate_limiter = RateLimiter(lambda: 1_800_000_000_000)
    async with served(app, real_db) as client:
        for _ in range(AUTH_LIMIT_PER_WINDOW):
            spent = await client.post("/token", data={"grant_type": "x"})
            assert spent.status_code == 400
        token = await client.post("/token", data={"grant_type": "x"})
        assert token.status_code == 429
        assert token.json()["error"] == "rate_limited"
        assert token.headers["retry-after"] == "60"
        form = await client.post(
            "/approve", data={"session_id": "s", "email": "a@b.c", "password": "p"}
        )
        assert form.status_code == 303
        assert form.headers["location"] == "/login?ls=s&error=rate_limited"
        # discovery is never limited
        assert (
            await client.get("/.well-known/oauth-authorization-server")
        ).status_code == 200


async def test_signed_out_page_views_never_spend_sign_in_attempts(
    real_db: RealDb, app: Any
) -> None:
    """35 signed-out page views from one address each get a login
    session, and a sign-in after them still costs one hit of its own bucket, as on
    the Bun app, whose ``beginSiteLogin`` had no limiter."""
    app.state.rate_limiter = RateLimiter(lambda: 1_800_000_000_000)
    async with served(app, real_db) as client:
        for _ in range(35):
            page = await client.post("/auth/login-sessions", json={})
            assert page.status_code == 201
        for _ in range(AUTH_LIMIT_PER_WINDOW):
            spent = await client.post("/token", data={"grant_type": "x"})
            assert spent.status_code == 400
        assert (await client.post("/token", data={"grant_type": "x"})).status_code == (
            429
        )
        # The sign-in bucket is spent; the page still draws.
        assert (await client.post("/auth/login-sessions", json={})).status_code == 201


async def test_signed_out_page_views_are_limited_per_ip_and_stay_capped(
    real_db: RealDb, app: Any
) -> None:
    """Signed-out page views from one address draw a working sign-in page up to
    ``LOGIN_PAGE_LIMIT_PER_WINDOW`` a minute, then a 429 the web shows as the
    rate-limited message. The rows stay bounded: at most
    ``MAX_SITE_LOGIN_SESSIONS`` live site rows, the oldest dropped first, each one
    living ten minutes. A sign-in from the last page still works."""
    from foodable_api.core.auth.login_sessions import MAX_SITE_LOGIN_SESSIONS

    await set_password(real_db, MEMBER_ID)
    real_db.execute(
        "insert into public.oauth_login_sessions (id, payload, expires_at) "
        "select 'site-' || n, jsonb_build_object('purpose', 'site', 'state', 'site', "
        "'redirectUri', '/', 'clientId', 'x'), "
        "now() + make_interval(secs => 60 + n / 2.0) "
        "from generate_series(1, %s) n",
        (MAX_SITE_LOGIN_SESSIONS,),
    )
    app.state.rate_limiter = RateLimiter(lambda: 1_800_000_000_000)
    async with served(app, real_db) as client:
        drawn: list[str] = []
        for n in range(LOGIN_PAGE_LIMIT_PER_WINDOW):
            page = await client.post("/auth/login-sessions", json={})
            assert page.status_code == 201
            assert page.headers["x-ratelimit-limit"] == str(LOGIN_PAGE_LIMIT_PER_WINDOW)
            assert page.headers["x-ratelimit-remaining"] == str(
                LOGIN_PAGE_LIMIT_PER_WINDOW - n - 1
            )
            drawn.append(page.json()["id"])
        assert all(drawn)
        for _ in range(5):
            refused = await client.post("/auth/login-sessions", json={})
            assert refused.status_code == 429
            assert refused.headers["content-type"] == "application/problem+json"
            assert refused.json()["code"] == "rate_limited"
            assert refused.headers["retry-after"] == "60"
        live_site = real_db.scalar(
            "select count(*) from public.oauth_login_sessions "
            "where payload->>'purpose' = 'site' and expires_at > now()"
        )
        assert live_site == MAX_SITE_LOGIN_SESSIONS
        # the oldest went first, and only one per page actually drawn
        kept = {
            row[0] for row in real_db.rows("select id from public.oauth_login_sessions")
        }
        limit = LOGIN_PAGE_LIMIT_PER_WINDOW
        assert not {f"site-{n}" for n in range(1, limit + 1)} & kept
        assert f"site-{limit + 1}" in kept
        assert set(drawn) <= kept
        lives = real_db.scalar(
            "select round(extract(epoch from expires_at - now())) "
            "from public.oauth_login_sessions where id = %s",
            (drawn[-1],),
        )
        assert 590 <= lives <= 600
        res = await client.post(
            "/approve",
            data={
                "session_id": drawn[-1],
                "email": "member@example.invalid",
                "password": PASSWORD,
            },
        )
        assert res.status_code == 303
        assert res.headers["set-cookie"].startswith("nm_session=")


async def test_a_flood_from_one_address_cannot_evict_another_addresss_sign_in(
    real_db: RealDb, app: Any
) -> None:
    """A member's pending sign-in, with the site-session table one page-view
    budget short of full, survives a flood of login sessions from another address:
    the flood is refused past its limit, so it never pushes the member's row out."""
    from foodable_api.core.auth.login_sessions import MAX_SITE_LOGIN_SESSIONS

    await set_password(real_db, MEMBER_ID)
    app.state.rate_limiter = RateLimiter(lambda: 1_800_000_000_000)
    member = {"x-foodable-client-ip": "198.51.100.7"}
    flood = {"x-foodable-client-ip": "203.0.113.9"}
    async with served(app, real_db) as client:
        made = await client.post("/auth/login-sessions", json={}, headers=member)
        assert made.status_code == 201
        ls = made.json()["id"]
        # every other live site row is newer than the member's
        real_db.execute(
            "insert into public.oauth_login_sessions (id, payload, expires_at) "
            "select 'site-' || n, jsonb_build_object('purpose', 'site', "
            "'state', 'site', 'redirectUri', '/', 'clientId', 'x'), "
            "now() + interval '10 minutes' + make_interval(secs => n) "
            "from generate_series(1, %s) n",
            (MAX_SITE_LOGIN_SESSIONS - LOGIN_PAGE_LIMIT_PER_WINDOW - 1,),
        )
        statuses = [
            (
                await client.post("/auth/login-sessions", json={}, headers=flood)
            ).status_code
            for _ in range(LOGIN_PAGE_LIMIT_PER_WINDOW + 20)
        ]
        assert statuses == [201] * LOGIN_PAGE_LIMIT_PER_WINDOW + [429] * 20
        assert (await client.get(f"/auth/login-sessions/{ls}")).status_code == 200
        res = await client.post(
            "/approve",
            data={
                "session_id": ls,
                "email": "member@example.invalid",
                "password": PASSWORD,
            },
            headers=member,
        )
        assert res.status_code == 303
        assert res.headers["set-cookie"].startswith("nm_session=")
        # the member's own address was never limited by the flood
        assert (
            await client.post("/auth/login-sessions", json={}, headers=member)
        ).status_code == 201


async def test_the_module_docstring_names_exactly_the_rate_limited_routes(
    real_db: RealDb, app: Any
) -> None:
    from foodable_api.core.auth import routes

    doc = routes.__doc__ or ""
    named = doc[doc.index("Limited per IP") : doc.index("Not limited")]
    documented = set(re.findall(r"``(GET|POST) (/[^`]+)``", named))
    app.state.rate_limiter = RateLimiter(lambda: 1_800_000_000_000)
    form = {"session_id": "s", "email": "a", "password": "p"}
    login = {"email": "a", "password": "p"}
    # (method, path, json body, form body)
    probes: list[tuple[str, str, Any, dict[str, str] | None]] = [
        ("POST", "/register", {"redirect_uris": [CLAUDE]}, None),
        ("GET", "/authorize", None, None),
        ("POST", "/token", None, {"grant_type": "x"}),
        ("POST", "/approve", None, form),
        ("POST", "/auth/login", login, None),
        ("POST", "/auth/signup", login, None),
        ("POST", "/auth/login-sessions", {}, None),
        ("GET", "/auth/login-sessions/{session_id}", None, None),
        ("POST", "/auth/logout", None, None),
        ("GET", "/.well-known/oauth-authorization-server", None, None),
    ]
    async with served(app, real_db) as client:
        for _ in range(AUTH_LIMIT_PER_WINDOW):
            await client.post("/token", data={"grant_type": "x"})
        for _ in range(LOGIN_PAGE_LIMIT_PER_WINDOW):
            await client.post("/auth/login-sessions", json={})
        limited: set[tuple[str, str]] = set()
        for method, path, json_body, form_body in probes:
            url = path.replace("{session_id}", "gone")
            res = await client.request(method, url, json=json_body, data=form_body)
            if res.status_code == 429 or "error=rate_limited" in res.headers.get(
                "location", ""
            ):
                limited.add((method, path))
    assert documented == limited


async def test_discovery_and_authorize_answer_head_as_ts_does(
    real_db: RealDb, app: Any
) -> None:
    # Hono answers HEAD with the GET handler's status and headers and no body.
    async with served(app, real_db) as client:
        for path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/mcp/.well-known/oauth-protected-resource",
        ):
            res = await client.head(path)
            assert (res.status_code, res.content) == (200, b""), path
            assert res.headers["content-type"] == "application/json", path
        head_authorize = await client.head("/authorize")
    assert (head_authorize.status_code, head_authorize.content) == (400, b"")
    assert head_authorize.headers["content-type"] == "application/json"


async def test_a_method_the_oauth_paths_never_answered_is_ts_plain_404(
    real_db: RealDb, app: Any
) -> None:
    """767f9128 routed only ``POST /register``, ``GET /authorize``,
    ``POST /approve`` and ``POST /token``; any other method there was Hono's plain
    ``404 Not Found``, never a JSON body a person would see. Caddy sends these paths
    straight to the api, so the api answers the same."""
    wrong = [
        ("GET", "/token"),
        ("GET", "/approve"),
        ("GET", "/register"),
        ("PUT", "/token"),
        ("DELETE", "/approve"),
        ("PATCH", "/register"),
        ("POST", "/authorize"),
        ("PUT", "/authorize"),
    ]
    async with served(app, real_db) as client:
        for method, path in wrong:
            res = await client.request(method, path)
            assert (method, path, res.status_code) == (method, path, 404)
            assert res.headers["content-type"] == "text/plain; charset=UTF-8"
            assert res.text == "404 Not Found"
        # every other wrong method on the api is still its problem+json
        other = await client.get("/auth/login")
        assert other.status_code == 405
        assert other.headers["content-type"] == "application/problem+json"


async def test_a_body_that_is_not_utf8_is_invalid_input_not_a_crash(
    real_db: RealDb, app: Any
) -> None:
    async with served(app, real_db) as client:
        res = await client.post(
            "/auth/login-sessions",
            content=b"\xff\xfe\x00",
            headers={"content-type": "text/plain"},
        )
    assert res.status_code == 422
    assert res.json()["code"] == "invalid_input"


async def test_a_deeply_nested_json_body_is_a_bad_request_not_a_crash(
    real_db: RealDb, app: Any
) -> None:
    # json.loads raises RecursionError, not ValueError, past about 100000 levels;
    # TS answers 400. Each route answers as it does for a body that names nothing.
    deep = "[" * 200_000 + "]" * 200_000
    as_json = {"content-type": "application/json"}
    async with served(app, real_db) as client:
        registered = await client.post("/register", content=deep, headers=as_json)
        for path in ("/auth/login", "/auth/signup", "/approve"):
            res = await client.post(path, content=deep, headers=as_json)
            empty = await client.post(path, content="{}", headers=as_json)
            assert (res.status_code, res.text) == (empty.status_code, empty.text), path
        created = await client.post(
            "/auth/login-sessions", content=deep, headers=as_json
        )
    assert (registered.status_code, registered.json()) == (
        400,
        {"error": "invalid_client_metadata"},
    )
    # FastAPI's own body parse answers its 400 for a body it cannot read.
    assert (created.status_code, created.json()["code"]) == (400, "bad_request")


@pytest.mark.parametrize("bad_id", ["a\x00b", "\x00", "\ud800"])
async def test_a_login_session_id_postgres_cannot_hold_is_a_missing_session(
    real_db: RealDb, app: Any, bad_id: str
) -> None:
    await set_password(real_db, MEMBER_ID)
    fields = {"email": "member@example.invalid", "password": PASSWORD}
    async with served(app, real_db) as client:
        for path in ("/auth/login", "/auth/signup", "/approve"):
            for name in ("session_id", "ls"):
                res = await client.post(
                    path,
                    # json.dumps escapes a lone surrogate; httpx's json= cannot.
                    content=json.dumps({**fields, name: bad_id}),
                    headers={"content-type": "application/json"},
                )
                assert res.status_code == 400, (path, name, res.text)
                assert res.json()["code"] == "login_session_expired"
            if "\x00" not in bad_id:
                continue  # a form post's fields are decoded, never a lone surrogate
            form = await client.post(path, data={**fields, "session_id": bad_id})
            assert form.status_code == 303, (path, form.text)
            assert form.headers["location"] == "/login?error=login_session_expired"
        page = await client.get(
            "/auth/login-sessions/"
            + quote(bad_id.encode("utf-8", "surrogatepass"), safe="")
        )
    assert page.status_code == 404


# --- cookies: Secure, the v1 cookie, logout and revoke-all


async def sign_in(client: httpx.AsyncClient, **headers: str) -> httpx.Response:
    return await client.post(
        "/auth/login",
        data={"email": "member@example.invalid", "password": PASSWORD},
        headers=headers,
    )


# TS: secure = base URL is https OR X-Forwarded-Proto is https (oauth.ts), and
# siteCookieHeader(token, true) contains Secure (site-session.test.ts:110).
@pytest.mark.parametrize(
    ("env", "plain_is_secure"),
    [({}, False), ({"PUBLIC_ORIGIN": "http://food.example"}, False),
     ({"PUBLIC_ORIGIN": "https://food.example"}, True)],
    ids=["default origin", "http origin", "https origin"],
)  # fmt: skip
async def test_secure_is_set_on_https_and_left_off_on_plain_http(
    real_db: RealDb, env: dict[str, str], plain_is_secure: bool
) -> None:
    seed_household(real_db)
    await set_password(real_db, MEMBER_ID)
    async with served(auth_app(real_db, **env), real_db) as client:
        plain = await sign_in(client)
        behind_tls = await sign_in(client, **{"x-forwarded-proto": "https"})
    assert plain.status_code == behind_tls.status_code == 303
    assert ("Secure" in plain.headers["set-cookie"]) is plain_is_secure
    assert behind_tls.headers["set-cookie"].endswith("; Secure")


V1_COOKIE = "v1.00000000-0000-4000-8000-010000000003.9999999999.0123456789abcdef"


async def test_a_v1_nm_site_cookie_gets_no_session_and_is_cleared(
    real_db: RealDb, app: Any
) -> None:
    async with served(app, real_db) as client:
        res = await client.get("/api/v1/me", headers={"cookie": f"nm_site={V1_COOKIE}"})
    assert res.status_code == 401
    assert res.json()["code"] == "unauthenticated"
    assert res.headers.get_list("set-cookie") == [
        "nm_site=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
    ]


async def test_signing_in_clears_a_leftover_v1_cookie(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        res = await client.post(
            "/auth/login",
            data={"email": "member@example.invalid", "password": PASSWORD},
            headers={"cookie": f"nm_site={V1_COOKIE}"},
        )
    cookies = res.headers.get_list("set-cookie")
    assert [c.split("=")[0] for c in cookies] == ["nm_session", "nm_site"]


async def test_me_names_the_viewer_household_role_actions_and_ui_flags(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        await sign_in(client)
        me = (await client.get("/api/v1/me")).json()
    assert me["user"] == {
        "id": MEMBER_ID,
        "email": "member@example.invalid",
        "display_name": "Max",
    }
    assert me["household"] == {"id": HOUSEHOLD_ID, "name": "Home"}
    assert me["role"] == "member"
    assert "fridge.edit" in me["allowed_actions"]
    assert "flags.manage" not in me["allowed_actions"]
    assert me["flags"] == {
        "ui": {"barcode-camera": True, "mcp-share-links": False},
        # the api-scope values, which the web reads too
        "api": {
            "recipe-link-reader": True,
            "restock-runner": True,
            "defer-shell-notification-sync": False,
            "mcp-share-links": False,
        },
    }


async def test_a_person_with_no_household_may_do_nothing_under_the_closed_policy(
    real_db: RealDb, app: Any
) -> None:
    # The deploy already has its household, so the closed policy lets nobody start
    # another (TS ``canSignUp``); the open policy is in test_viewer.py.
    from tests.core.conftest import LONER_ID

    await set_password(real_db, LONER_ID)
    async with served(app, real_db) as client:
        await client.post(
            "/auth/login",
            data={"email": "loner@example.invalid", "password": PASSWORD},
        )
        me = (await client.get("/api/v1/me")).json()
        flags = await client.get("/api/v1/flags")
    assert me["household"] is None
    assert me["role"] is None
    assert me["allowed_actions"] == []
    assert (flags.status_code, flags.json()["code"]) == (403, "no_household")


async def test_logout_revokes_the_session_and_clears_the_cookie(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        await sign_in(client)
        token = client.cookies["nm_session"]
        out = await client.post("/auth/logout", headers={"accept": "text/html"})
        assert out.status_code == 303
        assert out.headers["location"] == "/"
        assert out.headers["set-cookie"].startswith("nm_session=; ")
        client.cookies.set("nm_session", token)
        assert (await client.get("/api/v1/me")).status_code == 401
    assert real_db.scalar(
        "select revoked_at is not null from public.site_sessions where id = %s",
        (session_id_for(token),),
    )


async def test_a_sign_out_with_both_cookies_ends_the_session_and_clears_both(
    real_db: RealDb, app: Any
) -> None:
    # A browser that still holds the Bun server's nm_site signs out once.
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        await sign_in(client)
        token = client.cookies["nm_session"]
        client.cookies.set("nm_site", "v1.leftover")
        out = await client.post("/auth/logout")
        assert out.status_code == 204
        lines = out.headers.get_list("set-cookie")
        assert sorted(c.split("=", 1)[0] for c in lines) == ["nm_session", "nm_site"]
        assert all("Max-Age=0" in c for c in lines)
        client.cookies.clear()
        client.cookies.set("nm_session", token)
        assert (await client.get("/api/v1/me")).status_code == 401
    assert real_db.scalar(
        "select revoked_at is not null from public.site_sessions where id = %s",
        (session_id_for(token),),
    )


async def test_revoke_all_ends_every_session_of_the_person_only(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    await set_password(real_db, OWNER_ID)
    async with served(app, real_db) as one, served(app, real_db) as two:
        await sign_in(one)
        await sign_in(two)
        tokens = [one.cookies["nm_session"], two.cookies["nm_session"]]
    async with served(app, real_db) as owner:
        await owner.post(
            "/auth/login", data={"email": "owner@example.invalid", "password": PASSWORD}
        )
        async with served(app, real_db) as client:
            client.cookies.set("nm_session", tokens[0])
            res = await client.post("/api/v1/me/sessions/revoke-all")
            assert res.status_code == 200
            assert res.json() == {"revoked": 2}
            assert res.headers["set-cookie"].startswith("nm_session=; ")
            for token in tokens:
                client.cookies.set("nm_session", token)
                assert (await client.get("/api/v1/me")).status_code == 401
        # someone else's session is untouched
        assert (await owner.get("/api/v1/me")).status_code == 200


async def test_revoke_all_also_ends_the_persons_ai_connections(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    for user_id in (MEMBER_ID, OWNER_ID):
        real_db.execute(
            "insert into public.oauth_tokens (token, user_id, expires_at, client_id) "
            "values (gen_random_uuid()::text, %s, now() + interval '1 hour', 'app')",
            (user_id,),
        )
        real_db.execute(
            "insert into public.refresh_tokens (token, user_id, expires_at, client_id) "
            "values (gen_random_uuid()::text, %s, now() + interval '1 hour', 'app')",
            (user_id,),
        )
    async with served(app, real_db) as client:
        await sign_in(client)
        res = await client.post("/api/v1/me/sessions/revoke-all")
        assert res.status_code == 200
    for left in (
        real_db.rows("select user_id::text from public.oauth_tokens"),
        real_db.rows("select user_id::text from public.refresh_tokens"),
    ):
        assert left == [(OWNER_ID,)]


async def test_revoke_all_also_clears_a_leftover_v1_cookie(
    real_db: RealDb, app: Any
) -> None:
    # As logout and the 401 path do: one sign-out clears both cookies.
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        await sign_in(client)
        client.cookies.set("nm_site", "v1.leftover")
        res = await client.post("/api/v1/me/sessions/revoke-all")
    assert res.status_code == 200
    cleared = sorted(c.split("=", 1)[0] for c in res.headers.get_list("set-cookie"))
    assert cleared == ["nm_session", "nm_site"]
    assert all("Max-Age=0" in c for c in res.headers.get_list("set-cookie"))


# A zero-width space before the port, and "localhost" in fullwidth letters.
_UTS46_HOSTS = (
    "http://localhost" + chr(0x200B) + ":9/cb",
    "http://" + "".join(chr(ord(c) + 0xFEE0) for c in "localhost") + ":9/cb",
)


@pytest.mark.parametrize("uri", _UTS46_HOSTS)
async def test_a_ts_written_session_with_a_uts46_callback_is_sent_where_ts_sends_it(
    real_db: RealDb, app: Any, uri: str
) -> None:
    # Both parsers map these hosts through UTS 46 to "localhost": TS's
    # isAllowedRedirectUri allows them and its new URL sends the code to
    # http://localhost:9/cb, and so does the api.
    await set_password(real_db, MEMBER_ID)
    await put_login_session(
        "ts-made", LoginSession("st", uri, CLIENT_ID, "mcp", CHALLENGE)
    )
    async with served(app, real_db) as client:
        res = await client.post(
            "/auth/login",
            data={
                "session_id": "ts-made",
                "email": "member@example.invalid",
                "password": PASSWORD,
            },
        )
    assert res.status_code == 303
    assert re.fullmatch(
        r"http://localhost:9/cb\?code=[0-9a-f-]{36}&state=st", res.headers["location"]
    )
    assert real_db.scalar("select count(*) from public.auth_codes") == 1


@pytest.mark.parametrize("policy", ["open", "invite", "closed"])
async def test_a_login_session_names_the_signup_policy(
    real_db: RealDb, policy: str
) -> None:
    seed_household(real_db)
    built = auth_app(real_db, FOODABLE_SIGNUP_POLICY=policy)
    async with served(built, real_db) as client:
        made = (await client.post("/auth/login-sessions", json={})).json()
        read = (await client.get(f"/auth/login-sessions/{made['id']}")).json()
    assert made["signup_policy"] == policy
    assert read["signup_policy"] == policy


async def test_a_long_shared_text_survives_the_site_sign_in(
    real_db: RealDb, app: Any
) -> None:
    """A share of a long caption signs in and comes back with all of it (the web
    hands the api the whole /share path; it was TS's own round trip before the web moved to the api)."""
    await set_password(real_db, MEMBER_ID)
    long_text = "q" * 2100
    async with served(app, real_db) as client:
        ls = (
            await client.post(
                "/auth/login-sessions", json={"next": f"/share?text={long_text}"}
            )
        ).json()["id"]
        res = await client.post(
            "/approve",
            data={
                "session_id": ls,
                "email": "member@example.invalid",
                "password": PASSWORD,
            },
        )
    assert res.status_code == 303
    assert res.headers["location"] == f"/share?text={long_text}"


async def test_every_answer_of_the_four_sign_in_paths_carries_the_limit_headers(
    real_db: RealDb, app: Any
) -> None:
    """767f9128's ``rateLimitAuth`` stamped ``X-RateLimit-Limit`` and
    ``X-RateLimit-Remaining`` on every answer of ``/register``, ``/authorize``,
    ``/approve`` and ``/token`` past the limiter, before the route ran: its JSON,
    its redirects and its refusals alike, the remaining count falling by one per
    call from one address."""
    await set_password(real_db, MEMBER_ID)
    answers: list[tuple[str, httpx.Response]] = []
    async with served(app, real_db) as client:
        answers.append(
            (
                "register",
                await client.post("/register", json={"redirect_uris": [CLAUDE]}),
            )
        )
        start = await authorize(client)
        answers.append(("authorize 302", start))
        answers.append(
            ("authorize 400", await authorize(client, client_id="nobody-registered"))
        )
        ls = parse_qs(urlsplit(start.headers["location"]).query)["ls"][0]
        login = {"email": "member@example.invalid", "password": PASSWORD}
        answers.append(
            (
                "approve wrong password",
                await client.post(
                    "/approve", data={**login, "session_id": ls, "password": "nope"}
                ),
            )
        )
        answers.append(
            (
                "approve gone session",
                await client.post(
                    "/approve", data={**login, "session_id": "no-such-session"}
                ),
            )
        )
        answers.append(
            (
                "approve gone session (JSON)",
                await client.post(
                    "/approve", json={**login, "session_id": "no-such-session"}
                ),
            )
        )
        approved = await client.post("/approve", data={**login, "session_id": ls})
        answers.append(("approve to the agent", approved))
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        answers.append(
            (
                "token",
                await client.post(
                    "/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": CLAUDE,
                        "code_verifier": VERIFIER,
                    },
                ),
            )
        )
        site = (await client.post("/auth/login-sessions", json={})).json()["id"]
        answers.append(
            (
                "approve to the site",
                await client.post("/approve", data={**login, "session_id": site}),
            )
        )
    seen = [
        (
            name,
            res.status_code,
            res.headers.get("x-ratelimit-limit"),
            res.headers.get("x-ratelimit-remaining"),
        )
        for name, res in answers
    ]
    want = [
        (
            name,
            res.status_code,
            str(AUTH_LIMIT_PER_WINDOW),
            str(AUTH_LIMIT_PER_WINDOW - n),
        )
        for n, (name, res) in enumerate(answers, start=1)
    ]
    assert seen == want
    statuses = [status for _, status, _, _ in seen]
    # JSON, a redirect, a refusal, a sign-in refusal, an expired session (form and
    # JSON), a code for the agent, its token and a site sign-in
    assert statuses == [200, 302, 400, 303, 303, 400, 303, 200, 303]
    # one header each, never the refusal's copy twice
    for name, res in answers:
        assert len(res.headers.get_list("x-ratelimit-limit")) == 1, name


@pytest.mark.parametrize(
    ("grant_type", "name"),
    [("refresh_token", "refresh_token"), ("authorization_code", "code")],
)
async def test_a_grant_sent_as_a_file_part_is_a_bad_grant_as_ts_answered(
    real_db: RealDb, app: Any, grant_type: str, name: str
) -> None:
    # Hono's parseBody hands TS a File for the part: present, never a grant value.
    async with served(app, real_db) as client:
        res = await client.post(
            "/token",
            data={"grant_type": grant_type},
            files={name: ("token.txt", b"x")},
        )
    assert (res.status_code, res.json()) == (400, {"error": "invalid_grant"})


# --- registration caps and the unused-client sweep


async def test_register_refuses_too_many_or_too_long_redirect_uris(
    real_db: RealDb, app: Any
) -> None:
    longest = "http://localhost:9/" + "a" * (REGISTER_REDIRECT_URI_MAX - 19)
    assert len(longest) == REGISTER_REDIRECT_URI_MAX
    async with served(app, real_db) as client:
        too_many = await client.post(
            "/register",
            json={
                "redirect_uris": [
                    f"http://localhost:{port}/cb"
                    for port in range(REGISTER_REDIRECT_URIS_MAX + 1)
                ]
            },
        )
        too_long = await client.post(
            "/register",
            json={"redirect_uris": ["http://localhost:9/" + "a" * 5000]},
        )
        at_the_caps = await client.post(
            "/register",
            json={"redirect_uris": [longest] * REGISTER_REDIRECT_URIS_MAX},
        )
    for res in (too_many, too_long):
        assert (res.status_code, res.json()) == (
            400,
            {"error": "invalid_client_metadata"},
        )
    assert at_the_caps.status_code == 200, at_the_caps.text
    assert real_db.scalar("select count(*) from public.registered_clients") == 1


async def test_the_sweep_drops_only_old_clients_with_no_sign_in_code_or_token(
    real_db: RealDb, app: Any
) -> None:
    await set_password(real_db, MEMBER_ID)
    async with served(app, real_db) as client:
        unused = await client.post("/register", json={"redirect_uris": [CLAUDE]})
        fresh = await client.post("/register", json={"redirect_uris": [CLAUDE]})
        signing_in = await client.post("/register", json={"redirect_uris": [CLAUDE]})
        lapsed = await client.post("/register", json={"redirect_uris": [CLAUDE]})
        with_code, _ = await mint_code(client)
        with_tokens, _ = await mint_pair(client)
    unused_id = unused.json()["client_id"]
    fresh_id = fresh.json()["client_id"]
    signing_in_id = signing_in.json()["client_id"]
    lapsed_id = lapsed.json()["client_id"]
    await put_login_session(
        "pending", LoginSession("s", CLAUDE, signing_in_id, "mcp", CHALLENGE)
    )
    await put_login_session(
        "expired", LoginSession("s", CLAUDE, lapsed_id, "mcp", CHALLENGE)
    )
    real_db.execute(
        "update public.oauth_login_sessions "
        "set expires_at = now() - interval '1 minute' where id = 'expired'"
    )
    real_db.execute(
        "update public.registered_clients "
        "set registered_at = now() - interval '2 days' where id <> %s",
        (fresh_id,),
    )
    assert await sweep_unused_clients() == 2
    kept = {
        str(row[0]) for row in real_db.rows("select id from public.registered_clients")
    }
    assert kept == {fresh_id, signing_in_id, with_code, with_tokens}
    assert unused_id not in kept
    assert lapsed_id not in kept
    assert await sweep_unused_clients() == 0
