"""Who a bearer token is: a person's OAuth token or the household's bot token (I5).

A port of ``lookupBearer`` (``apps/server/src/db/tokens.ts``) and
``household-token.ts``: an OAuth access token is a row of ``oauth_tokens``; the
household token (``nt_hh_...``) is looked up by its sha256 through
``resolve_household_mcp_token``. "Invalid" and "unavailable" stay apart: counting a
lookup the database could not answer as a failed attempt would ban every client
during an outage.

Rows written by the Bun server read the same here (the tables are shared), so an
agent connected today keeps its token across the cutover (Q78).
"""

import hashlib
import logging
from dataclasses import dataclass
from typing import Literal, overload

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from foodable_api.core.actor import HouseholdActor, SystemActor, UserActor
from foodable_api.core.auth.oauth import lookup_oauth_token, record_token_use
from foodable_api.core.auth.viewer import household_of
from foodable_api.core.db import run
from foodable_api.core.flags import enabled_api_flags
from foodable_api.core.mcp import McpViewer

logger = logging.getLogger("foodable.auth")

HOUSEHOLD_TOKEN_PREFIX = "nt_hh_"  # noqa: S105 - a prefix, not a token


@dataclass(frozen=True, slots=True)
class BearerUser:
    user_id: str
    client_id: str | None = None
    client_name: str | None = None
    last_used_at: str | None = None


@dataclass(frozen=True, slots=True)
class BearerHousehold:
    household_id: str


@dataclass(frozen=True, slots=True)
class BearerRefused:
    reason: Literal["invalid", "unavailable"]


type BearerLookup = BearerUser | BearerHousehold | BearerRefused


def household_token_hash_hex(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def _household_for(token: str) -> str | None:
    async with run(SystemActor()) as tx:
        row = await tx.maybe_one(
            "select public.resolve_household_mcp_token(p_token_hash_hex => %s) "
            "as household_id",
            (household_token_hash_hex(token),),
            "resolve household mcp token",
        )
    household = row.get("household_id") if row else None
    return str(household) if household else None


async def lookup_bearer(token: str) -> BearerLookup:
    oauth_unavailable = False
    try:
        found = await lookup_oauth_token(token)
    except Exception as error:
        logger.warning(
            "[auth] oauth token lookup unavailable: %s", type(error).__name__
        )
        found, oauth_unavailable = None, True
    if found is not None:
        return BearerUser(
            found.user_id, found.client_id, found.client_name, found.last_used_at
        )
    try:
        household = await _household_for(token)
    except Exception as error:
        logger.warning(
            "[auth] household token lookup unavailable: %s", type(error).__name__
        )
        return BearerRefused("unavailable")
    if household is not None:
        return BearerHousehold(household)
    return BearerRefused("unavailable" if oauth_unavailable else "invalid")


@overload
async def actor_for(lookup: BearerHousehold) -> HouseholdActor: ...
@overload
async def actor_for(lookup: BearerUser) -> UserActor: ...
async def actor_for(
    lookup: BearerUser | BearerHousehold,
) -> UserActor | HouseholdActor:
    if isinstance(lookup, BearerHousehold):
        return HouseholdActor(lookup.household_id)
    membership = await household_of(lookup.user_id)
    household = str(membership["household_id"]) if membership else None
    return UserActor(lookup.user_id, household)


def bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    return header[len("Bearer ") :] if header.startswith("Bearer ") else None


async def _api_flags(household_id: str | None) -> frozenset[str]:
    return await enabled_api_flags(household_id) if household_id else frozenset()


async def _widgets_enabled(user_id: str) -> bool:
    """``widgetsEnabledFromProfile``: on unless the person turned them off."""
    async with run(SystemActor()) as tx:
        row = await tx.maybe_one(
            "select widgets_enabled from public.profiles where user_id = %s",
            (user_id,),
            "get profile",
        )
    value = row.get("widgets_enabled") if row else None
    return True if value is None else bool(value)


async def _has_goals(user_id: str) -> bool:
    """``getNutritionGoals(userId) !== null``: whether the person has standing goals,
    which links log_meal and update_meal to the meal-logged card."""
    async with run(SystemActor()) as tx:
        row = await tx.maybe_one(
            "select 1 as found from public.nutrition_goals where user_id = %s",
            (user_id,),
            "get goals",
        )
    return row is not None


async def bearer_viewer(request: Request) -> McpViewer:
    """The ``/mcp`` viewer for a request's bearer (``core/mcp.py``).

    No token, or one that names nobody, is the anonymous viewer, with no actor; the
    401 for those is the ``/mcp`` gate's to answer (P14). Otherwise it is who the
    tools act for (the actor and the OAuth app's name), the token kind, the api-scope
    flags of the household, and the person's widget setting. As ``buildMcpServer``
    has it, the household token has widgets on and counts as having goals (it has no
    single member to read them for); a person has goals once they set standing ones.
    """
    token = bearer_token(request)
    if not token:
        return McpViewer(kind="user")
    stashed = request.scope.get(_LOOKUP)
    lookup = (
        stashed.lookup
        if isinstance(stashed, _Stash) and stashed.token == token
        else await lookup_bearer(token)
    )
    if isinstance(lookup, BearerRefused):
        return McpViewer(kind="user")
    if isinstance(lookup, BearerHousehold):
        household = await actor_for(lookup)
        return McpViewer(
            kind="household",
            flags=await _api_flags(household.household_id),
            widgets=True,
            goals=True,
            actor=household,
        )
    actor = await actor_for(lookup)
    return McpViewer(
        kind="user",
        flags=await _api_flags(actor.household_id),
        widgets=await _widgets_enabled(lookup.user_id),
        goals=await _has_goals(lookup.user_id),
        actor=actor,
        client=lookup.client_name,
    )


# The request's bearer lookup, kept in the ASGI scope for the viewer to reuse.
_LOOKUP = "foodable.bearer_lookup"


@dataclass(frozen=True, slots=True)
class _Stash:
    token: str
    lookup: BearerLookup


class McpTokenUseMiddleware:
    """``authenticateBearer``'s ``recordTokenUse``: every ``/mcp`` request a person's
    token authenticates stamps its use, whatever it asks (``initialize``, ``ping``
    and notifications included), before the request is read.

    TS does not await the stamp; awaiting it here keeps its write ahead of the call's
    own. It is throttled and never fails the request. The lookup is kept in the scope,
    so the viewer does not read the token again.
    """

    def __init__(self, app: ASGIApp, path: str = "/mcp") -> None:
        self.app = app
        self.path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == self.path:
            token = bearer_token(Request(scope))
            if token:
                lookup = await lookup_bearer(token)
                scope[_LOOKUP] = _Stash(token, lookup)
                if isinstance(lookup, BearerUser):
                    await record_token_use(token, lookup.last_used_at)
        await self.app(scope, receive, send)
