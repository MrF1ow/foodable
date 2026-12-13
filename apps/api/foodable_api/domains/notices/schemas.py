"""The ``notices`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens), kept verbatim; the parity list check holds them to the recording.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import ToolArgs
from foodable_api.core.zod import Boolean, ZodString

type Str = Annotated[str, ZodString()]
type Kind = Literal[
    "allergens",
    "food_expiring",
    "running_low",
    "weigh_in_due",
    "recipe_changes",
    "week_plan_changes",
    "new_usuals",
]
type SubjectKind = Literal[
    "food", "recipe", "recipe_ingredient", "fridge_item", "grocery_line", "member"
]
MARK_READ_MAX_IDS = 200


def widget_meta(key: str) -> dict[str, Any]:
    """``uiMetaForKey``: the ``_meta`` a person with widgets on is sent."""
    uri = f"ui://widget/v2/{key}.html"
    return {"ui": {"resourceUri": uri}, "openai/outputTemplate": uri}


# ---- tool arguments


class ListNoticesArgs(ToolArgs):
    bucket: Literal["all", "personal", "household"] | None = None
    include_snoozed: Boolean | None = None


class DismissNoticeArgs(ToolArgs):
    notification_id: Str | None = None
    scope: Literal["me", "everyone"] | None = None
    code: Str | None = None
    subject_kind: SubjectKind | None = None
    subject_id: Str | None = None
    related_id: Str | None = None


class SnoozeNoticeArgs(ToolArgs):
    notification_id: Str
    until: Str


class GetHouseholdDigestArgs(ToolArgs):
    week_of: Str | None = None


class MarkNoticesReadArgs(ToolArgs):
    notification_ids: (
        Annotated[list[Str], Field(min_length=1, max_length=MARK_READ_MAX_IDS)]
        | Literal["all"]
    )


# ---- shared by the tools and REST


class NotificationSubject(BaseModel):
    kind: str
    id: str


class Notification(BaseModel):
    """One stored notification as the tools and the routes send it
    (``notificationToWire``)."""

    id: str
    kind: Kind
    bucket: Literal["personal", "household"]
    message: str
    created_at: str
    read: bool
    snoozed_until: str | None
    can_dismiss_for_everyone: bool
    subject: NotificationSubject | None
    open: str


class Inbox(BaseModel):
    """The person's inbox (Notifications page): unread count, today's and earlier
    rows, and what is snoozed."""

    unread: int
    today: list[Notification]
    earlier: list[Notification]
    snoozed: list[Notification]


class InboxQuery(BaseModel):
    bucket: Literal["all", "personal", "household"] = "all"


class DismissRequest(BaseModel):
    scope: Literal["me", "everyone"] = "me"


class SnoozeRequest(BaseModel):
    until: Literal["tomorrow", "week"]


class MarkReadRequest(BaseModel):
    notification_ids: (
        Annotated[list[str], Field(min_length=1, max_length=MARK_READ_MAX_IDS)]
        | Literal["all"]
    )


class Changed(BaseModel):
    """How many rows an action changed."""

    changed: int


class MarkDismissRequest(BaseModel):
    """A data-quality mark dismissed for the household (``POST /notices/dismiss``)."""

    code: str
    subject_kind: SubjectKind
    subject_id: str
    related_id: str | None = None


class KeepSeparateRequest(BaseModel):
    """A possible-duplicate pair kept separate (Settings > Saved > Possible
    duplicates): the two foods, as the pair names them."""

    subject_id: str
    related_id: str


class MarkDismissed(BaseModel):
    dismissed: bool


class NoticeActRequest(BaseModel):
    """The food the notice is about (``subject_id`` of the one-tap form)."""

    subject_id: str


class NoticeActed(BaseModel):
    """``added``: ``count`` lines went on the list (a food short in two kinds of unit
    adds two), and ``check_names`` are the foods whose stock could not be counted,
    added at the recipe's amount. ``gone``: the notice is no longer open (done,
    dismissed, not this household's) and nothing was written."""

    status: Literal["added", "gone"]
    name: str | None
    count: int
    check_names: list[str]


# ---- the recorded tool specs


_LIST_NOTICES_SCHEMAS: dict[str, Any] = {
    "inputSchema": {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            "bucket": {"type": "string", "enum": ["all", "personal", "household"]},
            "include_snoozed": {"type": "boolean"},
        },
    },
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "count": {"type": "number"},
            "notifications": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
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
                        "bucket": {"type": "string", "enum": ["personal", "household"]},
                        "message": {"type": "string"},
                        "created_at": {"type": "string"},
                        "read": {"type": "boolean"},
                        "snoozed_until": {"type": ["string", "null"]},
                        "can_dismiss_for_everyone": {"type": "boolean"},
                        "subject": {
                            "anyOf": [
                                {
                                    "type": "object",
                                    "properties": {
                                        "kind": {"type": "string"},
                                        "id": {"type": "string"},
                                    },
                                    "required": ["kind", "id"],
                                    "additionalProperties": False,
                                },
                                {"type": "null"},
                            ]
                        },
                        "open": {"type": "string"},
                    },
                    "required": [
                        "id",
                        "kind",
                        "bucket",
                        "message",
                        "created_at",
                        "read",
                        "snoozed_until",
                        "can_dismiss_for_everyone",
                        "subject",
                        "open",
                    ],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["count", "notifications"],
        "additionalProperties": False,
    },
}
LIST_NOTICES_SPEC = tool_spec(
    "list_notices",
    title="List Notifications",
    description="List the acting person's notification inbox, newest first. count is the unread across both buckets; bucket only narrows the list. Snoozed ones are left out unless include_snoozed. Each carries its notification_id, whether the person may dismiss it for everyone, and its app path. Allergen notifications cannot be dismissed or snoozed: they clear when the cause is fixed. Data-quality marks on a recipe or food are in get_recipe and get_food, not here.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_LIST_NOTICES_SCHEMAS,
    user=_LIST_NOTICES_SCHEMAS,
)

_DISMISS_NOTICE_SCHEMAS: dict[str, Any] = {
    "inputSchema": {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            "notification_id": {"type": "string"},
            "scope": {"type": "string", "enum": ["me", "everyone"]},
            "code": {"type": "string"},
            "subject_kind": {
                "type": "string",
                "enum": [
                    "food",
                    "recipe",
                    "recipe_ingredient",
                    "fridge_item",
                    "grocery_line",
                    "member",
                ],
            },
            "subject_id": {"type": "string"},
            "related_id": {"type": "string"},
        },
    },
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"dismissed": {"type": "boolean"}},
        "required": ["dismissed"],
        "additionalProperties": False,
    },
}
DISMISS_NOTICE_SPEC = tool_spec(
    "dismiss_notice",
    title="Dismiss Notification",
    description='Dismiss a notification, only after the person agrees. Pass notification_id from list_notices with scope "me" (the default: leaves only your inbox) or "everyone" (owner or admin, household ones: leaves every inbox; recorded in Settings \u203a AI connections, undoable there for 24 hours unless someone has changed their copy since). A data-quality mark from get_recipe, get_food or add_missing_to_groceries (preview) is dismissed for the household with the fields in its dismiss: code, subject_kind, subject_id, and related_id whenever it is not null (the other food of a pair, or what the dismissal is held for).',
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_DISMISS_NOTICE_SCHEMAS,
    user=_DISMISS_NOTICE_SCHEMAS,
)

_SNOOZE_NOTICE_SCHEMAS: dict[str, Any] = {
    "inputSchema": {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            "notification_id": {"type": "string"},
            "until": {"type": "string"},
        },
        "required": ["notification_id", "until"],
    },
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "snoozed": {"type": "boolean"},
            "snoozed_until": {"type": ["string", "null"]},
            "for_everyone": {"type": "boolean"},
        },
        "required": ["snoozed", "snoozed_until", "for_everyone"],
        "additionalProperties": False,
    },
}
SNOOZE_NOTICE_SPEC = tool_spec(
    "snooze_notice",
    title="Snooze Notification",
    description='Hide a notification until later, only after the person agrees. until is "tomorrow" (9:00 household time), "week", or an exact time like 2026-12-01T08:30 (household time unless it carries an offset; at most a year ahead). A member snoozes their own copy; an owner or admin snoozing a household one snoozes it for everyone, recorded and undoable for 24 hours in Settings \u203a AI connections unless someone has changed their copy since.',
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_SNOOZE_NOTICE_SCHEMAS,
    user=_SNOOZE_NOTICE_SCHEMAS,
)

_MARK_NOTICES_READ_SCHEMAS: dict[str, Any] = {
    "inputSchema": {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            "notification_ids": {
                "anyOf": [
                    {
                        "minItems": 1,
                        "maxItems": 200,
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    {"type": "string", "const": "all"},
                ]
            }
        },
        "required": ["notification_ids"],
    },
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"marked_read": {"type": "number"}},
        "required": ["marked_read"],
        "additionalProperties": False,
    },
}
MARK_NOTICES_READ_SPEC = tool_spec(
    "mark_notices_read",
    title="Mark Notifications Read",
    description='Mark the acting person\'s notifications read: notification_ids (from list_notices) or "all" for every unread one.',
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_MARK_NOTICES_READ_SCHEMAS,
    user=_MARK_NOTICES_READ_SCHEMAS,
)

_GET_HOUSEHOLD_DIGEST_SCHEMAS: dict[str, Any] = {
    "inputSchema": {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            "week_of": {
                "description": "Last day of the 7-day window (YYYY-MM-DD). Defaults to today in the household timezone.",
                "type": "string",
            }
        },
    },
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "timezone": {"type": "string"},
            "today": {"type": "string"},
            "window": {
                "type": "object",
                "properties": {"from": {"type": "string"}, "to": {"type": "string"}},
                "required": ["from", "to"],
                "additionalProperties": False,
            },
            "expiring": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "fridge_item_id": {"type": "string"},
                        "display_name": {"type": "string"},
                        "expires_on": {"type": "string"},
                        "quantity_amount": {"type": "number"},
                        "quantity_unit": {"type": "string"},
                        "days_left": {"type": "number"},
                    },
                    "required": [
                        "fridge_item_id",
                        "display_name",
                        "expires_on",
                        "quantity_amount",
                        "quantity_unit",
                        "days_left",
                    ],
                    "additionalProperties": False,
                },
            },
            "ran_out": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "movement_id": {"type": "string"},
                        "food_id": {"type": "string"},
                        "display_name": {"type": "string"},
                        "at": {"type": "string"},
                        "reason": {
                            "type": "string",
                            "enum": ["cook", "eat", "discard", "adjust", "purchase"],
                        },
                    },
                    "required": [
                        "movement_id",
                        "food_id",
                        "display_name",
                        "at",
                        "reason",
                    ],
                    "additionalProperties": False,
                },
            },
            "members": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "member_id": {"type": "string"},
                        "display_name": {"type": "string"},
                        "days_logged": {"type": "number"},
                        "window_days": {"type": "number"},
                        "avg_calories": {"type": "number"},
                        "calorie_target": {
                            "oneOf": [
                                {
                                    "type": "object",
                                    "properties": {
                                        "kind": {"type": "string", "const": "full"},
                                        "value": {"type": "number"},
                                        "averaged": {"type": "boolean"},
                                    },
                                    "required": ["kind", "value", "averaged"],
                                    "additionalProperties": False,
                                },
                                {
                                    "type": "object",
                                    "properties": {
                                        "kind": {"type": "string", "const": "partial"},
                                        "covered": {"type": "number"},
                                        "total": {"type": "number"},
                                    },
                                    "required": ["kind", "covered", "total"],
                                    "additionalProperties": False,
                                },
                                {
                                    "type": "object",
                                    "properties": {
                                        "kind": {"type": "string", "const": "none"}
                                    },
                                    "required": ["kind"],
                                    "additionalProperties": False,
                                },
                            ]
                        },
                        "avg_protein_g": {"type": "number"},
                        "protein_target": {
                            "oneOf": [
                                {
                                    "type": "object",
                                    "properties": {
                                        "kind": {"type": "string", "const": "full"},
                                        "value": {"type": "number"},
                                        "averaged": {"type": "boolean"},
                                    },
                                    "required": ["kind", "value", "averaged"],
                                    "additionalProperties": False,
                                },
                                {
                                    "type": "object",
                                    "properties": {
                                        "kind": {"type": "string", "const": "partial"},
                                        "covered": {"type": "number"},
                                        "total": {"type": "number"},
                                    },
                                    "required": ["kind", "covered", "total"],
                                    "additionalProperties": False,
                                },
                                {
                                    "type": "object",
                                    "properties": {
                                        "kind": {"type": "string", "const": "none"}
                                    },
                                    "required": ["kind"],
                                    "additionalProperties": False,
                                },
                            ]
                        },
                        "best_day": {
                            "anyOf": [
                                {
                                    "type": "object",
                                    "properties": {
                                        "date": {"type": "string"},
                                        "calories": {"type": "number"},
                                        "calorie_goal": {"type": ["number", "null"]},
                                    },
                                    "required": ["date", "calories", "calorie_goal"],
                                    "additionalProperties": False,
                                },
                                {"type": "null"},
                            ]
                        },
                        "roughest_day": {
                            "anyOf": [
                                {
                                    "type": "object",
                                    "properties": {
                                        "date": {"type": "string"},
                                        "calories": {"type": "number"},
                                        "calorie_goal": {"type": ["number", "null"]},
                                    },
                                    "required": ["date", "calories", "calorie_goal"],
                                    "additionalProperties": False,
                                },
                                {"type": "null"},
                            ]
                        },
                        "summary": {"type": "string"},
                        "days": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "date": {"type": "string"},
                                    "calories": {"type": "number"},
                                    "protein_g": {"type": "number"},
                                    "calorie_goal": {"type": ["number", "null"]},
                                    "protein_goal": {"type": ["number", "null"]},
                                    "calorie_grade": {
                                        "type": "string",
                                        "enum": [
                                            "on_target",
                                            "under",
                                            "over",
                                            "no_goal",
                                            "no_data",
                                        ],
                                    },
                                },
                                "required": [
                                    "date",
                                    "calories",
                                    "protein_g",
                                    "calorie_goal",
                                    "protein_goal",
                                    "calorie_grade",
                                ],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": [
                        "member_id",
                        "display_name",
                        "days_logged",
                        "window_days",
                        "avg_calories",
                        "calorie_target",
                        "avg_protein_g",
                        "protein_target",
                        "best_day",
                        "roughest_day",
                        "summary",
                        "days",
                    ],
                    "additionalProperties": False,
                },
            },
            "suggestions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "food_id": {"type": "string"},
                        "display_name": {"type": "string"},
                        "store_id": {"type": "string"},
                        "quantity_amount": {"type": "number"},
                        "quantity_unit": {"type": "string"},
                        "source": {"type": "string", "enum": ["restock", "usual"]},
                    },
                    "required": [
                        "food_id",
                        "display_name",
                        "store_id",
                        "quantity_amount",
                        "quantity_unit",
                        "source",
                    ],
                    "additionalProperties": False,
                },
            },
            "text": {"type": "string"},
        },
        "required": [
            "timezone",
            "today",
            "window",
            "expiring",
            "ran_out",
            "members",
            "suggestions",
            "text",
        ],
        "additionalProperties": False,
    },
}
GET_HOUSEHOLD_DIGEST_SPEC = tool_spec(
    "get_household_digest",
    title="Get Household Digest",
    description="Weekly household digest: expiring fridge items, what ran out, each visible member's nutrition vs per-day goals, and suggested grocery lines. Optional week_of (YYYY-MM-DD) is the last day of the 7-day window; defaults to today in the household timezone.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_GET_HOUSEHOLD_DIGEST_SCHEMAS,
    user=_GET_HOUSEHOLD_DIGEST_SCHEMAS,
)


class DismissalKeys(BaseModel):
    """Every notice the household dismissed, as one key string each
    (``dismissalKeyString``), newest first."""

    keys: list[str]
