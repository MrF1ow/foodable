"""The ``weight`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens), kept verbatim; the parity list check holds them to the recording.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from foodable_api.core.js_text import PostgresText
from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import NutritionWriteArgs, PersonArgs
from foodable_api.core.zod import CoerceNumber, ZodString

# ---- tool arguments


class LogWeightArgs(NutritionWriteArgs):
    weight: Annotated[float, CoerceNumber(gt=0)]
    unit: Literal["kg", "lb"] | None = None
    logged_at: str | None = None
    notes: str | None = None
    idempotency_key: Annotated[str, ZodString(min=1, max=255)] | None = None


class GetWeightArgs(PersonArgs):
    date: str | None = None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None


class UpdateWeightArgs(NutritionWriteArgs):
    id: str
    # Given as null, it is Number(null), 0, and refused as zod refuses it.
    weight: Annotated[float | None, CoerceNumber(gt=0)] = None
    unit: Literal["kg", "lb"] | None = None
    logged_at: str | None = None
    notes: str | None = None


class DeleteWeightArgs(NutritionWriteArgs):
    id: str


# ---- REST


class WeightEntry(BaseModel):
    id: str
    user_id: str
    weight_g: int
    logged_at: str
    notes: str | None
    created_at: str
    idempotency_key: str | None


class WeightList(BaseModel):
    """A person's weigh-ins for one local day, or a range of days, with the unit
    they read weights in (their preference, else kg), a page at a time:
    ``next_cursor`` is set while entries follow."""

    start: str
    end: str
    unit: Literal["kg", "lb"]
    entries: list[WeightEntry]
    next_cursor: str | None


class WeightCreate(BaseModel):
    weight: Annotated[float, CoerceNumber(gt=0)]
    unit: Literal["kg", "lb"] | None = None
    logged_at: PostgresText | None = None
    notes: PostgresText | None = None
    idempotency_key: PostgresText | None = Field(
        default=None, min_length=1, max_length=255
    )


class WeightUpdate(BaseModel):
    weight: Annotated[float | None, CoerceNumber(gt=0)] = None
    unit: Literal["kg", "lb"] | None = None
    logged_at: PostgresText | None = None
    notes: PostgresText | None = None


# ---- the recorded tool specs


LOG_WEIGHT_SPEC = tool_spec(
    "log_weight",
    title="Log Weight",
    description="Log a body-weight measurement. Provide the number in `weight` and its `unit` ('kg' or 'lb'); if you omit the unit, the user's saved preference is used, and if they have no preference set yet the call fails asking you to specify one. IMPORTANT: do NOT convert units yourself — pass the value in whatever unit the user stated and set `unit` accordingly. The server stores weight canonically and converts as needed. Multiple weigh-ins per day are allowed.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "weight": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Body weight value, in `unit` (> 0).",
                },
                "unit": {
                    "description": "Unit of the weight value. Defaults to the user's preferred weight unit.",
                    "type": "string",
                    "enum": ["kg", "lb"],
                },
                "logged_at": {
                    "description": 'When this actually happened (defaults to now). Accepts a full ISO 8601 timestamp with an offset or Z ("2026-01-05T08:30:00+02:00"), an '
                    'offset-less local time ("2026-01-05T08:30"), or a bare date ("2026-01-05", anchored at local noon). Offset-less values are resolved in '
                    "the user's saved timezone, so pass the local time exactly as the user gives it and do NOT convert it to UTC yourself. Do NOT ask the "
                    "user what time it is. If you don't know the current date or time, omit this field entirely and the server stamps the entry with the "
                    "current time. Only supply it for an entry that happened at some other moment, and call get_current_time if you need the user's local "
                    "clock to work that moment out.",
                    "type": "string",
                },
                "notes": {
                    "description": "Optional notes (e.g. 'morning, fasted', 'after workout').",
                    "type": "string",
                },
                "idempotency_key": {
                    "description": "Optional stable key for safe retries. You normally don't need to set this: when omitted, the server derives a stable key from the "
                    "entry content (including logged_at), so replaying the identical call returns the original entry instead of duplicating it. Pass a "
                    "UUID only to force-override that behavior.",
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 255,
                },
                "target_member": {
                    "description": "Only the person you act for; another member is refused.",
                    "type": "string",
                    "minLength": 1,
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                },
            },
            "required": ["weight", "user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "weight": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Body weight value, in `unit` (> 0).",
                },
                "unit": {
                    "description": "Unit of the weight value. Defaults to the user's preferred weight unit.",
                    "type": "string",
                    "enum": ["kg", "lb"],
                },
                "logged_at": {
                    "description": 'When this actually happened (defaults to now). Accepts a full ISO 8601 timestamp with an offset or Z ("2026-01-05T08:30:00+02:00"), an '
                    'offset-less local time ("2026-01-05T08:30"), or a bare date ("2026-01-05", anchored at local noon). Offset-less values are resolved in '
                    "the user's saved timezone, so pass the local time exactly as the user gives it and do NOT convert it to UTC yourself. Do NOT ask the "
                    "user what time it is. If you don't know the current date or time, omit this field entirely and the server stamps the entry with the "
                    "current time. Only supply it for an entry that happened at some other moment, and call get_current_time if you need the user's local "
                    "clock to work that moment out.",
                    "type": "string",
                },
                "notes": {
                    "description": "Optional notes (e.g. 'morning, fasted', 'after workout').",
                    "type": "string",
                },
                "idempotency_key": {
                    "description": "Optional stable key for safe retries. You normally don't need to set this: when omitted, the server derives a stable key from the "
                    "entry content (including logged_at), so replaying the identical call returns the original entry instead of duplicating it. Pass a "
                    "UUID only to force-override that behavior.",
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 255,
                },
                "target_member": {
                    "description": "Only the person you act for; another member is refused.",
                    "type": "string",
                    "minLength": 1,
                },
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["weight"],
        },
        "outputSchema": None,
    },
)


GET_WEIGHT_SPEC = tool_spec(
    "get_weight",
    title="Get Weight",
    description="Get weight entries in the user's preferred unit. Omit date/from/to for today; pass date for one local day; pass from and to (inclusive, YYYY-MM-DD) for a range (grouped by day with each day's average). Do not mix date with from/to.",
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
                "date": {
                    "description": "Single local day (YYYY-MM-DD). Defaults to today.",
                    "type": "string",
                },
                "from": {
                    "description": "Range start (YYYY-MM-DD), inclusive. Requires to.",
                    "type": "string",
                },
                "to": {
                    "description": "Range end (YYYY-MM-DD), inclusive. Requires from.",
                    "type": "string",
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                },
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
                "date": {
                    "description": "Single local day (YYYY-MM-DD). Defaults to today.",
                    "type": "string",
                },
                "from": {
                    "description": "Range start (YYYY-MM-DD), inclusive. Requires to.",
                    "type": "string",
                },
                "to": {
                    "description": "Range end (YYYY-MM-DD), inclusive. Requires from.",
                    "type": "string",
                },
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
        },
        "outputSchema": None,
    },
)


UPDATE_WEIGHT_SPEC = tool_spec(
    "update_weight",
    title="Update Weight Entry",
    description="Update fields of an existing weight entry. Provide `unit` alongside `weight` (defaults to the user's preferred unit); do NOT convert units yourself.",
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
                "id": {
                    "type": "string",
                    "description": "UUID of the weight entry to update",
                },
                "weight": {
                    "description": "New weight value, in `unit`.",
                    "type": "number",
                    "exclusiveMinimum": 0,
                },
                "unit": {
                    "description": "Unit of the weight value. Defaults to the user's preferred weight unit.",
                    "type": "string",
                    "enum": ["kg", "lb"],
                },
                "logged_at": {
                    "description": 'When the weight was measured. Accepts a full ISO 8601 timestamp with an offset or Z ("2026-01-05T08:30:00+02:00"), an offset-less local '
                    'time ("2026-01-05T08:30"), or a bare date ("2026-01-05", anchored at local noon). Offset-less values are resolved in the user\'s saved '
                    "timezone, so pass the local time exactly as the user gives it and do NOT convert it to UTC yourself.",
                    "type": "string",
                },
                "notes": {"type": "string"},
                "target_member": {
                    "description": "Only the person you act for; another member is refused.",
                    "type": "string",
                    "minLength": 1,
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                },
            },
            "required": ["id", "user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "UUID of the weight entry to update",
                },
                "weight": {
                    "description": "New weight value, in `unit`.",
                    "type": "number",
                    "exclusiveMinimum": 0,
                },
                "unit": {
                    "description": "Unit of the weight value. Defaults to the user's preferred weight unit.",
                    "type": "string",
                    "enum": ["kg", "lb"],
                },
                "logged_at": {
                    "description": 'When the weight was measured. Accepts a full ISO 8601 timestamp with an offset or Z ("2026-01-05T08:30:00+02:00"), an offset-less local '
                    'time ("2026-01-05T08:30"), or a bare date ("2026-01-05", anchored at local noon). Offset-less values are resolved in the user\'s saved '
                    "timezone, so pass the local time exactly as the user gives it and do NOT convert it to UTC yourself.",
                    "type": "string",
                },
                "notes": {"type": "string"},
                "target_member": {
                    "description": "Only the person you act for; another member is refused.",
                    "type": "string",
                    "minLength": 1,
                },
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["id"],
        },
        "outputSchema": None,
    },
)


DELETE_WEIGHT_SPEC = tool_spec(
    "delete_weight",
    title="Delete Weight Entry",
    description="Delete a weight log entry by ID.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "UUID of the weight entry to delete",
                },
                "target_member": {
                    "description": "Only the person you act for; another member is refused.",
                    "type": "string",
                    "minLength": 1,
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                },
            },
            "required": ["id", "user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "UUID of the weight entry to delete",
                },
                "target_member": {
                    "description": "Only the person you act for; another member is refused.",
                    "type": "string",
                    "minLength": 1,
                },
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["id"],
        },
        "outputSchema": None,
    },
)
