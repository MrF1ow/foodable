"""core/auth/login_sessions.py: pending sign-ins, shared with the Bun server's rows."""

import json

from foodable_api.core.auth.login_sessions import (
    LoginSession,
    delete_login_session,
    get_login_session,
    put_login_session,
    sweep_login_sessions,
    take_login_session,
)
from tests.core.conftest import RealDb

AGENT = LoginSession(
    state="st",
    redirect_uri="https://claude.ai/api/mcp/auth_callback",
    client_id="c1",
    purpose="mcp",
    code_challenge="a" * 43,
)


async def test_the_payload_keeps_the_bun_servers_keys(real_db: RealDb) -> None:
    await put_login_session("ls-1", AGENT)
    stored = real_db.scalar(
        "select payload::text from public.oauth_login_sessions where id = 'ls-1'"
    )
    assert json.loads(stored) == {
        "state": "st",
        "redirectUri": "https://claude.ai/api/mcp/auth_callback",
        "codeChallenge": "a" * 43,
        "clientId": "c1",
        "purpose": "mcp",
    }


async def test_a_row_the_bun_server_wrote_reads_here(real_db: RealDb) -> None:
    # beginSiteLogin's payload, as JSON.stringify writes it
    real_db.execute(
        "insert into public.oauth_login_sessions (id, payload, expires_at) values "
        '(\'ts-1\', \'{"state":"site","redirectUri":"/share?x=1",'
        '"clientId":"deploy","purpose":"site"}\', now() + interval \'10 minutes\')'
    )
    assert await get_login_session("ts-1") == LoginSession(
        "site", "/share?x=1", "deploy", "site"
    )


async def test_a_session_is_taken_once(real_db: RealDb) -> None:
    await put_login_session("ls-1", AGENT)
    assert await take_login_session("ls-1") == AGENT
    assert await take_login_session("ls-1") is None
    assert await get_login_session("ls-1") is None


async def test_an_expired_session_is_gone_and_swept(real_db: RealDb) -> None:
    await put_login_session("old", AGENT, ttl_seconds=1)
    await put_login_session("new", AGENT)
    real_db.execute(
        "update public.oauth_login_sessions set expires_at = now() - interval '1 s' "
        "where id = 'old'"
    )
    assert await get_login_session("old") is None
    assert await take_login_session("old") is None
    assert await sweep_login_sessions() == 1
    await delete_login_session("new")
    assert real_db.scalar("select count(*) from public.oauth_login_sessions") == 0


async def test_a_malformed_payload_reads_as_no_session(real_db: RealDb) -> None:
    real_db.execute(
        "insert into public.oauth_login_sessions (id, payload, expires_at) values "
        "('bad', '{\"purpose\":\"other\"}', now() + interval '10 minutes')"
    )
    assert await get_login_session("bad") is None
