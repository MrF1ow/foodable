"""The ``profile`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens: ``tests/parity/goldens/<tool>.json`` and
``domains/profile/tool_schemas.json``), kept verbatim; the parity list check holds
them to the recording.
"""

from typing import ClassVar, Literal

from pydantic import BaseModel, Field

from foodable_api.core.js_text import PostgresText
from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import PersonArgs
from foodable_api.core.zod import Boolean

# ---- tool arguments


class GetProfileArgs(PersonArgs):
    pass


class SetTimezoneArgs(PersonArgs):
    timezone: str


class SetWeightUnitArgs(PersonArgs):
    NULLABLE: ClassVar[frozenset[str]] = frozenset({"unit"})

    unit: Literal["kg", "lb"] | None


class SetWidgetDisplayArgs(PersonArgs):
    enabled: Boolean


class SetAlcoholTrackingArgs(PersonArgs):
    enabled: Boolean
    drink_unit: Literal["us", "uk"] | None = None


# ---- REST


class ProfileOut(BaseModel):
    """A person's settings; each reads its default while unset."""

    user_id: str
    timezone: str | None
    preferred_weight_unit: Literal["kg", "lb"] | None
    widgets_enabled: bool
    alcohol_tracking_enabled: bool
    preferred_drink_unit: Literal["us", "uk"] | None
    hidden_nutrients: list[Literal["fiber", "sugar", "caffeine"]]
    theme: Literal["light", "dark"] | None
    # Optional so a client built before it existed still reads the answer.
    show_ai: bool = False


class NutrientHidden(BaseModel):
    """Whether one nutrient is hidden from the person's totals and goals."""

    hidden: bool


class ProfileUpdate(BaseModel):
    """The settings to change; a field left out is kept, ``null`` clears one that
    may be cleared."""

    timezone: PostgresText | None = Field(default=None, min_length=1)
    preferred_weight_unit: Literal["kg", "lb"] | None = None
    widgets_enabled: Boolean | None = None
    alcohol_tracking_enabled: Boolean | None = None
    preferred_drink_unit: Literal["us", "uk"] | None = None
    hidden_nutrients: list[Literal["fiber", "sugar", "caffeine"]] | None = None
    theme: Literal["light", "dark"] | None = None
    show_ai: Boolean | None = None


# ---- the recorded tool specs


GET_PROFILE_SPEC = tool_spec(
    "get_profile",
    title="Get Profile",
    description="Get the user's current settings in one call: timezone (plus local date and time), preferred weight unit, whether in-chat widgets are shown, and whether alcohol tracking is on — everything set_timezone, set_weight_unit, set_widget_display and set_alcohol_tracking each control. Prefer this over guessing a setting from context, and use it once instead of calling several separate settings tools when you need more than one.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                }
            },
            "required": ["user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                }
            },
        },
        "outputSchema": None,
    },
)


SET_TIMEZONE_SPEC = tool_spec(
    "set_timezone",
    title="Set Timezone",
    description="Set the user's IANA timezone (e.g. 'America/Los_Angeles', 'Europe/Berlin', 'Asia/Tokyo'). This controls which calendar day meals and water are grouped into — e.g. a meal logged at 11pm in LA counts on that LA day, not the next UTC day — and it is also how a logged_at with no UTC offset is placed on write, which is permanent: correcting the timezone later re-buckets nothing that is already stored. If the user hasn't set one yet and logs a meal or asks about 'today', offer to set it.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "timezone": {
                    "type": "string",
                    "description": "IANA timezone identifier (e.g. 'America/New_York'). Must be a valid tzdata name.",
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                },
            },
            "required": ["timezone", "user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "timezone": {
                    "type": "string",
                    "description": "IANA timezone identifier (e.g. 'America/New_York'). Must be a valid tzdata name.",
                },
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["timezone"],
        },
        "outputSchema": None,
    },
)


SET_WEIGHT_UNIT_SPEC = tool_spec(
    "set_weight_unit",
    title="Set Weight Unit",
    description="Set the user's preferred weight unit ('kg' or 'lb'), or pass null to clear it. This controls how weights are shown and how a bare number is interpreted when logging without an explicit unit. Stored weights are unaffected (they are canonical) — only display and default parsing change. While unset, logging requires an explicit unit and weights display in kg.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "unit": {
                    "anyOf": [
                        {"type": "string", "enum": ["kg", "lb"]},
                        {"type": "null"},
                    ],
                    "description": "Preferred weight unit: 'kg' or 'lb'. Pass null to clear the preference.",
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                },
            },
            "required": ["unit", "user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "unit": {
                    "anyOf": [
                        {"type": "string", "enum": ["kg", "lb"]},
                        {"type": "null"},
                    ],
                    "description": "Preferred weight unit: 'kg' or 'lb'. Pass null to clear the preference.",
                },
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["unit"],
        },
        "outputSchema": None,
    },
)


SET_WIDGET_DISPLAY_SPEC = tool_spec(
    "set_widget_display",
    title="Set Widget Display",
    description="Enable or disable the in-chat visual widgets (nutrition dashboard, goal progress, meal-logged rings, trends, weight charts). When disabled, the same tools still return their full text and data — just no rendered widget. Widgets are enabled by default. Note: hosts read the widget list when a session connects, so the change takes effect in new conversations; an already-open chat may keep showing widgets until it reconnects.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "true to show widgets (default), false for text-only responses with no widget.",
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                },
            },
            "required": ["enabled", "user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "true to show widgets (default), false for text-only responses with no widget.",
                },
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["enabled"],
        },
        "outputSchema": None,
    },
)


SET_ALCOHOL_TRACKING_SPEC = tool_spec(
    "set_alcohol_tracking",
    title="Set Alcohol Tracking",
    description="Turn alcohol tracking on or off for the user, and optionally choose whether drinks are counted in US standard drinks (14 g of ethanol) or UK units (7.9 g). Off by default. Alcohol grams passed to log_meal, update_meal or bulk_import_meals are stored either way — this setting controls whether alcohol is shown in meals, goals and progress. One exception, which matters BEFORE a backfill: the file importer (start_meal_import) skips the file's alcohol column entirely while tracking is off, because it will not write a figure the user was never shown for review — and re-importing the same file later does not backfill it. So if the user wants alcohol from an export, turn this on first. Offer it when the user asks to track drinking; do not enable it on your own initiative, and if they ask to stop seeing alcohol, disable it here rather than deleting their meals. The change is live immediately — the next tool call in this same conversation already honours it, with nothing to reconnect or restart.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "true to show alcohol in meals, goals and progress; false to hide it (stored values are kept either way).",
                },
                "drink_unit": {
                    "description": "Which standard drink to show alongside grams: 'us' (14 g per drink) or 'uk' (7.9 g per unit). Defaults to 'us' when never set. Ask the "
                    "user rather than inferring it from their language.",
                    "type": "string",
                    "enum": ["us", "uk"],
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                },
            },
            "required": ["enabled", "user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "true to show alcohol in meals, goals and progress; false to hide it (stored values are kept either way).",
                },
                "drink_unit": {
                    "description": "Which standard drink to show alongside grams: 'us' (14 g per drink) or 'uk' (7.9 g per unit). Defaults to 'us' when never set. Ask the "
                    "user rather than inferring it from their language.",
                    "type": "string",
                    "enum": ["us", "uk"],
                },
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["enabled"],
        },
        "outputSchema": None,
    },
)


GET_CURRENT_TIME_SPEC = tool_spec(
    "get_current_time",
    title="Get Current Time",
    description="Get the current date and time in the user's timezone, plus the UTC instant. Call this whenever you need to know what time it is for this user — to resolve 'today', 'this morning', 'an hour ago' or 'last Monday' into a real timestamp — instead of asking the user or guessing. Not needed to log something that is happening now: omit logged_at and the server stamps the current time itself.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                }
            },
            "required": ["user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                }
            },
        },
        "outputSchema": None,
    },
)
