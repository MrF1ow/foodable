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
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from foodable_api.core.actor import HouseholdActor, SystemActor, UserActor
from foodable_api.core.auth.discovery import resource_metadata_url
from foodable_api.core.auth.oauth import lookup_oauth_token, record_token_use
from foodable_api.core.auth.viewer import household_of
from foodable_api.core.client_ip import client_ip, rate_limit_key_for_ip
from foodable_api.core.config import Settings
from foodable_api.core.db import run
from foodable_api.core.flags import enabled_api_flags
from foodable_api.core.http import SUPPRESS_ACCESS_LOG, mask_ip
from foodable_api.core.js_text import js_slice
from foodable_api.core.mcp import McpViewer
from foodable_api.core.origin import base_url
from foodable_api.core.rate_limit import BanStoreUnavailableError, RateLimiter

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
    return (await _person(lookup.user_id))[0]


async def _person(user_id: str) -> tuple[UserActor, str | None]:
    """The person's actor and their role in their household (``None`` without one):
    the role goes to the flag check, as ``buildMcpServer`` passed the member's role
    into ``buildFlagContext``."""
    membership = await household_of(user_id)
    household = str(membership["household_id"]) if membership else None
    role = str(membership["role"]) if membership else None
    return UserActor(user_id, household), role


def bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    return header[len("Bearer ") :] if header.startswith("Bearer ") else None


async def _api_flags(
    household_id: str | None, role: str | None = None
) -> frozenset[str]:
    if not household_id:
        return frozenset()
    return await enabled_api_flags(household_id, role)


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
    401 for those is ``McpAuthGate``'s to answer. Otherwise it is who the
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
    actor, role = await _person(lookup.user_id)
    return McpViewer(
        kind="user",
        flags=await _api_flags(actor.household_id, role),
        widgets=await _widgets_enabled(lookup.user_id),
        goals=await _has_goals(lookup.user_id),
        actor=actor,
        client=token_client(lookup),
    )


# TS's ``tokenClient`` keeps this much of a client's label, in UTF-16 units.
TOKEN_CLIENT_UNITS = 80


def token_client(lookup: BearerUser) -> str | None:
    """What the household's activity list calls a person's agent: TS's
    ``tokenClient`` (``authenticateBearer``), the OAuth app's name, else the client id
    the token was issued to, cut as ``slice(0, 80)`` cuts it. ``None`` when the token
    has neither; ``ToolCaller.connection`` then says "OAuth app"."""
    client = lookup.client_id if lookup.client_name is None else lookup.client_name
    return js_slice(client, 0, TOKEN_CLIENT_UNITS) if client else None


# The request's bearer lookup, kept in the ASGI scope for the viewer to reuse.
_LOOKUP = "foodable.bearer_lookup"


@dataclass(frozen=True, slots=True)
class _Stash:
    token: str
    lookup: BearerLookup


# How long a client is asked to wait when the ban store cannot be reached.
BAN_STORE_RETRY_AFTER_SECONDS = 5
DEFAULT_LIMITER = RateLimiter()


class McpAuthGate:
    """TS's ``/mcp`` route ahead of ``handleMcp``: ``banRepeatAuthFailures``, then
    ``authenticateBearer``, then ``rateLimit`` (``apps/server/src/middleware.ts``),
    before the body is read.

    - An address banned for repeated failures gets 429 and stays out of the access
      log; a ban store that cannot answer is 503, never "not banned".
    - No bearer, or one that names nobody, is 401 with the resource metadata link and
      a strike against the address (the twentieth in a row bans it); a token the
      database could not check is 401 with no strike.
    - A good token clears the address's strikes, stamps a person's token use (awaited
      here, so its write lands ahead of the call's own), and is counted against its
      per-minute budget (its headers ride the 429 and, as in TS, every answer
      past the limiter).

    The lookup is kept in the scope, so the viewer does not read the token again.
    """

    def __init__(self, app: ASGIApp, settings: Settings, path: str = "/mcp") -> None:
        self.app = app
        self.settings = settings
        self.path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != self.path:
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        limiter = _limiter(scope)
        ip_key = rate_limit_key_for_ip(
            client_ip(request, self.settings.client_ip_config())
        )
        refused = await self._refusal(request, limiter, ip_key)
        if isinstance(refused, Response):
            await refused(scope, receive, send)
            return
        limit = await limiter.check_user(refused)
        limit_headers = [
            (b"x-ratelimit-limit", str(limit.limit).encode()),
            (b"x-ratelimit-remaining", str(limit.remaining).encode()),
        ]
        if not limit.allowed:
            retry = limit.retry_after_seconds or 60
            await _json(
                429,
                "rate_limited",
                f"Rate limit exceeded ({limit.limit} requests per minute). "
                f"Retry after {limit.retry_after_seconds}s.",
                {
                    "X-RateLimit-Limit": str(limit.limit),
                    "X-RateLimit-Remaining": str(limit.remaining),
                    "Retry-After": str(retry),
                },
            )(scope, receive, send)
            return

        async def with_limit(message: Message) -> None:
            # In TS's app ``cors()`` touches the answer before the route, so Hono
            # merges the limiter's ``c.header`` values into whatever ``handleMcp``
            # returns: every answer past the limiter carries them.
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": [*message.get("headers", []), *limit_headers],
                }
            await send(message)

        await self.app(scope, receive, with_limit)

    async def _refusal(
        self, request: Request, limiter: RateLimiter, ip_key: str
    ) -> Response | str:
        """The answer that stops the request, or the key its budget is counted on."""
        try:
            ban = await limiter.ban_state(ip_key)
        except BanStoreUnavailableError as error:
            return _ban_store_unavailable(request, error)
        if ban.banned:
            request.scope[SUPPRESS_ACCESS_LOG] = True
            return _json(
                429,
                "rate_limited",
                "Too many failed authentication attempts. "
                f"Retry after {ban.retry_after_seconds}s.",
                {"Retry-After": str(ban.retry_after_seconds or 60)},
            )
        token = bearer_token(request)
        if token is None:
            return await self._unauthenticated(
                request, limiter, ip_key, "unauthorized", "Bearer token required"
            )
        lookup = await lookup_bearer(token)
        if isinstance(lookup, BearerRefused):
            if lookup.reason == "unavailable":
                # Not the client's fault: no strike, or an outage would ban everyone.
                return _json(
                    401,
                    "invalid_token",
                    "Unable to verify token, try again",
                    self._challenge(request),
                )
            return await self._unauthenticated(
                request, limiter, ip_key, "invalid_token", "Token is invalid or expired"
            )
        await limiter.clear_auth_failures(ip_key)
        request.scope[_LOOKUP] = _Stash(token, lookup)
        if isinstance(lookup, BearerUser):
            await record_token_use(token, lookup.last_used_at)
            return lookup.user_id
        return f"hh:{lookup.household_id}"

    async def _unauthenticated(
        self,
        request: Request,
        limiter: RateLimiter,
        ip_key: str,
        error: str,
        description: str,
    ) -> Response:
        try:
            ban = await limiter.note_auth_failure(ip_key)
        except BanStoreUnavailableError as failure:
            return _ban_store_unavailable(request, failure)
        if ban.banned:
            # Reaching here means the ban guard let the request through: a newly
            # tripped ban, logged once.
            logger.info(
                "[ban] %s repeated auth failures on %s — shedding for %ss",
                mask_ip(client_ip(request, self.settings.client_ip_config())),
                request.url.path,
                ban.retry_after_seconds,
            )
        return _json(401, error, description, self._challenge(request))

    def _challenge(self, request: Request) -> dict[str, str]:
        url = resource_metadata_url(base_url(request, self.settings))
        return {"WWW-Authenticate": f'Bearer resource_metadata="{url}"'}


def _limiter(scope: Scope) -> RateLimiter:
    app = scope.get("app")
    found = getattr(getattr(app, "state", None), "rate_limiter", None)
    return found if isinstance(found, RateLimiter) else DEFAULT_LIMITER


def _json(
    status: int, error: str, description: str, headers: dict[str, str]
) -> Response:
    return JSONResponse(
        {"error": error, "error_description": description}, status, headers
    )


def _ban_store_unavailable(request: Request, error: Exception) -> Response:
    # Bans fail closed: a 401 would hide the outage and let a banned client through.
    logger.error("[ban] ban store unavailable on %s: %s", request.url.path, error)
    return _json(
        503,
        "temporarily_unavailable",
        "Unable to check authentication state, try again",
        {"Retry-After": str(BAN_STORE_RETRY_AFTER_SECONDS)},
    )
