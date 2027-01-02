"""The household: its settings, members and roles, invites, the bot token, member
pictures, a person's AI connections, and a person leaving.

A port of ``household.ts`` (the config rules and member input), ``db/household.ts``,
``db/invites.ts``, ``db/avatars.ts``, ``domain/avatar.ts``, the AI-connection part of
``db/tokens.ts`` and ``deleteAllUserData``, with the same refusal texts. Who may do
what is decided by ``core/permissions.can`` in the routes and tools; this module
re-checks what the database alone can see (that a person is in the household, that
the owner row is not touched). A write that RLS keeps out of the caller's reach (a
member's login, roles, ownership, the bot token, a person's tokens) runs as the
system, as the Bun adapters did; the rest runs as the caller.
"""

import base64
import hashlib
import re
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final, Literal, cast

import psycopg

from foodable_api.core import clock, person_removal, request_reads
from foodable_api.core.actor import Actor, SystemActor, UserActor
from foodable_api.core.auth import accounts
from foodable_api.core.auth.bearer import HOUSEHOLD_TOKEN_PREFIX
from foodable_api.core.auth.oauth import lock_member_tokens
from foodable_api.core.db import DatabaseError, Tx, error_message, run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.guard import AgentActionsDisabledError, agent_switches_refusal
from foodable_api.core.js_text import js_length, js_trim, json_stringify
from foodable_api.core.permissions import Denied, Target, can
from foodable_api.core.tz import validate_tz
from foodable_api.domains.household import repository
from foodable_api.domains.profile import service as profile

# ---- the household's settings (household.ts)

PLACE_KINDS: Final = ("grocery", "recipe_site", "meal_kit", "other")
WEEKDAY_NAMES: Final = (
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
)
DEFAULT_RESTOCK: Final[Mapping[str, Any]] = {
    "enabled": False,
    "weekday": 6,
    "time": "07:00",
    "lastRunOn": None,
}

NAME_ERROR = "Enter a household name."
PLACE_ERROR = "Unknown recipe place kind."
PREFERENCES_ERROR = "Household preferences must be an object."
CONSTRAINTS_ERROR = "Constraints must be a list of names."
TEXT_ERROR = "Budget and shopping cadence must be text."
TZ_ERROR = "Enter a valid IANA timezone."
RESTOCK_ENABLED_ERROR = "Restock must be on or off (true or false)."
RESTOCK_WEEKDAY_ERROR = "Pick a day from Sunday to Saturday."
RESTOCK_TIME_ERROR = "Enter a time as HH:MM, 24-hour."
PLURALS_ERROR = (
    "Treat singular and plural as the same food must be on or off (true or false)."
)
CONFIG_ERROR = "Household config must be an object."

# JS's ``\d`` is ASCII only; Python's matches every decimal digit.
_RESTOCK_TIME = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
_LOCAL_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

_MISSING: Final = object()
_NOT_TEXT: Final = object()


def _invalid(message: str) -> ApiError:
    return ApiError(Code.invalid_input, message)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def restock_weekday(value: Any) -> int | None:
    """``isRestockWeekday``: an integer 0 to 6, as an ``int`` (a JSON ``6.0`` is 6)."""
    if not _is_number(value):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return int(value) if 0 <= value <= 6 else None


def is_restock_time(value: Any) -> bool:
    return isinstance(value, str) and _RESTOCK_TIME.fullmatch(value) is not None


def _optional_text(value: Any) -> Any:
    """``optionalText``: null stays null, text is trimmed (blank is null), anything
    else is not text."""
    if value is None:
        return None
    if not isinstance(value, str):
        return _NOT_TEXT
    trimmed = js_trim(value)
    return trimmed or None


def _stored_timezone(value: Any) -> str | None:
    if not isinstance(value, str) or not js_trim(value):
        return None
    trimmed = js_trim(value)
    return trimmed if validate_tz(trimmed) else None


def _restock_from_storage(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return dict(DEFAULT_RESTOCK)
    raw = cast("dict[str, Any]", value)
    weekday = restock_weekday(raw.get("weekday"))
    time = raw.get("time")
    last_run_on = raw.get("lastRunOn")
    out: dict[str, Any] = {
        "enabled": raw["enabled"]
        if isinstance(raw.get("enabled"), bool)
        else DEFAULT_RESTOCK["enabled"],
        "weekday": weekday if weekday is not None else DEFAULT_RESTOCK["weekday"],
        "time": time if is_restock_time(time) else DEFAULT_RESTOCK["time"],
        "lastRunOn": last_run_on
        if isinstance(last_run_on, str) and _LOCAL_DATE.fullmatch(last_run_on)
        else None,
    }
    added: Any = raw.get("lastRunAdded")
    if _is_number(added) and float(added).is_integer() and added >= 0:
        out["lastRunAdded"] = int(added)
    return out


def _social_readers(value: Any) -> dict[str, bool]:
    if not isinstance(value, dict):
        return {"tiktok": False, "facebook": False}
    raw = cast("dict[str, Any]", value)
    return {
        "tiktok": raw.get("tiktok") is True,
        "facebook": raw.get("facebook") is True,
    }


def _recipe_place(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _invalid(PLACE_ERROR)
    record = cast("dict[str, Any]", value)
    name = record.get("name")
    kind = record.get("kind")
    if not isinstance(name, str) or not js_trim(name):
        raise _invalid(PLACE_ERROR)
    if not isinstance(kind, str) or kind not in PLACE_KINDS:
        raise _invalid(PLACE_ERROR)
    url = record.get("url")
    if url is not None and not isinstance(url, str):
        raise _invalid(PLACE_ERROR)
    return {
        "name": js_trim(name),
        "kind": kind,
        "url": (js_trim(url) or None) if isinstance(url, str) else None,
    }


def config_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """``householdConfigFromRow``: the stored row as the typed config (camelCase, as
    it is stored), or the first rule it breaks."""
    name = row.get("name")
    if not isinstance(name, str) or not js_trim(name):
        raise _invalid(NAME_ERROR)
    places = row.get("recipe_search_places")
    if not isinstance(places, list):
        raise _invalid(PLACE_ERROR)
    recipe_places = [_recipe_place(p) for p in cast("list[Any]", places)]
    stored = row.get("household_preferences")
    prefs_raw: Any = {} if stored is None else stored
    if not isinstance(prefs_raw, dict):
        raise _invalid(PREFERENCES_ERROR)
    prefs = cast("dict[str, Any]", prefs_raw)
    constraints_raw = prefs.get("constraints", _MISSING)
    if constraints_raw is _MISSING:
        constraints: list[str] = []
    elif isinstance(constraints_raw, list) and all(
        isinstance(c, str) for c in cast("list[Any]", constraints_raw)
    ):
        constraints = list(cast("list[str]", constraints_raw))
    else:
        raise _invalid(CONSTRAINTS_ERROR)
    budget = None if "budget" not in prefs else _optional_text(prefs["budget"])
    cadence_source = (
        prefs["shoppingCadence"]
        if "shoppingCadence" in prefs
        else prefs.get("shopping_cadence", _MISSING)
    )
    cadence = None if cadence_source is _MISSING else _optional_text(cadence_source)
    if budget is _NOT_TEXT or cadence is _NOT_TEXT:
        raise _invalid(TEXT_ERROR)
    social = prefs.get("socialReaders")
    if social is None:
        social = prefs.get("social_readers")
    return {
        "name": js_trim(name),
        "recipeSearchPlaces": recipe_places,
        "preferences": {
            "constraints": constraints,
            "budget": budget,
            "shoppingCadence": cadence,
            "timezone": _stored_timezone(prefs.get("timezone")),
            "restock": _restock_from_storage(prefs.get("restock")),
            "socialReaders": _social_readers(social),
        },
    }


def _name_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise _invalid(CONSTRAINTS_ERROR)
    items: list[str] = []
    for item in cast("list[Any]", value):
        if not isinstance(item, str):
            raise _invalid(CONSTRAINTS_ERROR)
        if trimmed := js_trim(item):
            items.append(trimmed)
    return items


def _timezone_patch(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(TZ_ERROR)
    trimmed = js_trim(value)
    if not trimmed:
        return None
    if not validate_tz(trimmed):
        raise _invalid(TZ_ERROR)
    return trimmed


def _restock_patch(enabled: Any, weekday: Any, time: Any) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if enabled is not _MISSING:
        if not isinstance(enabled, bool):
            raise _invalid(RESTOCK_ENABLED_ERROR)
        patch["enabled"] = enabled
    if weekday is not _MISSING:
        day = restock_weekday(weekday)
        if day is None:
            raise _invalid(RESTOCK_WEEKDAY_ERROR)
        patch["weekday"] = day
    if time is not _MISSING:
        if not is_restock_time(time):
            raise _invalid(RESTOCK_TIME_ERROR)
        patch["time"] = time
    return patch


def _preferences_patch(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _invalid(PREFERENCES_ERROR)
    prefs = cast("dict[str, Any]", value)
    patch: dict[str, Any] = {}
    if "constraints" in prefs:
        patch["constraints"] = _name_list(prefs["constraints"])
    if "budget" in prefs:
        budget = _optional_text(prefs["budget"])
        if budget is _NOT_TEXT:
            raise _invalid(TEXT_ERROR)
        patch["budget"] = budget
    cadence = prefs.get("shoppingCadence", prefs.get("shopping_cadence", _MISSING))
    if cadence is not _MISSING:
        text = _optional_text(cadence)
        if text is _NOT_TEXT:
            raise _invalid(TEXT_ERROR)
        patch["shoppingCadence"] = text
    if "timezone" in prefs:
        patch["timezone"] = _timezone_patch(prefs["timezone"])
    restock = prefs.get("restock")
    nested = cast("dict[str, Any]", restock) if isinstance(restock, dict) else {}
    restock_fields = _restock_patch(
        nested.get("enabled", _MISSING),
        nested.get("weekday", _MISSING),
        nested.get("time", _MISSING),
    )
    if restock_fields:
        patch["restock"] = restock_fields
    return patch


def parse_config_patch(value: Any) -> dict[str, Any]:
    """``parseHouseholdConfigPatch``: what a change asks for, in the stored shape
    (``name``, ``recipeSearchPlaces``, ``preferences``, ``pluralsSameFood``), only the
    keys it names. The first rule it breaks is refused as ``invalid_input``."""
    if not isinstance(value, dict):
        raise _invalid(CONFIG_ERROR)
    record = cast("dict[str, Any]", value)
    patch: dict[str, Any] = {}
    if "name" in record:
        name = record["name"]
        if not isinstance(name, str) or not js_trim(name):
            raise _invalid(NAME_ERROR)
        patch["name"] = js_trim(name)
    places = record.get(
        "recipeSearchPlaces", record.get("recipe_search_places", _MISSING)
    )
    if places is not _MISSING:
        if not isinstance(places, list):
            raise _invalid(PLACE_ERROR)
        patch["recipeSearchPlaces"] = [
            _recipe_place(p) for p in cast("list[Any]", places)
        ]
    if "preferences" in record:
        patch["preferences"] = _preferences_patch(record["preferences"])
    prefs: dict[str, Any] = dict(patch.get("preferences", {}))
    touched = "preferences" in patch
    if "timezone" in record:
        prefs["timezone"] = _timezone_patch(record["timezone"])
        touched = True
    restock = _restock_patch(
        record.get("restock_enabled", _MISSING),
        record.get("restock_weekday", _MISSING),
        record.get("restock_time", _MISSING),
    )
    if restock:
        prefs["restock"] = {**prefs.get("restock", {}), **restock}
        touched = True
    if touched:
        patch["preferences"] = prefs
    if "plurals_same_food" in record:
        plurals = record["plurals_same_food"]
        if not isinstance(plurals, bool):
            raise _invalid(PLURALS_ERROR)
        patch["pluralsSameFood"] = plurals
    return patch


def touches_stored_config(patch: Mapping[str, Any]) -> bool:
    return any(k in patch for k in ("name", "recipeSearchPlaces", "preferences"))


def merge_config(
    current: Mapping[str, Any], patch: Mapping[str, Any]
) -> dict[str, Any]:
    """``mergeHouseholdConfig``: the change over what is stored. The restock run's
    own keys and the social readers are never changed here."""
    now = cast("dict[str, Any]", current["preferences"])
    changes = cast("dict[str, Any]", patch.get("preferences", {}))
    restock_now = cast("dict[str, Any]", now["restock"])
    restock_changes = cast("dict[str, Any]", changes.get("restock", {}))
    restock: dict[str, Any] = {
        key: restock_changes.get(key, restock_now[key])
        for key in ("enabled", "weekday", "time")
    }
    restock["lastRunOn"] = restock_now["lastRunOn"]
    if restock_now.get("lastRunAdded") is not None:
        restock["lastRunAdded"] = restock_now["lastRunAdded"]
    return {
        "name": patch.get("name", current["name"]),
        "recipeSearchPlaces": patch.get(
            "recipeSearchPlaces", current["recipeSearchPlaces"]
        ),
        "preferences": {
            "constraints": changes.get("constraints", now["constraints"]),
            "budget": changes.get("budget", now["budget"]),
            "shoppingCadence": changes.get("shoppingCadence", now["shoppingCadence"]),
            "timezone": changes.get("timezone", now["timezone"]),
            "restock": restock,
            "socialReaders": now["socialReaders"],
        },
    }


def household_timezone(stored: str | None, owner: str | None) -> str:
    """The household's clock: its own timezone, else the owner's, else UTC."""
    if stored is not None and validate_tz(stored):
        return stored
    if owner is not None and validate_tz(owner):
        return owner
    return "UTC"


def config_to_wire(
    config: Mapping[str, Any], effective_timezone: str, plurals_same_food: bool
) -> dict[str, Any]:
    """``householdConfigToWire``: the config as the tools and REST answer it."""
    prefs = cast("dict[str, Any]", config["preferences"])
    restock = cast("dict[str, Any]", prefs["restock"])
    social = cast("dict[str, bool]", prefs["socialReaders"])
    return {
        "name": config["name"],
        "recipe_search_places": [
            {"name": p["name"], "kind": p["kind"], "url": p["url"]}
            for p in cast("list[dict[str, Any]]", config["recipeSearchPlaces"])
        ],
        "preferences": {
            "constraints": prefs["constraints"],
            "budget": prefs["budget"],
            "shopping_cadence": prefs["shoppingCadence"],
            "social_readers": {
                "tiktok": social["tiktok"],
                "facebook": social["facebook"],
            },
        },
        "timezone": prefs["timezone"],
        "effective_timezone": effective_timezone,
        "restock_enabled": restock["enabled"],
        "restock_weekday": restock["weekday"],
        "restock_time": restock["time"],
        "restock_last_run_on": restock["lastRunOn"],
        "plurals_same_food": plurals_same_food,
    }


def plurals_line(enabled: bool) -> str:
    return (
        "Plural names: treated as the same food."
        if enabled
        else "Plural names: kept as separate foods."
    )


def config_text(config: Mapping[str, Any]) -> str:
    """``get_household_config``'s text."""
    tz = config["effective_timezone"]
    if config["restock_enabled"]:
        day = cast("int", config["restock_weekday"])
        name: object = WEEKDAY_NAMES[day] if 0 <= day < len(WEEKDAY_NAMES) else day
        restock = f"Restock: on, {name} at {config['restock_time']} ({tz})"
    else:
        restock = "Restock: off"
    places = ", ".join(p["name"] for p in config["recipe_search_places"]) or "(none)"
    return (
        f"{config['name']}\nTimezone: {tz}\n{restock}\n"
        f"{plurals_line(config['plurals_same_food'])}\nPlaces: {places}"
    )


def updated_text(config: Mapping[str, Any]) -> str:
    """``update_household_config``'s text."""
    tz = config["effective_timezone"]
    restock = f"Restock on ({tz})" if config["restock_enabled"] else "Restock off"
    return (
        f"Updated {config['name']}. Timezone: {tz}. {restock}. "
        f"{plurals_line(config['plurals_same_food'])}"
    )


async def _stored_config(tx: Tx, household_id: str) -> dict[str, Any]:
    row = await repository.config_row(tx, household_id)
    if row is None:
        raise RuntimeError("Failed to load household config")
    return config_from_row(row)


async def _plurals(tx: Tx, household_id: str) -> bool:
    found = await repository.plurals_same_food(tx, household_id)
    if found is None:
        raise RuntimeError("Failed to load plurals_same_food")
    return found


async def _owner_timezone(actor: Actor, household_id: str) -> str | None:
    """``getHouseholdOwnerProfile``'s timezone, read as the caller."""
    members = await list_members(actor, household_id)
    owner = next((m for m in members if m["role"] == "owner"), None)
    if owner is None:
        return None
    return profile.timezone_of(await profile.get_profile(actor, str(owner["user_id"])))


async def timezone_defaulted(
    actor: Actor, household_id: str, stored: str | None
) -> bool:
    """Neither the household nor its owner has a valid zone, so its clock is UTC
    by default (Settings > Household says so)."""
    if stored is not None and validate_tz(stored):
        return False
    owner = await _owner_timezone(actor, household_id)
    return not (owner is not None and validate_tz(owner))


async def _wire(
    actor: Actor, household_id: str, config: Mapping[str, Any], plurals: bool
) -> dict[str, Any]:
    stored_tz = cast("str | None", config["preferences"]["timezone"])
    owner_tz = await _owner_timezone(actor, household_id)
    return config_to_wire(config, household_timezone(stored_tz, owner_tz), plurals)


async def config_wire(actor: Actor, household_id: str) -> dict[str, Any]:
    async with run(actor) as tx:
        config = await _stored_config(tx, household_id)
        plurals = await _plurals(tx, household_id)
    return await _wire(actor, household_id, config, plurals)


async def restock_last_run_added(actor: Actor, household_id: str) -> int | None:
    """How many grocery lines the last restock run added (``lastRunAdded``); None
    before a counted run."""
    async with run(actor) as tx:
        config = await _stored_config(tx, household_id)
    added = config["preferences"]["restock"].get("lastRunAdded")
    return added if isinstance(added, int) else None


async def _save_locked(
    tx: Tx, household_id: str, change: Callable[[dict[str, Any]], dict[str, Any]]
) -> dict[str, Any]:
    """``updateHouseholdConfigLocked``: read, change and write behind a lock on the
    household row, so two saves at once both land."""
    await repository.lock_household(tx, household_id)
    current = await _stored_config(tx, household_id)
    config = change(current)
    saved = await repository.update_config(
        tx,
        household_id,
        config["name"],
        json_stringify(config["recipeSearchPlaces"]),
        json_stringify(config["preferences"]),
    )
    if saved is None:
        raise RuntimeError("Failed to update household config")
    return config_from_row(saved)


async def update_config(
    actor: Actor, household_id: str, patch: Mapping[str, Any]
) -> dict[str, Any]:
    """Applies a parsed patch (``parse_config_patch``) and answers the new config."""
    async with run(actor) as tx:
        if touches_stored_config(patch):
            config = await _save_locked(
                tx, household_id, lambda current: merge_config(current, patch)
            )
        else:
            config = await _stored_config(tx, household_id)
        if "pluralsSameFood" in patch:
            plurals = await repository.set_plurals_same_food(
                tx, household_id, cast("bool", patch["pluralsSameFood"])
            )
            if plurals is None:
                raise RuntimeError("Failed to update plurals_same_food")
        else:
            plurals = await _plurals(tx, household_id)
    return await _wire(actor, household_id, config, plurals)


async def location(actor: Actor, household_id: str) -> str | None:
    async with run(actor) as tx:
        return await repository.location(tx, household_id)


async def set_location(actor: Actor, household_id: str, value: str) -> str | None:
    """``setHouseholdLocation``: trimmed, blank is none."""
    saved = js_trim(value) or None
    async with run(actor) as tx:
        await repository.set_location(tx, household_id, saved)
    return saved


async def set_social_reader(
    actor: Actor, household_id: str, reader: str, enabled: bool
) -> dict[str, Any]:
    def change(current: dict[str, Any]) -> dict[str, Any]:
        prefs = dict(current["preferences"])
        prefs["socialReaders"] = {**prefs["socialReaders"], reader: enabled}
        return {**current, "preferences": prefs}

    async with run(actor) as tx:
        config = await _save_locked(tx, household_id, change)
        plurals = await _plurals(tx, household_id)
    return await _wire(actor, household_id, config, plurals)


# ---- creating a household

CREATE_FIELDS_ERROR = "Enter a household name and your name."
ALREADY_IN_HOUSEHOLD = "You already belong to a household."
HOUSEHOLD_EXISTS = "This deploy already has its household. Ask its owner for an invite."


async def create_household(
    user_id: str, name: str, display_name: str, policy: accounts.SignupPolicy
) -> str:
    """``POST /create-household``: a signed-in person with no household starts one,
    as ``FOODABLE_SIGNUP_POLICY`` allows (``canSignUp``'s create mode): never a second
    household for a member; under closed and invite, only the deploy's first."""
    trimmed_name, trimmed_display = js_trim(name), js_trim(display_name)
    if not trimmed_name or not trimmed_display:
        raise _invalid(CREATE_FIELDS_ERROR)
    async with run(SystemActor()) as tx:
        if await repository.membership(tx, user_id) is not None:
            raise ApiError(Code.already_in_household, ALREADY_IN_HOUSEHOLD)
        if policy != "open" and await repository.any_household(tx):
            raise ApiError(Code.household_exists, HOUSEHOLD_EXISTS)
        try:
            async with tx.connection.transaction():
                created = await repository.create_household(
                    tx, user_id, trimmed_name, trimmed_display, policy == "open"
                )
        except psycopg.Error as error:
            lower = error_message(error).lower()
            if "already in a household" in lower:
                raise ApiError(
                    Code.already_in_household, ALREADY_IN_HOUSEHOLD
                ) from None
            if "household already exists" in lower:
                raise ApiError(Code.household_exists, HOUSEHOLD_EXISTS) from None
            raise
    if created is None:
        raise RuntimeError("Could not create the household.")
    return created


# ---- members

NOT_IN_HOUSEHOLD = "That person is not in this household."
NOT_CHANGEABLE = "That person is not a member you can change."
OWNER_NOT_REMOVABLE = "Only a member other than the owner can be removed."
LOGIN_IN_USE = "That login is already in use."
ROLE_OWNER_ONLY = "Only the owner can choose a role."
CHOOSE_ROLE = "Choose admin or member."
MEMBER_NAME_MAX_LENGTH = 80
NAME_TOO_LONG = f"Name must be at most {MEMBER_NAME_MAX_LENGTH} characters."
_USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{1,30}")


def chosen_role(value: object) -> Literal["admin", "member"]:
    """A role the owner chose: admin or member, else ``CHOOSE_ROLE``."""
    if value == "admin":
        return "admin"
    if value == "member":
        return "member"
    raise _invalid(CHOOSE_ROLE)


def _member(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "user_id": str(row["user_id"]),
        "display_name": row["display_name"],
        "role": row["role"],
    }


async def list_members(actor: Actor, household_id: str) -> list[dict[str, Any]]:
    async def read() -> list[dict[str, Any]]:
        async with run(actor) as tx:
            found = await repository.list_members(tx, household_id)
        return [_member(r) for r in found]

    # Read once for a person inside ``request_reads``; the members are shared, so
    # no caller changes one.
    return await request_reads.once_list(
        actor, household_id, request_reads.MEMBERS, read
    )


def members_text(members: Sequence[Mapping[str, Any]]) -> str:
    if not members:
        return "No household members."
    return "\n".join(
        f"{m['display_name']} ({m['role']}) [user_id: {m['user_id']}]" for m in members
    )


async def member_directory(actor: Actor, household_id: str) -> list[dict[str, Any]]:
    """The members with when each was last seen and their picture's version."""
    members = await list_members(actor, household_id)
    async with run(SystemActor()) as tx:
        seen = await repository.members_last_seen(tx, household_id)
    async with run(actor) as tx:
        pictures = await repository.avatar_versions(tx, household_id)
    return [
        {
            **m,
            "last_seen_at": seen.get(m["user_id"]),
            "avatar_updated_at": pictures.get(m["user_id"]),
        }
        for m in members
    ]


async def member_of(
    actor: Actor, household_id: str, user_id: str
) -> dict[str, Any] | None:
    """The person's row in ``household_id``, as the caller sees it."""
    async with run(actor) as tx:
        found = await repository.membership(tx, user_id, household_id)
    return None if found is None else _member(found)


@dataclass(frozen=True, slots=True)
class MemberDraft:
    display_name: str
    login_email: str
    password: str


def parse_member_input(display_name: str, login: str, password: str) -> MemberDraft:
    """``parseMemberInput`` for the one "Email or username" field: an ``@`` makes it
    an email; a username signs in as ``<username>@household.invalid``."""
    name = js_trim(display_name)
    if not name:
        raise _invalid("Enter a name.")
    if js_length(name) > MEMBER_NAME_MAX_LENGTH:
        raise _invalid(NAME_TOO_LONG)
    single = js_trim(login)
    if not single:
        raise _invalid("Enter an email or username.")
    if js_length(password) < accounts.MIN_PASSWORD_LENGTH:
        raise _invalid(
            f"Password must be at least {accounts.MIN_PASSWORD_LENGTH} characters."
        )
    lowered = single.lower()
    if "@" in single:
        if js_length(lowered) < 3:
            raise _invalid("Enter a valid email address.")
        email = lowered
    else:
        if not _USERNAME.fullmatch(lowered):
            raise _invalid("Enter a valid username.")
        email = f"{lowered}@household.invalid"
    return MemberDraft(name, email, password)


def _friendly_member_error(message: str) -> str:
    lower = message.lower()
    if "already in use" in lower:
        return LOGIN_IN_USE
    if "not a household member" in lower:
        return "You must be a household member to add people."
    return message


async def add_member(household_id: str, draft: MemberDraft, role: str) -> str:
    """Creates the login and adds them, as a member or an admin, in one transaction:
    a step that fails leaves no login behind. The caller checked that the viewer
    manages the household, and that only the owner chose a role. The password is
    hashed first, outside the transaction."""
    login = await accounts.prepare_login(draft.login_email, draft.password)
    async with run(SystemActor()) as tx:
        try:
            user_id = await accounts.insert_login(login)
        except ApiError as refused:
            if refused.code is Code.email_taken:
                raise ApiError(Code.email_taken, LOGIN_IN_USE) from None
            raise
        try:
            async with tx.connection.transaction():
                added = await repository.add_member(
                    tx, household_id, user_id, draft.display_name
                )
        except psycopg.Error as error:
            raise ApiError(
                Code.conflict, _friendly_member_error(error_message(error))
            ) from None
        if added is None:
            raise ApiError(Code.conflict, "Could not add the household member.")
        if role == "admin":
            # A database failure in the role step is a refusal, never the
            # database's words (TS answered the same); the whole add rolls back.
            try:
                changed = await repository.set_member_role(
                    tx, household_id, added, "admin"
                )
            except psycopg.Error:
                raise ApiError(
                    Code.conflict, "Could not add the household member."
                ) from None
            if not changed:
                raise ApiError(Code.conflict, NOT_CHANGEABLE)
    return added


def managed_target(
    owner_id: str,
    owner_role: str | None,
    target: Mapping[str, Any] | None,
    action: str,
) -> dict[str, Any]:
    """``checkManagedMember``: the owner acting on another person of the household."""
    allowed = can(owner_id, owner_role, action)
    if isinstance(allowed, Denied):
        raise ApiError(Code.forbidden, allowed.reason)
    if target is None:
        raise ApiError(Code.not_found, NOT_IN_HOUSEHOLD)
    aimed = can(
        owner_id, owner_role, action, Target(str(target["user_id"]), target["role"])
    )
    if isinstance(aimed, Denied):
        raise ApiError(Code.forbidden, aimed.reason)
    return dict(target)


async def set_role(household_id: str, user_id: str, role: str) -> None:
    """Admin or member, never the owner's row."""
    async with run(SystemActor()) as tx:
        if not await repository.set_member_role(tx, household_id, user_id, role):
            raise ApiError(Code.conflict, NOT_CHANGEABLE)


async def transfer_ownership(household_id: str, from_id: str, to_id: str) -> None:
    """Hands the owner role over; the old owner stays on as an admin. The database
    re-checks that ``from_id`` is the owner and ``to_id`` a member: a raced or stale
    hand-over it refuses is a conflict with its reason, as TS's ``memberActionError``
    shows it (``Failed to transfer ownership: …``)."""
    try:
        async with run(SystemActor()) as tx:
            await repository.transfer_ownership(tx, household_id, from_id, to_id)
    except DatabaseError as refused:
        raise ApiError(Code.conflict, str(refused)) from None


async def update_display_name(household_id: str, user_id: str, name: str) -> None:
    """The member's own name; a blank one changes nothing (the Account sheet)."""
    trimmed = js_trim(name)
    if js_length(trimmed) > MEMBER_NAME_MAX_LENGTH:
        raise _invalid(NAME_TOO_LONG)
    if not trimmed:
        return
    async with run(SystemActor()) as tx:
        await repository.update_display_name(tx, household_id, user_id, trimmed)


# ---- a person leaving


async def _remove_person(
    tx: Tx,
    user_id: str,
    hooks: Sequence[person_removal.NamedRemoval],
    lock: Callable[[Tx], Awaitable[None]] | None = None,
) -> None:
    await person_removal.run_removal(tx, user_id, hooks, lock)
    if not await repository.delete_user(tx, user_id):
        raise RuntimeError("Failed to delete user: User not found")


async def delete_account(
    user_id: str,
    household_id: str | None,
    hooks: Sequence[person_removal.NamedRemoval] | None = None,
    *,
    by_agent: bool = False,
) -> None:
    """The person's own account: their login and their own data, every domain's
    part, in one transaction as the person with their household set, as TS's tool
    runs ``deleteAllUserData``: a household-scoped hook sees the person's rows as
    it does when the owner removes them. An owner leaving hands the household to an
    admin, else the oldest member (the database's ``promote_household_owner_on_leave``).

    ``by_agent`` is the MCP tool: nothing can undo the deletion, so it raises
    ``AgentActionsDisabledError`` unless the household's switch and the person's own
    are both On, read in the same transaction before anything is removed."""
    found = person_removal.installed() if hooks is None else hooks
    async with run(UserActor(user_id, household_id)) as tx:
        if by_agent:
            refusal = (
                AgentActionsDisabledError("person_off")
                if household_id is None
                else await agent_switches_refusal(tx, household_id, user_id)
            )
            if refusal is not None:
                raise refusal
        await _remove_person(tx, user_id, found)


async def remove_member(
    household_id: str,
    user_id: str,
    hooks: Sequence[person_removal.NamedRemoval] | None = None,
) -> None:
    """The owner removing a member: as ``delete_account`` for them, as the system,
    once their member row (locked) shows they are in the household and not its
    owner."""
    found = person_removal.installed() if hooks is None else hooks

    async def lock_member(tx: Tx) -> None:
        role = await repository.lock_member(tx, household_id, user_id)
        if role is None or role == "owner":
            raise ApiError(Code.conflict, OWNER_NOT_REMOVABLE)

    async with run(SystemActor()) as tx:
        await _remove_person(tx, user_id, found, lock=lock_member)


PERSON_REMOVAL = person_removal.PersonRemoval(
    deletes=(
        # deleteAllUserData's steps for the household's tables, with its wording.
        # The tokens' foreign keys do not cascade, so the users row cannot go first.
        person_removal.person_rows("tool_analytics", "delete analytics"),
        # The goals are the nutrition domain's (which may give its own hook):
        # deleted here in TS's slot, before the profile, so the two servers lock
        # them in one order. Left to the users cascade, last, an api removal held
        # the profile and waited on goals TS held, and TS then waited on the profile.
        person_removal.person_rows("nutrition_goals", "delete goals"),
        person_removal.person_rows("oauth_tokens", "delete tokens"),
        person_removal.person_rows("refresh_tokens", "delete refresh tokens"),
        person_removal.person_rows("auth_codes", "delete auth codes"),
    )
)


# ---- invites

INVITE_TTL = timedelta(days=7)
_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I | re.A
)


def is_uuid(value: str) -> bool:
    return _UUID.fullmatch(value) is not None


def _invite(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "created_by": None if row["created_by"] is None else str(row["created_by"]),
        "created_at": str(row["created_at"]),
        "expires_at": str(row["expires_at"]),
        "used_at": None if row["used_at"] is None else str(row["used_at"]),
        "used_by": None if row["used_by"] is None else str(row["used_by"]),
    }


async def list_invites(actor: Actor, household_id: str) -> list[dict[str, Any]]:
    async with run(actor) as tx:
        found = await repository.list_invites(tx, household_id)
    return [_invite(r) for r in found]


async def create_invite(
    actor: Actor, household_id: str, created_by: str
) -> tuple[dict[str, Any], str]:
    """A new invite and its code; only the code's hash is stored, and the code
    works once, for 7 days (``sign_up_with_invite`` redeems it)."""
    code = base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=").decode()
    expires = profile.js_iso(clock.now() + INVITE_TTL)
    async with run(actor) as tx:
        row = await repository.insert_invite(
            tx, household_id, accounts.hash_invite_code(code), created_by, expires
        )
    if row is None:
        raise RuntimeError("Could not create invite.")
    return _invite(row), code


async def revoke_invite(actor: Actor, household_id: str, invite_id: str) -> bool:
    """An unused invite of the household; a malformed id names none."""
    if not is_uuid(invite_id):
        return False
    async with run(actor) as tx:
        return await repository.delete_unused_invite(tx, household_id, invite_id)


# ---- the household's bot token


async def rotate_token(household_id: str, issued_by: str | None) -> tuple[str, str]:
    """A new household token, replacing the old one; only its hash is stored."""
    token = HOUSEHOLD_TOKEN_PREFIX + base64.urlsafe_b64encode(
        secrets.token_bytes(32)
    ).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    try:
        async with run(SystemActor()) as tx:
            issued_at = await repository.rotate_token(
                tx, household_id, digest, issued_by
            )
    except psycopg.Error as error:
        raise RuntimeError(
            f"Failed to rotate household token: {error_message(error)}"
        ) from error
    if issued_at is None:
        raise RuntimeError("Failed to rotate household token: empty issued_at")
    return token, issued_at


# ---- member pictures (domain/avatar.ts)

AVATAR_MAX_BYTES = 65536
AVATAR_MAX_SIDE = 256
AVATAR_UPLOAD_LIMIT = 96 * 1024
AVATAR_TOO_LARGE = (
    f"Pictures must be {AVATAR_MAX_BYTES // 1024} KB or smaller. Pick a smaller "
    "one, or one your browser can shrink for you."
)
AVATAR_MESSAGES: Final[Mapping[str, str]] = {
    "empty": "Choose a picture to upload.",
    "too_large_bytes": "Pictures must be 64 KB or smaller.",
    "unsupported_type": "Use a JPEG, PNG or WebP picture.",
    "malformed": "That picture could not be read. Try another one.",
    "not_square": "Pictures must be square.",
    "too_large_dimensions": "Pictures must be 256 by 256 pixels or smaller.",
}
_PNG = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])


@dataclass(frozen=True, slots=True)
class AvatarRefusal:
    reason: str

    @property
    def message(self) -> str:
        return AVATAR_MESSAGES[self.reason]


def _tag(b: bytes, at: int, text: str) -> bool:
    return b[at : at + len(text)] == text.encode("ascii")


def _png_size(b: bytes) -> tuple[int, int] | None:
    if len(b) < 24 or not _tag(b, 12, "IHDR"):
        return None
    return int.from_bytes(b[16:20], "big"), int.from_bytes(b[20:24], "big")


def _jpeg_size(b: bytes) -> tuple[int, int] | None:
    i = 2
    while i < len(b):
        if b[i] != 0xFF:
            return None
        while i < len(b) and b[i] == 0xFF:
            i += 1
        if i >= len(b):
            return None
        marker = b[i]
        i += 1
        if marker in (0x00, 0x01) or 0xD0 <= marker <= 0xD8:
            continue
        if marker in (0xD9, 0xDA) or i + 2 > len(b):
            return None
        length = int.from_bytes(b[i : i + 2], "big")
        if length < 2:
            return None
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if i + 7 > len(b):
                return None
            height = int.from_bytes(b[i + 3 : i + 5], "big")
            width = int.from_bytes(b[i + 5 : i + 7], "big")
            return width, height
        i += length
    return None


def _webp_size(b: bytes) -> tuple[int, int] | None:
    if len(b) < 20:
        return None
    payload = 20
    if _tag(b, 12, "VP8 "):
        if len(b) < payload + 10:
            return None
        if b[payload + 3 : payload + 6] != b"\x9d\x01\x2a":
            return None
        width = int.from_bytes(b[payload + 6 : payload + 8], "little") & 0x3FFF
        height = int.from_bytes(b[payload + 8 : payload + 10], "little") & 0x3FFF
        return width, height
    if _tag(b, 12, "VP8L"):
        if len(b) < payload + 5 or b[payload] != 0x2F:
            return None
        bits = int.from_bytes(b[payload + 1 : payload + 5], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if _tag(b, 12, "VP8X"):
        if len(b) < payload + 10:
            return None
        width = int.from_bytes(b[payload + 4 : payload + 7], "little") + 1
        height = int.from_bytes(b[payload + 7 : payload + 10], "little") + 1
        return width, height
    return None


def validate_avatar(data: bytes) -> str | AvatarRefusal:
    """The picture's content type, read from its magic bytes and container header
    (nothing decodes pixels), or why it is refused."""
    if not data:
        return AvatarRefusal("empty")
    if len(data) > AVATAR_MAX_BYTES:
        return AvatarRefusal("too_large_bytes")
    if data[:8] == _PNG:
        content_type, size = "image/png", _png_size(data)
    elif data[:2] == b"\xff\xd8":
        content_type, size = "image/jpeg", _jpeg_size(data)
    elif _tag(data, 0, "RIFF") and _tag(data, 8, "WEBP"):
        content_type, size = "image/webp", _webp_size(data)
    else:
        return AvatarRefusal("unsupported_type")
    if size is None or size[0] <= 0 or size[1] <= 0:
        return AvatarRefusal("malformed")
    if size[0] != size[1]:
        return AvatarRefusal("not_square")
    if size[0] > AVATAR_MAX_SIDE:
        return AvatarRefusal("too_large_dimensions")
    return content_type


def avatar_etag(data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii")
    return f'"{digest[:22]}"'


async def avatar(
    actor: Actor, household_id: str, user_id: str
) -> dict[str, Any] | None:
    """A member's picture, scoped to the viewer's household: another household's id
    finds nothing."""
    if not is_uuid(user_id):
        return None
    async with run(actor) as tx:
        return await repository.avatar(tx, household_id, user_id)


async def set_avatar(
    actor: Actor, household_id: str, user_id: str, data: bytes
) -> dict[str, Any]:
    checked = validate_avatar(data)
    if isinstance(checked, AvatarRefusal):
        raise _invalid(checked.message)
    async with run(actor) as tx:
        saved = await repository.set_avatar(tx, household_id, user_id, checked, data)
    return {"content_type": saved["content_type"], "updated_at": saved["updated_at"]}


async def delete_avatar(actor: Actor, household_id: str, user_id: str) -> bool:
    async with run(actor) as tx:
        return await repository.delete_avatar(tx, household_id, user_id)


# ---- AI connections (db/tokens.ts)

UNKNOWN_APP_MARKER = "unknown"
CLIENT_ID_MAX = 200
CHOOSE_APP = "Choose an app to disconnect."
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


async def connections(user_id: str) -> list[dict[str, Any]]:
    """The apps the person has connected: live access tokens by app, oldest first.
    As the system: registered clients carry no per-member policy; the user id is
    the scope."""
    async with run(SystemActor()) as tx:
        found = await repository.connections(tx, user_id, profile.js_iso(clock.now()))
    return [
        {
            "client_id": r["client_id"],
            "client_name": r["client_name"],
            "first_connected_at": r["first_connected_at"],
            "last_used_at": r["last_used_at"],
        }
        for r in found
    ]


async def revoke_connection(user_id: str, client: str) -> int:
    """Disconnects one of the person's own apps: every access and refresh token and
    unspent code for it. ``unknown`` names the tokens with no recorded app."""
    chosen = js_trim(client)
    if not chosen or js_length(chosen) > CLIENT_ID_MAX or _CONTROL.search(chosen):
        raise _invalid(CHOOSE_APP)
    client_id = None if chosen == UNKNOWN_APP_MARKER else chosen
    async with run(SystemActor()) as tx:
        await lock_member_tokens(tx, user_id)
        return await repository.revoke_connection(tx, user_id, client_id)


# ---- agents' delete switches

SWITCH_OFF_REFUSAL = "Agents cannot delete while the household switch is off."


def household_switch(prefs: Any) -> bool:
    """``agentDestructiveAllowedFromJson``: on unless stored as false."""
    if not isinstance(prefs, dict):
        return True
    raw = cast("dict[str, Any]", prefs)
    return raw.get(repository.AGENTS_DESTRUCTIVE_ALLOWED_KEY) is not False


async def agent_permissions(
    actor: Actor, household_id: str, user_id: str
) -> dict[str, bool]:
    async with run(actor) as tx:
        prefs = await repository.preferences(tx, household_id)
        member = await repository.member_agents_can_delete(tx, household_id, user_id)
    return {"household_allowed": household_switch(prefs), "member_allowed": member}


async def set_household_switch(actor: Actor, household_id: str, allowed: bool) -> None:
    async with run(actor) as tx:
        prefs = await repository.set_agents_destructive_allowed(
            tx, household_id, allowed
        )
    if prefs is None:
        raise ApiError(Code.not_found, "Unknown household.")


async def set_member_switch(
    actor: Actor,
    household_id: str,
    user_id: str,
    role: str | None,
    allowed: bool,
) -> None:
    """The member's own switch. Turning it on while the owner's switch is off is
    refused, except for the owner, whose switch stays theirs to move."""
    if allowed and not can(user_id, role, "agents.household_switch").ok:
        async with run(actor) as tx:
            prefs = await repository.preferences(tx, household_id)
        if not household_switch(prefs):
            raise ApiError(Code.conflict, SWITCH_OFF_REFUSAL)
    async with run(SystemActor()) as tx:
        saved = await repository.set_member_agents_can_delete(
            tx, household_id, user_id, allowed
        )
    if saved is None:
        raise ApiError(Code.not_found, NOT_IN_HOUSEHOLD)


async def avatar_versions(tx: Tx, household_id: str) -> dict[str, str]:
    """Each member's picture version, for the shell's avatars."""
    return await repository.avatar_versions(tx, household_id)
