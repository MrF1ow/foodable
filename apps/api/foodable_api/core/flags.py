"""Feature flags: the registry in code, the values in Postgres.

The api is the only place a flag is evaluated. Each flag declares its scopes: ``ui``
flags reach the web in the viewer payload (``GET /api/v1/me``) and the web only
renders by them; ``api`` flags gate api routes, MCP tools and jobs. A flag may have
both (``mcp-share-links`` gates the sharing tools and the web's share screens).

A value is a row of ``feature_flag_values`` the owner set for the household in
Settings > Flags; no row means the flag's fallback. Values are cached per process for
ten seconds, so a switch reaches every replica within that, and a write here clears
this process's cache at once.

A local stack can overlay values with ``FOODABLE_FLAGS=<flag>:all|off|internal,...``,
parsed exactly as the Bun app parsed it (``parseFoodableFlags`` in
``apps/server/src/flags.ts``): a listed flag takes its mode over the owner's row and the
fallback, and ``internal`` is on for any household (household-unit flags) or for a
role that may view owner-only flags (user-unit flags). It is read once at boot
(``configure_overlay`` from ``main.create_app``).

The platform flag service the Bun app read, its rollout file and workflow, pins,
snapshots and ``flags-epoch`` are retired: the owner's rows are the only
values a deploy has.
"""

import logging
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
from foodable_api.core.js_text import js_trim
from foodable_api.core.permissions import can

type Scope = Literal["ui", "api"]
type Kind = Literal["temporary", "kill-switch"]
type Unit = Literal["user", "household"]
type Mode = Literal["all", "off", "internal"]

_LOG = logging.getLogger("foodable_api.flags")
_MODES: dict[str, Mode] = {"all": "all", "off": "off", "internal": "internal"}

CACHE_TTL_SECONDS = 10.0
_KEBAB = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


@dataclass(frozen=True, slots=True)
class Flag:
    scopes: frozenset[Scope]
    kind: Kind
    unit: Unit
    fallback: bool
    why: str


# Today's flags, with the scope each one has. A stored ``off-lookups`` row is
# ignored: the name is no longer in this map.
FLAGS: Mapping[str, Flag] = MappingProxyType(
    {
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
        "off-follow": Flag(
            frozenset({"api"}),
            "temporary",
            "household",
            False,
            "Keep the products that came from Open Food Facts in step with it: when "
            "its numbers or quality tags for a product change, a product nobody has "
            "edited takes them.",
        ),
        "strict-macros": Flag(
            frozenset({"api"}),
            "temporary",
            "household",
            False,
            "Ask for calories, protein, carbs and fat whenever a write names a food "
            "that lacks them, and refuse the changes that would take a food's last "
            "numbers away. Wait until the add forms show the four macro fields. It "
            "can't be switched on while a food is missing calories, protein, carbs or "
            "fat: give each its numbers in Saved foods, or archive it.",
        ),
    }
)


def flag_name_problem(name: str) -> str | None:
    """Why ``name`` breaks the naming rule (flags are kebab-case), or ``None``."""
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


def parse_foodable_flags(raw: str) -> tuple[dict[str, Mode], list[str]]:
    """``FOODABLE_FLAGS`` as the Bun app's ``parseFoodableFlags`` reads it: comma
    separated ``name:mode`` pairs, each trimmed, the mode case-insensitive, a
    malformed entry, unknown flag or unknown mode skipped with a warning (each warning
    once), and a repeated name won by its last entry."""
    warnings: list[str] = []
    rules: dict[str, Mode] = {}

    def warn_once(message: str) -> None:
        if message in warnings:
            return
        warnings.append(message)
        _LOG.warning(message)

    trimmed = js_trim(raw)
    if not trimmed:
        return rules, warnings
    for item in trimmed.split(","):
        piece = js_trim(item)
        if not piece:
            continue
        name, colon, mode_raw = piece.partition(":")
        name, mode_raw = js_trim(name), js_trim(mode_raw).lower()
        if not colon or not name:
            warn_once(f'[flags] FOODABLE_FLAGS: ignoring malformed entry "{piece}"')
            continue
        if name not in FLAGS:
            warn_once(f'[flags] FOODABLE_FLAGS: unknown flag "{name}", ignoring')
            continue
        mode = _MODES.get(mode_raw)
        if mode is None:
            warn_once(
                f'[flags] FOODABLE_FLAGS: unknown mode "{mode_raw}" for {name}, '
                "ignoring"
            )
            continue
        if name in rules:
            warn_once(f'[flags] FOODABLE_FLAGS: duplicate "{name}", last wins')
        rules[name] = mode
    return rules, warnings


def env_overlay(foodable_flags: str | None) -> dict[str, Mode]:
    """The overlay a deploy's environment asks for: ``FOODABLE_FLAGS``, if set."""
    raw = js_trim(foodable_flags or "")
    return parse_foodable_flags(raw)[0] if raw else {}


# The boot-time overlay (``configure_overlay``); empty unless a local stack sets one.
_overlay: dict[str, Mode] = {}


def configure_overlay(rules: Mapping[str, Mode]) -> None:
    """Install the ``FOODABLE_FLAGS`` overlay for this process (``main.create_app``)."""
    _overlay.clear()
    _overlay.update(rules)


def _overlaid(
    name: str, mode: Mode, household_id: str | None, role: str | None
) -> bool:
    if mode == "all":
        return True
    if mode == "off":
        return False
    # internal, as the Bun app's evaluateInternal
    if FLAGS[name].unit == "user":
        return role is not None and can("", role, "flags.view_owner_only").ok
    return household_id is not None


def environment_value(
    name: str, household_id: str | None, role: str | None = None
) -> bool | None:
    """What the ``FOODABLE_FLAGS`` overlay makes ``name`` for this viewer, or
    ``None`` when the overlay does not list it (the owner's row or the fallback
    decides). Settings > Flags shows it, and that the environment set it."""
    mode = _overlay.get(name)
    return None if mode is None else _overlaid(name, mode, household_id, role)


def _value(
    name: str, stored: Mapping[str, Any], household_id: str | None, role: str | None
) -> bool:
    overlaid = environment_value(name, household_id, role)
    if overlaid is not None:
        return overlaid
    raw = stored.get(name)
    return raw if isinstance(raw, bool) else FLAGS[name].fallback


async def flag_values(
    household_id: str | None, role: str | None = None
) -> dict[str, bool]:
    """Every flag's value for a household; the fallbacks for no household. ``role``
    is the viewer's, when there is one (only ``internal`` reads it)."""
    stored = await CACHE.stored(household_id) if household_id else {}
    return {name: _value(name, stored, household_id, role) for name in FLAGS}


async def is_enabled(
    name: str, household_id: str | None, role: str | None = None
) -> bool:
    """``name``'s value for a household, as ``role`` sees it. Pass the viewer's role
    wherever there is a viewer, so ``internal`` answers here as it does in ``/me``
    (the Bun app's ``evaluateInternal`` read the role at every check); a check with
    no person behind it (a job, the household token) passes none."""
    require_flag(name)
    return (await flag_values(household_id, role))[name]


async def ui_flags(
    household_id: str | None, role: str | None = None
) -> dict[str, bool]:
    values = await flag_values(household_id, role)
    return {name: values[name] for name, flag in FLAGS.items() if "ui" in flag.scopes}


async def viewer_flags(
    household_id: str | None, role: str | None = None
) -> dict[str, dict[str, bool]]:
    """``/me``'s flags: the ui-scope values, and the api-scope ones (``MeFlags.api``),
    from one evaluation."""
    values = await flag_values(household_id, role)
    return {
        scope: {n: values[n] for n, flag in FLAGS.items() if scope in flag.scopes}
        for scope in ("ui", "api")
    }


async def enabled_api_flags(
    household_id: str | None, role: str | None = None
) -> frozenset[str]:
    """The api-scope flags on for a household, as ``role`` sees them (the MCP tool
    list: a person's token carries their role, the household token none)."""
    values = await flag_values(household_id, role)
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
        if not await is_enabled(name, viewer.household_id, viewer.role):
            raise ApiError(Code.not_found)

    return Depends(gate)
