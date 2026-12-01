"""Who is asking: ``viewer()``, ``member_viewer()`` and ``require_action`` (I5, Q68).

A request is signed in by its ``nm_session`` cookie (``core/auth/site_sessions.py``).
No live session is 401 ``unauthenticated``, and a leftover ``nm_site`` cookie from
the Bun app is cleared on that answer (Q78). A session whose person belongs to no
household is still a viewer, with no household, no role and only
``household.create`` allowed; member-only routes answer 403 ``no_household``, which
the web maps to today's create-household page.
"""

from dataclasses import dataclass, field
from typing import Any

from fastapi import Depends, Request

from foodable_api.core.actor import SystemActor, UserActor
from foodable_api.core.auth.site_sessions import (
    SESSION_COOKIE,
    V1_COOKIE,
    clear_session_cookie,
    clear_v1_cookie,
    read_session,
)
from foodable_api.core.config import Settings
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.origin import is_https
from foodable_api.core.permissions import Target, actions_for, can

NO_HOUSEHOLD_ACTIONS = ("household.create",)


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


async def viewer(request: Request) -> Viewer:
    settings: Settings = request.app.state.settings
    cached = getattr(request.state, "viewer", None)
    if isinstance(cached, Viewer):
        return cached
    session = await read_session(request.cookies.get(SESSION_COOKIE))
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
    member = await household_of(session.user_id)
    found = Viewer(
        user_id=session.user_id,
        email=user["email"],
        session_id=session.session_id,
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
