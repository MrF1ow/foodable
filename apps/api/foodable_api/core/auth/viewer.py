"""Who is asking: ``viewer()``, ``member_viewer()`` and ``require_action`` (I5, Q68).

A request is signed in by its ``nm_session`` cookie (``core/auth/site_sessions.py``).
No live session is 401 ``unauthenticated``. A leftover ``nm_site`` cookie from the
Bun app is cleared on any answer to a request that carries it (Q78,
``SessionCookieMiddleware``). A session whose person belongs to no
household is still a viewer, with no household, no role and only
``household.create`` allowed; member-only routes answer 403 ``no_household``, which
the web maps to today's create-household page.
"""

from dataclasses import dataclass, field
from typing import Any

from fastapi import Depends, Request
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from foodable_api.core.actor import SystemActor, UserActor
from foodable_api.core.auth.accounts import parse_signup_policy
from foodable_api.core.auth.site_sessions import (
    SESSION_COOKIE,
    V1_COOKIE,
    clear_session_cookie,
    clear_v1_cookie,
    read_session,
    session_cookie,
)
from foodable_api.core.config import Settings
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.origin import is_https
from foodable_api.core.permissions import Target, actions_for, can

NO_HOUSEHOLD_ACTIONS = ("household.create",)
# A person with no household where the policy lets nobody start one (closed or
# invite, and the deploy already has its household): nothing to do but sign out.
NO_ACTIONS: tuple[str, ...] = ()
# How often a signed-in person's ``users.last_seen_at`` moves (TS last-seen.ts): at
# most hourly, so a busy page is not a write per request.
USER_SEEN_INTERVAL_SECONDS = 60 * 60


@dataclass(frozen=True, slots=True)
class Viewer:
    user_id: str
    email: str | None
    session_id: str
    household_id: str | None = None
    household_name: str | None = None
    role: str | None = None
    display_name: str | None = None
    allowed_actions: tuple[str, ...] = field(default=NO_HOUSEHOLD_ACTIONS)

    @property
    def actor(self) -> UserActor:
        return UserActor(self.user_id, self.household_id)


async def household_of(user_id: str) -> dict[str, Any] | None:
    """The person's membership: household id and name, role and display name."""
    async with run(SystemActor()) as tx:
        return await tx.maybe_one(
            "select m.household_id, h.name as household_name, m.role, m.display_name "
            "from public.household_members m "
            "join public.households h on h.id = m.household_id "
            "where m.user_id = %s",
            (user_id,),
            "load household membership",
        )


def leftover_cookie_headers(
    request: Request, settings: Settings
) -> list[tuple[str, str]]:
    """``Set-Cookie`` lines that clear the Bun app's ``nm_site``, when the browser
    still sends it."""
    if V1_COOKIE not in request.cookies:
        return []
    return [("set-cookie", clear_v1_cookie(is_https(request, settings)))]


async def _can_create_household(settings: Settings) -> bool:
    """``canSignUp``'s create mode for a person with no household: always under the
    open policy, otherwise only while the deploy has no household yet."""
    if parse_signup_policy(settings.signup_policy) == "open":
        return True
    async with run(SystemActor()) as tx:
        found = await tx.maybe_one(
            "select exists (select 1 from public.households) as any",
            None,
            "any household",
        )
    return not (found and found["any"])


async def _record_seen(user_id: str) -> None:
    """Stamp ``users.last_seen_at`` when it is empty or an hour old (TS
    ``recordUserSeen`` for every signed-in site request)."""
    async with run(SystemActor()) as tx:
        await tx.execute(
            "update public.users set last_seen_at = now() where id = %s "
            "and (last_seen_at is null "
            "or last_seen_at <= now() - make_interval(secs => %s))",
            (user_id, USER_SEEN_INTERVAL_SECONDS),
        )


async def viewer(request: Request) -> Viewer:
    settings: Settings = request.app.state.settings
    cached = getattr(request.state, "viewer", None)
    if isinstance(cached, Viewer):
        return cached
    token = request.cookies.get(SESSION_COOKIE)
    session = await read_session(token)
    if session is None:
        headers = leftover_cookie_headers(request, settings)
        if SESSION_COOKIE in request.cookies:
            secure = is_https(request, settings)
            headers.append(("set-cookie", clear_session_cookie(secure)))
        raise ApiError(Code.unauthenticated, headers=headers)
    async with run(SystemActor()) as tx:
        user = await tx.maybe_one(
            "select id, email from public.users where id = %s",
            (session.user_id,),
            "load user",
        )
    if user is None:
        raise ApiError(Code.unauthenticated)
    if session.slid and token:
        # Sent again with a fresh Max-Age by ``SessionCookieMiddleware``.
        request.state.session_reissue = token
    await _record_seen(session.user_id)
    member = await household_of(session.user_id)
    found = Viewer(
        user_id=session.user_id,
        email=user["email"],
        session_id=session.session_id,
        allowed_actions=(
            NO_HOUSEHOLD_ACTIONS
            if member is None and await _can_create_household(settings)
            else NO_ACTIONS
        ),
    )
    if member is not None:
        found = Viewer(
            user_id=session.user_id,
            email=user["email"],
            session_id=session.session_id,
            household_id=str(member["household_id"]),
            household_name=member["household_name"],
            role=member["role"],
            display_name=member["display_name"],
            allowed_actions=actions_for(member["role"]),
        )
    request.state.viewer = found
    return found


class SessionCookieMiddleware:
    """The session cookie's housekeeping on every answer.

    - Sends ``nm_session`` again with a fresh Max-Age when ``viewer()`` slid the
      session's expiry (I6, the P15 amendment): the browser then keeps the cookie as
      long as the row lives, not 30 days from sign-in.
    - Clears a leftover ``nm_site`` (the Bun app's cookie) whenever the request
      carries one, signed in or not (Q43, Q78), unless the answer already does.
    """

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_cookie(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                sent = headers.getlist("set-cookie")
                request = Request(scope)
                token = scope.get("state", {}).get("session_reissue")
                if isinstance(token, str) and token:
                    cleared = any(
                        value.startswith(f"{SESSION_COOKIE}=") for value in sent
                    )
                    if not cleared:
                        secure = is_https(request, self.settings)
                        headers.append("set-cookie", session_cookie(token, secure))
                if V1_COOKIE in request.cookies and not any(
                    value.startswith(f"{V1_COOKIE}=") for value in sent
                ):
                    secure = is_https(request, self.settings)
                    headers.append("set-cookie", clear_v1_cookie(secure))
            await send(message)

        await self.app(scope, receive, send_with_cookie)


async def member_viewer(found: Viewer = Depends(viewer)) -> Viewer:  # noqa: B008
    """A viewer who belongs to a household; 403 ``no_household`` otherwise."""
    if found.household_id is None:
        raise ApiError(Code.no_household)
    return found


def require_action(action: str) -> Any:
    """A route dependency: the member's role must allow ``action`` (via ``can``)."""

    async def check(found: Viewer = Depends(member_viewer)) -> Viewer:  # noqa: B008
        allowed = can(found.user_id, found.role, action, Target())
        if not allowed.ok:
            raise ApiError(Code.forbidden, getattr(allowed, "reason", None))
        return found

    return Depends(check)
