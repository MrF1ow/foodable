"""The ``household`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens, ``domains/household/tool_schemas.json``), kept verbatim; the parity
list check holds them to the recording.
"""

from typing import Annotated, Any, ClassVar, Literal, cast

from pydantic import BaseModel, Field, PlainValidator, field_validator
from pydantic_core import PydanticCustomError

from foodable_api.core.js_text import PostgresText, has_lone_surrogate, postgres_text
from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import ToolArgs
from foodable_api.core.zod import Boolean, ZodNumber, ZodString

type Role = Literal["owner", "admin", "member"]
type ManagedRole = Literal["admin", "member"]
# A role a request chose: documented as ``ManagedRole`` but taken as sent, so the
# route refuses a bad one after its permission check, as TS does
# (``service.chosen_role``). A plain alias, so the contract names ``ManagedRole``.
ChosenRole = Annotated[
    Any, PlainValidator(lambda value: value, json_schema_input_type=ManagedRole)
]
type PlaceKind = Literal["grocery", "recipe_site", "meal_kit", "other"]
type SocialReader = Literal["tiktok", "facebook"]

# ---- tool arguments


class ListMembersArgs(ToolArgs):
    pass


class GetHouseholdConfigArgs(ToolArgs):
    pass


class RecipePlaceArg(ToolArgs):
    NULLABLE: ClassVar[frozenset[str]] = frozenset({"url"})

    name: Annotated[str, ZodString()]
    kind: PlaceKind
    url: Annotated[str, ZodString()] | None = None


class PreferencesArg(ToolArgs):
    NULLABLE: ClassVar[frozenset[str]] = frozenset({"budget", "shopping_cadence"})

    constraints: list[Annotated[str, ZodString()]] | None = None
    budget: Annotated[str, ZodString()] | None = None
    shopping_cadence: Annotated[str, ZodString()] | None = None


class UpdateHouseholdConfigArgs(ToolArgs):
    """``update_household_config``'s arguments; also the body of
    ``PATCH /api/v1/household/settings``. Only the keys sent are read
    (``model_dump(exclude_unset=True)``), as zod's output carries only those."""

    NULLABLE: ClassVar[frozenset[str]] = frozenset({"timezone"})

    name: Annotated[str, ZodString(min=1)] | None = None
    recipe_search_places: list[RecipePlaceArg] | None = None
    preferences: PreferencesArg | None = None
    timezone: Annotated[str, ZodString()] | None = None
    restock_enabled: Boolean | None = None
    restock_weekday: ZodNumber | None = None
    restock_time: Annotated[str, ZodString()] | None = None
    plurals_same_food: Boolean | None = None


class DeleteAccountArgs(ToolArgs):
    confirm: Boolean


# ---- shared by the tools and REST


class Member(BaseModel):
    user_id: str
    display_name: str
    role: Role


class MemberList(BaseModel):
    members: list[Member]


class RecipePlace(BaseModel):
    name: str
    kind: PlaceKind
    url: str | None


class SocialReaders(BaseModel):
    tiktok: bool
    facebook: bool


class Preferences(BaseModel):
    constraints: list[str]
    budget: str | None
    shopping_cadence: str | None
    social_readers: SocialReaders


class HouseholdConfig(BaseModel):
    """The household's settings as ``get_household_config`` answers them."""

    name: str
    recipe_search_places: list[RecipePlace]
    preferences: Preferences
    timezone: str | None
    effective_timezone: str
    restock_enabled: bool
    restock_weekday: int
    restock_time: str
    restock_last_run_on: str | None
    plurals_same_food: bool


# ---- REST only


class HouseholdCreate(BaseModel):
    household_name: PostgresText
    display_name: PostgresText


class HouseholdCreated(BaseModel):
    household_id: str


class HouseholdSettings(HouseholdConfig):
    """The config with the household's location (the weather and season line),
    and whether its clock is UTC only because no zone is set anywhere."""

    location: str | None
    timezone_defaulted: bool
    # Grocery lines the last restock run added; null when no counted run yet.
    restock_last_run_added: int | None = None


def _storable(value: object, json_text: bool) -> None:
    """Refuses a NUL in any text of ``value`` (a string, a list, a nested arguments
    model), as ``PostgresText`` does; with ``json_text``, a lone surrogate too: jsonb
    cannot hold its escape, where a text column stores it as U+FFFD."""
    if isinstance(value, str):
        postgres_text(value)
        if json_text and has_lone_surrogate(value):
            raise PydanticCustomError(
                "postgres_text", "Text cannot hold a lone surrogate"
            )
    elif isinstance(value, list):
        for item in cast("list[object]", value):
            _storable(item, json_text)
    elif isinstance(value, BaseModel):
        for item in value.__dict__.values():
            _storable(item, json_text)


# The tool's arguments stay as TS's tool takes them (a NUL or a lone surrogate answers
# what TS answers, recorded in the goldens and probed); the REST body refuses a NUL in
# any text as ``PostgresText`` does, and a lone surrogate in the text stored as jsonb
# (the places and the preferences).
class HouseholdSettingsUpdate(UpdateHouseholdConfigArgs):
    __doc__ = UpdateHouseholdConfigArgs.__doc__

    NULLABLE: ClassVar[frozenset[str]] = frozenset({"timezone", "location"})

    location: PostgresText | None = None

    @field_validator("name", "timezone", "restock_time")
    @classmethod
    def _postgres_text(cls, value: Any) -> Any:
        _storable(value, json_text=False)
        return value

    @field_validator("recipe_search_places", "preferences")
    @classmethod
    def _json_text(cls, value: Any) -> Any:
        _storable(value, json_text=True)
        return value


class SocialReaderUpdate(BaseModel):
    enabled: Boolean
    confirm: Boolean = False


class MemberDetail(Member):
    last_seen_at: str | None
    avatar_updated_at: str | None


class MemberDirectory(BaseModel):
    members: list[MemberDetail]


class MemberCreate(BaseModel):
    """Add member: a name, one login (an email, or a username), a password, and
    (the owner only) a role."""

    display_name: PostgresText
    login: PostgresText
    # Hashed, never stored as text: TS takes any password, so this does too.
    password: str
    role: ChosenRole | None = None


class MemberCreated(BaseModel):
    user_id: str
    role: ManagedRole


class MemberSelfUpdate(BaseModel):
    display_name: PostgresText | None = None


class RoleUpdate(BaseModel):
    role: ChosenRole


class Invite(BaseModel):
    id: str
    created_by: str | None
    created_at: str
    expires_at: str
    used_at: str | None
    used_by: str | None


class InviteList(BaseModel):
    invites: list[Invite]


class InviteCreated(BaseModel):
    invite: Invite
    code: str = Field(description="Shown once: the code is stored only as a hash.")


class TokenRotated(BaseModel):
    token: str = Field(description="Shown once: the token is stored only as a hash.")
    issued_at: str


class AvatarSaved(BaseModel):
    content_type: str
    updated_at: str


class AiConnection(BaseModel):
    client_id: str | None
    client_name: str | None
    first_connected_at: str
    last_used_at: str | None


class AiConnectionList(BaseModel):
    connections: list[AiConnection]


class AgentPermissions(BaseModel):
    household_allowed: bool = Field(
        description="The owner's switch: whether agents may delete at all."
    )
    member_allowed: bool = Field(
        description="The signed-in member's switch for the agents they connected."
    )


class AgentPermissionsUpdate(BaseModel):
    household_allowed: Boolean | None = None
    member_allowed: Boolean | None = None


# ---- the recorded tool specs

_LIST_MEMBERS_SCHEMAS: dict[str, Any] = {
    "inputSchema": {"type": "object", "properties": {}},
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "members": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "user_id": {"type": "string"},
                        "display_name": {"type": "string"},
                        "role": {
                            "type": "string",
                            "enum": ["owner", "admin", "member"],
                        },
                    },
                    "required": ["user_id", "display_name", "role"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["members"],
        "additionalProperties": False,
    },
}

LIST_MEMBERS_SPEC = tool_spec(
    "list_members",
    title="List Household Members",
    description="List household members as user_id, display_name, and role. A household bot token and any household member may call this. Person tools on a household token require user_id set to one of these ids.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_LIST_MEMBERS_SCHEMAS,
    user=_LIST_MEMBERS_SCHEMAS,
)


_GET_HOUSEHOLD_CONFIG_SCHEMAS: dict[str, Any] = {
    "inputSchema": {"type": "object", "properties": {}},
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "recipe_search_places": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "kind": {
                            "type": "string",
                            "enum": ["grocery", "recipe_site", "meal_kit", "other"],
                        },
                        "url": {"type": ["string", "null"]},
                    },
                    "required": ["name", "kind", "url"],
                    "additionalProperties": False,
                },
            },
            "preferences": {
                "type": "object",
                "properties": {
                    "constraints": {"type": "array", "items": {"type": "string"}},
                    "budget": {"type": ["string", "null"]},
                    "shopping_cadence": {"type": ["string", "null"]},
                },
                "required": ["constraints", "budget", "shopping_cadence"],
                "additionalProperties": False,
            },
            "timezone": {"type": ["string", "null"]},
            "effective_timezone": {"type": "string"},
            "restock_enabled": {"type": "boolean"},
            "restock_weekday": {"type": "number"},
            "restock_time": {"type": "string"},
            "restock_last_run_on": {"type": ["string", "null"]},
            "plurals_same_food": {"type": "boolean"},
        },
        "required": [
            "name",
            "recipe_search_places",
            "preferences",
            "timezone",
            "effective_timezone",
            "restock_enabled",
            "restock_weekday",
            "restock_time",
            "restock_last_run_on",
            "plurals_same_food",
        ],
        "additionalProperties": False,
    },
}

GET_HOUSEHOLD_CONFIG_SPEC = tool_spec(
    "get_household_config",
    title="Get Household Config",
    description="Read the household name, recipe search places, shared preferences, IANA timezone, effective timezone, restock schedule (enabled, weekday, local time, last run date), and whether singular and plural food names count as one food. A household bot token and any household member may call this. Writes are household-scoped, not a person user_id.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_GET_HOUSEHOLD_CONFIG_SCHEMAS,
    user=_GET_HOUSEHOLD_CONFIG_SCHEMAS,
)


_UPDATE_HOUSEHOLD_CONFIG_SCHEMAS: dict[str, Any] = {
    "inputSchema": {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "recipe_search_places": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "kind": {
                            "type": "string",
                            "enum": ["grocery", "recipe_site", "meal_kit", "other"],
                        },
                        "url": {"type": ["string", "null"]},
                    },
                    "required": ["name", "kind"],
                },
            },
            "preferences": {
                "type": "object",
                "properties": {
                    "constraints": {"type": "array", "items": {"type": "string"}},
                    "budget": {"type": ["string", "null"]},
                    "shopping_cadence": {"type": ["string", "null"]},
                },
            },
            "timezone": {
                "description": "IANA timezone for the household, e.g. Europe/Kyiv. null means same as the owner.",
                "type": ["string", "null"],
            },
            "restock_enabled": {"type": "boolean"},
            "restock_weekday": {"type": "number"},
            "restock_time": {
                "description": "HH:MM, 24-hour, household local time",
                "type": "string",
            },
            "plurals_same_food": {
                "description": "When true, singular and plural names (Egg / Eggs) resolve to one food.",
                "type": "boolean",
            },
        },
    },
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "recipe_search_places": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "kind": {
                            "type": "string",
                            "enum": ["grocery", "recipe_site", "meal_kit", "other"],
                        },
                        "url": {"type": ["string", "null"]},
                    },
                    "required": ["name", "kind", "url"],
                    "additionalProperties": False,
                },
            },
            "preferences": {
                "type": "object",
                "properties": {
                    "constraints": {"type": "array", "items": {"type": "string"}},
                    "budget": {"type": ["string", "null"]},
                    "shopping_cadence": {"type": ["string", "null"]},
                },
                "required": ["constraints", "budget", "shopping_cadence"],
                "additionalProperties": False,
            },
            "timezone": {"type": ["string", "null"]},
            "effective_timezone": {"type": "string"},
            "restock_enabled": {"type": "boolean"},
            "restock_weekday": {"type": "number"},
            "restock_time": {"type": "string"},
            "restock_last_run_on": {"type": ["string", "null"]},
            "plurals_same_food": {"type": "boolean"},
        },
        "required": [
            "name",
            "recipe_search_places",
            "preferences",
            "timezone",
            "effective_timezone",
            "restock_enabled",
            "restock_weekday",
            "restock_time",
            "restock_last_run_on",
            "plurals_same_food",
        ],
        "additionalProperties": False,
    },
}

UPDATE_HOUSEHOLD_CONFIG_SPEC = tool_spec(
    "update_household_config",
    title="Update Household Config",
    description="Merge household name, recipe search places, shared preferences, timezone, restock schedule (restock_enabled, restock_weekday 0\u20136, restock_time HH:MM), or plurals_same_food (whether Egg and Eggs count as one food). Only the household owner, an admin, or the household bot may call this. Places are labels only, not a recipe table.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_UPDATE_HOUSEHOLD_CONFIG_SCHEMAS,
    user=_UPDATE_HOUSEHOLD_CONFIG_SCHEMAS,
)


_DELETE_ACCOUNT_SCHEMAS: dict[str, Any] = {
    "inputSchema": {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            "confirm": {
                "type": "boolean",
                "description": "Must be true to confirm deletion. Always ask the user for explicit confirmation before setting this to true.",
            }
        },
        "required": ["confirm"],
    },
    "outputSchema": None,
}

DELETE_ACCOUNT_SPEC = tool_spec(
    "delete_account",
    title="Delete Account",
    description="Permanently delete the user's account and all associated data (meals, tokens, auth). This action is irreversible. Always confirm with the user before calling this tool. Shared household data (fridge, grocery, recipes, foods) stays. If the user owns the household, ownership passes to an admin, or else the member with the oldest account; mention that before confirming, and suggest they hand ownership to someone under Settings \u203a Household first if they prefer.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    household=_DELETE_ACCOUNT_SCHEMAS,
    user=_DELETE_ACCOUNT_SCHEMAS,
)
