"""Browser sessions in ``site_sessions`` and the ``nm_session`` cookie (I6, Q13, Q78).

The cookie carries 32 random bytes (base64url); the row's id is the sha256 hex of
that value, so the table alone signs nobody in. A session lasts 30 days from its
last use (the expiry slides at most once a minute, so a busy page is not a write per
request). Signing out sets ``revoked_at``; "sign out everywhere" sets it on every live
row of the person.

The Bun app's stateless ``nm_site`` cookie (``v1.<user>.<exp>.<hmac>``) is never
read: it gets no session and is cleared on the next answer, so everyone signs in once
after the cutover (Q78).

Rows are the system's alone (no ``foodable_app`` policy): a session is looked up
before anyone is known.
"""

import base64
import hashlib
from dataclasses import dataclass

from foodable_api.core import ids
from foodable_api.core.actor import SystemActor
from foodable_api.core.db import run

SESSION_COOKIE = "nm_session"
V1_COOKIE = "nm_site"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
SLIDE_EVERY_SECONDS = 60
USER_AGENT_MAX = 300


@dataclass(frozen=True, slots=True)
class LiveSession:
    session_id: str
    user_id: str
    # The read moved the expiry on: the cookie is sent again with a fresh Max-Age,
    # so a browser keeps it as long as the row lives (I6's sliding 30 days).
    slid: bool = False


def new_session_token() -> str:
    return base64.urlsafe_b64encode(ids.secret_bytes(32)).rstrip(b"=").decode()


def session_id_for(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _cookie(name: str, value: str, max_age: int, secure: bool) -> str:
    parts = [f"{name}={value}", "Path=/", "HttpOnly", "SameSite=Lax"]
    parts.append(f"Max-Age={max_age}")
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def session_cookie(token: str, secure: bool) -> str:
    return _cookie(SESSION_COOKIE, token, SESSION_TTL_SECONDS, secure)


def clear_session_cookie(secure: bool) -> str:
    return _cookie(SESSION_COOKIE, "", 0, secure)


def clear_v1_cookie(secure: bool) -> str:
    """Clears the Bun app's ``nm_site``, the same attributes it was set with."""
    return _cookie(V1_COOKIE, "", 0, secure)


async def create_session(
    user_id: str, household_id: str | None, user_agent: str | None
) -> str:
    """A new session for ``user_id``; returns the cookie value (never stored)."""
    token = new_session_token()
    async with run(SystemActor()) as tx:
        await tx.execute(
            "insert into public.site_sessions "
            "(id, user_id, household_id, last_seen_at, expires_at, user_agent) "
            "values (%s, %s, %s, now(), "
            "now() + make_interval(secs => %s), %s)",
            (
                session_id_for(token),
                user_id,
                household_id,
                SESSION_TTL_SECONDS,
                (user_agent or None) and user_agent[:USER_AGENT_MAX],
            ),
        )
    return token


async def read_session(token: str | None) -> LiveSession | None:
    """The live session a cookie names, sliding its expiry; ``None`` otherwise."""
    if not token or len(token) > 128:
        return None
    sid = session_id_for(token)
    async with run(SystemActor()) as tx:
        row = await tx.maybe_one(
            "select id, user_id from public.site_sessions "
            "where id = %s and revoked_at is null and expires_at > now()",
            (sid,),
            "read site session",
        )
        if row is None:
            return None
        slid = await tx.fetch(
            "update public.site_sessions "
            "set last_seen_at = now(), expires_at = now() + make_interval(secs => %s) "
            "where id = %s and (last_seen_at is null "
            "or last_seen_at < now() - make_interval(secs => %s)) returning id",
            (SESSION_TTL_SECONDS, sid, SLIDE_EVERY_SECONDS),
        )
    return LiveSession(session_id=sid, user_id=str(row["user_id"]), slid=bool(slid))


async def revoke_session(token: str | None) -> bool:
    if not token:
        return False
    async with run(SystemActor()) as tx:
        done = await tx.fetch(
            "update public.site_sessions set revoked_at = now() "
            "where id = %s and revoked_at is null returning id",
            (session_id_for(token),),
        )
    return bool(done)


async def revoke_all_sessions(user_id: str) -> int:
    """Sign ``user_id`` out everywhere; returns how many live sessions ended."""
    async with run(SystemActor()) as tx:
        done = await tx.fetch(
            "update public.site_sessions set revoked_at = now() "
            "where user_id = %s and revoked_at is null and expires_at > now() "
            "returning id",
            (user_id,),
        )
    return len(done)


async def sweep_sessions() -> int:
    """Delete sessions that expired or were revoked over a day ago (a job, P6)."""
    async with run(SystemActor()) as tx:
        gone = await tx.fetch(
            "delete from public.site_sessions where expires_at <= now() "
            "or revoked_at < now() - interval '1 day' returning 1"
        )
    return len(gone)
