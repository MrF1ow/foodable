"""Pending sign-ins in ``oauth_login_sessions`` (I6, Q42, Q51).

A login session is what the login page posts back: an OAuth authorization waiting for
its person (``purpose: "mcp"``), or a site sign-in started from a signed-out page
(``purpose: "site"``, with the path to return to). The payload keeps the Bun server's
JSON keys (``state``, ``redirectUri``, ``codeChallenge``, ``clientId``, ``purpose``),
so both servers read each other's rows while they run side by side.

Rows live ten minutes. Site sessions are capped (1000, the Postgres store's cap):
creating one past the cap evicts the oldest, under the advisory lock ``7314002`` so
two replicas never both overshoot it. Authorization sessions are never evicted.
"""

import json
from dataclasses import dataclass
from typing import Any, Literal

from foodable_api.core.actor import SystemActor
from foodable_api.core.db import advisory_xact_lock_id, run
from foodable_api.core.js_text import is_postgres_text

SESSION_TTL_SECONDS = 10 * 60
MAX_SITE_LOGIN_SESSIONS = 1000
SITE_SESSION_CAP_LOCK = 7314002

type Purpose = Literal["mcp", "site"]


@dataclass(frozen=True, slots=True)
class LoginSession:
    state: str
    redirect_uri: str
    client_id: str
    purpose: Purpose
    code_challenge: str | None = None

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "state": self.state,
            "redirectUri": self.redirect_uri,
        }
        if self.code_challenge is not None:
            body["codeChallenge"] = self.code_challenge
        body["clientId"] = self.client_id
        body["purpose"] = self.purpose
        return body

    @classmethod
    def from_payload(cls, payload: Any) -> LoginSession | None:
        if not isinstance(payload, dict):
            return None
        data: dict[str, Any] = payload  # pyright: ignore[reportUnknownVariableType]
        purpose = data.get("purpose")
        state, redirect, client = (
            data.get("state"),
            data.get("redirectUri"),
            data.get("clientId"),
        )
        challenge = data.get("codeChallenge")
        if purpose not in ("mcp", "site") or not all(
            isinstance(v, str) for v in (state, redirect, client)
        ):
            return None
        return cls(
            state=str(state),
            redirect_uri=str(redirect),
            client_id=str(client),
            purpose="mcp" if purpose == "mcp" else "site",
            code_challenge=challenge if isinstance(challenge, str) else None,
        )


def _storable(session_id: str) -> bool:
    """Whether Postgres can hold ``session_id`` as text: one with a NUL or a lone
    surrogate names no session (the id is a uuid, so none ever has either)."""
    return is_postgres_text(session_id)


_UPSERT = (
    "insert into public.oauth_login_sessions (id, payload, expires_at) "
    "values (%s, %s::jsonb, now() + make_interval(secs => %s)) "
    "on conflict (id) do update set payload = excluded.payload, "
    "expires_at = excluded.expires_at"
)


async def put_login_session(
    session_id: str, session: LoginSession, ttl_seconds: int = SESSION_TTL_SECONDS
) -> None:
    async with run(SystemActor()) as tx:
        await tx.execute(
            _UPSERT, (session_id, json.dumps(session.payload()), ttl_seconds)
        )


async def put_site_login_session(
    session_id: str,
    session: LoginSession,
    ttl_seconds: int = SESSION_TTL_SECONDS,
    cap: int = MAX_SITE_LOGIN_SESSIONS,
) -> None:
    """Insert a site sign-in and trim live site rows to ``cap``, oldest first."""
    async with run(SystemActor()) as tx:
        await advisory_xact_lock_id(tx, SITE_SESSION_CAP_LOCK)
        await tx.execute(
            _UPSERT, (session_id, json.dumps(session.payload()), ttl_seconds)
        )
        await tx.execute(
            "delete from public.oauth_login_sessions where id in ("
            "select id from public.oauth_login_sessions "
            "where expires_at > now() and payload->>'purpose' = 'site' "
            "order by expires_at desc offset %s)",
            (cap,),
        )


async def get_login_session(session_id: str) -> LoginSession | None:
    if not _storable(session_id):
        return None
    async with run(SystemActor()) as tx:
        row = await tx.maybe_one(
            "select payload from public.oauth_login_sessions "
            "where id = %s and expires_at > now()",
            (session_id,),
            "get login session",
        )
    return LoginSession.from_payload(row["payload"]) if row else None


async def take_login_session(session_id: str) -> LoginSession | None:
    """Read and delete in one statement: a session is spent once."""
    if not _storable(session_id):
        return None
    async with run(SystemActor()) as tx:
        found = await tx.rows(
            "delete from public.oauth_login_sessions "
            "where id = %s and expires_at > now() returning payload",
            (session_id,),
        )
    return LoginSession.from_payload(found[0]["payload"]) if found else None


async def delete_login_session(session_id: str) -> None:
    if not _storable(session_id):
        return
    async with run(SystemActor()) as tx:
        await tx.execute(
            "delete from public.oauth_login_sessions where id = %s", (session_id,)
        )


async def sweep_login_sessions() -> int:
    async with run(SystemActor()) as tx:
        gone = await tx.fetch(
            "delete from public.oauth_login_sessions where expires_at <= now() "
            "returning 1"
        )
    return len(gone)
