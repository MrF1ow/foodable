"""Feature flags: the registry in code, the values in Postgres (I7, Q16, Q17, Q31).

The api is the only place a flag is evaluated. Each flag declares its scopes: ``ui``
flags reach the web in the viewer payload (``GET /api/v1/me``) and the web only
renders by them; ``api`` flags gate api routes, MCP tools and jobs. A flag may have
both (``mcp-share-links`` gates the sharing tools and the web's share screens).

A value is a row of ``feature_flag_values`` the owner set for the household in
Settings > Flags; no row means the flag's fallback. Values are cached per process for
ten seconds, so a switch reaches every replica within that, and a write here clears
this process's cache at once.

The Railway reader, ``flags.yml``, pins, snapshots and ``flags-epoch`` are retired.
"""

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from fastapi import Depends

from foodable_api.core.actor import SystemActor
from foodable_api.core.auth.viewer import Viewer, member_viewer
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code

type Scope = Literal["ui", "api"]
type Kind = Literal["temporary", "kill-switch"]
type Unit = Literal["user", "household"]

CACHE_TTL_SECONDS = 10.0
_KEBAB = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


@dataclass(frozen=True, slots=True)
class Flag:
    scopes: frozenset[Scope]
    kind: Kind
    unit: Unit
    fallback: bool
    why: str


# Today's five flags (apps/server/src/flags.ts), with the scope each one has.
FLAGS: Mapping[str, Flag] = MappingProxyType(
    {
        "off-lookups": Flag(
            frozenset({"api"}),
            "kill-switch",
            "household",
            True,
            "Open Food Facts lookups in barcode lookup and food search.",
        ),
        "recipe-link-reader": Flag(
            frozenset({"api"}),
            "kill-switch",
            "household",
            True,
            "Reading recipes from links.",
        ),
        "barcode-camera": Flag(
            frozenset({"ui"}),
            "kill-switch",
            "user",
            True,
            "The in-app barcode camera.",
        ),
        "restock-runner": Flag(
            frozenset({"api"}),
            "kill-switch",
            "household",
            True,
            "The background restock runner.",
        ),
        "mcp-share-links": Flag(
            frozenset({"ui", "api"}),
            "temporary",
            "user",
            False,
            "Share links: the four sharing MCP tools, the public /s/ pages, and the "
            "app's share, shared-link and shared-recipe import screens and routes.",
        ),
    }
)


def flag_name_problem(name: str) -> str | None:
    """Why ``name`` breaks I19 (flags are kebab-case), or ``None``."""
    return None if _KEBAB.fullmatch(name) else f"flag {name!r} is not kebab-case"


def require_flag(name: str) -> Flag:
    flag = FLAGS.get(name)
    if flag is None:
        raise ApiError(Code.unknown_flag, f"No flag is named {name!r}.")
    return flag


class FlagCache:
    """Per-process values by household, each read kept ``ttl`` seconds."""

    def __init__(
        self,
        ttl: float = CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._entries: dict[str, tuple[float, dict[str, Any]]] = {}

    async def stored(self, household_id: str) -> dict[str, Any]:
        """The rows the owner set, by name (only names in the registry)."""
        hit = self._entries.get(household_id)
        now = self._clock()
        if hit is not None and hit[0] > now:
            return hit[1]
        async with run(SystemActor()) as tx:
            rows = await tx.rows(
                "select name, value from public.feature_flag_values "
                "where household_id = %s",
                (household_id,),
            )
        values = {r["name"]: r["value"] for r in rows if r["name"] in FLAGS}
        self._entries[household_id] = (now + self._ttl, values)
        return values

    def invalidate(self, household_id: str | None = None) -> None:
        if household_id is None:
            self._entries.clear()
        else:
            self._entries.pop(household_id, None)


CACHE = FlagCache()


def _value(name: str, stored: Mapping[str, Any]) -> bool:
    raw = stored.get(name)
    return raw if isinstance(raw, bool) else FLAGS[name].fallback


async def flag_values(household_id: str | None) -> dict[str, bool]:
    """Every flag's value for a household; the fallbacks for no household."""
    stored = await CACHE.stored(household_id) if household_id else {}
    return {name: _value(name, stored) for name in FLAGS}


async def is_enabled(name: str, household_id: str | None) -> bool:
    require_flag(name)
    return (await flag_values(household_id))[name]


async def ui_flags(household_id: str | None) -> dict[str, bool]:
    values = await flag_values(household_id)
    return {name: values[name] for name, flag in FLAGS.items() if "ui" in flag.scopes}


async def enabled_api_flags(household_id: str | None) -> frozenset[str]:
    values = await flag_values(household_id)
    return frozenset(
        name for name, flag in FLAGS.items() if "api" in flag.scopes and values[name]
    )


def gated_route(name: str) -> Any:
    """A route dependency: the route answers 404 while ``name`` is off for the
    viewer's household, as the Bun server's flag-gated routes do."""
    flag = require_flag(name)
    if "api" not in flag.scopes:
        raise ValueError(f"{name} has no api scope, so it cannot gate a route")

    async def gate(viewer: Viewer = Depends(member_viewer)) -> None:  # noqa: B008
        if not await is_enabled(name, viewer.household_id):
            raise ApiError(Code.not_found)

    return Depends(gate)
