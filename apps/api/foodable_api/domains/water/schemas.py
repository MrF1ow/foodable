"""The ``water`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens), kept verbatim; the parity list check holds them to the recording.
"""

from typing import Annotated

from pydantic import BaseModel, Field

from foodable_api.core.js_text import PostgresText
from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import NutritionWriteArgs, PersonArgs
from foodable_api.core.zod import INT4_MAX, CoerceNumber, ZodString

# ---- tool arguments


class LogWaterArgs(NutritionWriteArgs):
    amount_ml: Annotated[int, CoerceNumber(int=True, gt=0)]
    logged_at: str | None = None
    notes: str | None = None
    idempotency_key: Annotated[str, ZodString(min=1, max=255)] | None = None


class GetWaterArgs(PersonArgs):
    date: str | None = None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None


class DeleteWaterArgs(NutritionWriteArgs):
    id: str


# ---- REST


class WaterEntry(BaseModel):
    id: str
    user_id: str
    amount_ml: int
    logged_at: str
    notes: str | None
    created_at: str
    idempotency_key: str | None


class WaterDay(BaseModel):
    """A person's water for one local day, or a range of days, a page at a time:
    ``total_ml`` is the whole range's, ``next_cursor`` is set while entries
    follow."""

    start: str
    end: str
    total_ml: int
    entries: list[WaterEntry]
    next_cursor: str | None


class WaterCreate(BaseModel):
    # The column is an int4: a larger amount is refused here, not by Postgres.
    amount_ml: Annotated[int, CoerceNumber(int=True, gt=0, le=INT4_MAX)]
    logged_at: PostgresText | None = None
    notes: PostgresText | None = None
    idempotency_key: PostgresText | None = Field(
        default=None, min_length=1, max_length=255
    )


# ---- the recorded tool specs


LOG_WATER_SPEC = tool_spec(
    "log_water",
    title="Log Water",
    description="Log a hydration entry in milliliters. If the user gives a volume in another unit (cups, oz, liters), convert it: 1 cup = 240 ml, 1 fl oz = 30 ml, 1 L = 1000 ml. If only 'a glass' is mentioned, ask for the size or assume 250 ml and confirm.",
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
                "amount_ml": {
                    "type": "integer",
                    "exclusiveMinimum": 0,
                    "maximum": 9007199254740991,
                    "description": "Amount in milliliters (integer, > 0).",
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
                    "description": "Optional notes (e.g. 'tea', 'post-workout').",
                    "type": "string",
                },
                "idempotency_key": {
                    "description": "Optional stable key for safe retries. You normally don't need to set this: when omitted, the server derives a stable key from the "
                    "entry content (including logged_at), so replaying the identical call returns the original entry instead of duplicating it. Pass a "
                    "UUID only to force-override that behavior. Do NOT reuse a key for genuinely different sips.",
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
            "required": ["amount_ml", "user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "amount_ml": {
                    "type": "integer",
                    "exclusiveMinimum": 0,
                    "maximum": 9007199254740991,
                    "description": "Amount in milliliters (integer, > 0).",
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
                    "description": "Optional notes (e.g. 'tea', 'post-workout').",
                    "type": "string",
                },
                "idempotency_key": {
                    "description": "Optional stable key for safe retries. You normally don't need to set this: when omitted, the server derives a stable key from the "
                    "entry content (including logged_at), so replaying the identical call returns the original entry instead of duplicating it. Pass a "
                    "UUID only to force-override that behavior. Do NOT reuse a key for genuinely different sips.",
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
            "required": ["amount_ml"],
        },
        "outputSchema": None,
    },
)


GET_WATER_SPEC = tool_spec(
    "get_water",
    title="Get Water",
    description="Get water intake total and entries. Omit date/from/to for today; pass date for one local day; pass from and to (inclusive, YYYY-MM-DD) for a range. Do not mix date with from/to.",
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


DELETE_WATER_SPEC = tool_spec(
    "delete_water",
    title="Delete Water Entry",
    description="Delete a water log entry by ID.",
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
                    "description": "UUID of the water entry to delete",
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
                    "description": "UUID of the water entry to delete",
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
