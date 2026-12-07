"""The ``settings`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens, ``domains/notices/tool_schemas.json``), kept verbatim; the parity
list check holds them to the recording.
"""

from typing import Any, Literal

from pydantic import BaseModel

from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import ToolArgs
from foodable_api.core.zod import Boolean

type Kind = Literal[
    "allergens",
    "food_expiring",
    "running_low",
    "weigh_in_due",
    "recipe_changes",
    "week_plan_changes",
    "new_usuals",
]

# ---- tool arguments


class GetNotificationSettingsArgs(ToolArgs):
    pass


class SetNotificationSettingsArgs(ToolArgs):
    kind: Kind
    enabled: Boolean


# ---- shared by the tools and REST


class NotificationSetting(BaseModel):
    """What a person gets for one kind: the default unless they chose."""

    kind: Kind
    label: str
    enabled: bool
    can_turn_off: bool


class NotificationSettings(BaseModel):
    settings: list[NotificationSetting]


class NotificationSettingUpdate(BaseModel):
    enabled: Boolean


# ---- the recorded tool specs


_GET_NOTIFICATION_SETTINGS_SCHEMAS: dict[str, Any] = {
    "inputSchema": {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {},
    },
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "settings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": [
                                "allergens",
                                "food_expiring",
                                "running_low",
                                "weigh_in_due",
                                "recipe_changes",
                                "week_plan_changes",
                                "new_usuals",
                            ],
                        },
                        "label": {"type": "string"},
                        "enabled": {"type": "boolean"},
                        "can_turn_off": {"type": "boolean"},
                    },
                    "required": ["kind", "label", "enabled", "can_turn_off"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["settings"],
        "additionalProperties": False,
    },
}
GET_NOTIFICATION_SETTINGS_SPEC = tool_spec(
    "get_notification_settings",
    title="Get Notification Settings",
    description="Which kinds of notification the acting person gets. Allergens is always on.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_GET_NOTIFICATION_SETTINGS_SCHEMAS,
    user=_GET_NOTIFICATION_SETTINGS_SCHEMAS,
)


_SET_NOTIFICATION_SETTINGS_SCHEMAS: dict[str, Any] = {
    "inputSchema": {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            "kind": {
                "type": "string",
                "enum": [
                    "allergens",
                    "food_expiring",
                    "running_low",
                    "weigh_in_due",
                    "recipe_changes",
                    "week_plan_changes",
                    "new_usuals",
                ],
            },
            "enabled": {"type": "boolean"},
        },
        "required": ["kind", "enabled"],
    },
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "enum": [
                    "allergens",
                    "food_expiring",
                    "running_low",
                    "weigh_in_due",
                    "recipe_changes",
                    "week_plan_changes",
                    "new_usuals",
                ],
            },
            "label": {"type": "string"},
            "enabled": {"type": "boolean"},
            "can_turn_off": {"type": "boolean"},
        },
        "required": ["kind", "label", "enabled", "can_turn_off"],
        "additionalProperties": False,
    },
}
SET_NOTIFICATION_SETTINGS_SPEC = tool_spec(
    "set_notification_settings",
    title="Set Notification Settings",
    description="Turn one kind of notification on or off for the acting person, only after they agree. An off kind is hidden from the inbox and, for what other people do, not recorded. Allergens cannot be turned off.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_SET_NOTIFICATION_SETTINGS_SCHEMAS,
    user=_SET_NOTIFICATION_SETTINGS_SCHEMAS,
)
