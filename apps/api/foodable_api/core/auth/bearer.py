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
from typing import Literal

from starlette.requests import Request

from foodable_api.core.actor import Actor, HouseholdActor, SystemActor, UserActor
from foodable_api.core.auth.oauth import lookup_oauth_token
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


async def actor_for(lookup: BearerUser | BearerHousehold) -> Actor:
    if isinstance(lookup, BearerHousehold):
        return HouseholdActor(lookup.household_id)
    membership = await household_of(lookup.user_id)
    household = str(membership["household_id"]) if membership else None
    return UserActor(lookup.user_id, household)


def bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    return header[len("Bearer ") :] if header.startswith("Bearer ") else None


async def bearer_viewer(request: Request) -> McpViewer:
    """The ``tools/list`` viewer for a request's bearer (``core/mcp.py``).

    No token, or one that names nobody, is the anonymous viewer; the 401 for those is
    the ``/mcp`` gate's to answer (P14). The kind and the api-scope flags of the
    viewer's household come from here; widgets and goals arrive with the profile and
    goals ports (P7, P10).
    """
    token = bearer_token(request)
    if not token:
        return McpViewer(kind="user")
    lookup = await lookup_bearer(token)
    if isinstance(lookup, BearerRefused):
        return McpViewer(kind="user")
    actor = await actor_for(lookup)
    household_id = getattr(actor, "household_id", None)
    flags: frozenset[str] = (
        await enabled_api_flags(household_id) if household_id else frozenset()
    )
    kind: Literal["household", "user"] = (
        "household" if isinstance(lookup, BearerHousehold) else "user"
    )
    return McpViewer(kind=kind, flags=flags)
