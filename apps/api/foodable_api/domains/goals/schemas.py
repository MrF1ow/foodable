"""The ``goals`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens), kept verbatim; the parity list check holds them to the recording.
"""

from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, Field

from foodable_api.core.js_text import PostgresText
from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import NutritionWriteArgs, PersonArgs
from foodable_api.core.zod import Boolean, CoerceNumber
from foodable_api.domains.weight.service import (
    MAX_PLAUSIBLE_WEIGHT_G,
    MIN_PLAUSIBLE_WEIGHT_G,
)

MAX_CALORIES = 20_000
MAX_GOAL_G = 9_999.99
MAX_GOAL_MG = 99_999.99
# The web form's water ceiling: the largest value its integer column holds.
MAX_WATER_ML = 2_147_483_647

type GoalG = Annotated[float, CoerceNumber(ge=0, le=MAX_GOAL_G)]

# ---- tool arguments


class SetNutritionGoalsArgs(NutritionWriteArgs):
    NULLABLE: ClassVar[frozenset[str]] = frozenset(
        {
            "daily_calories",
            "daily_protein_g",
            "daily_carbs_g",
            "daily_fat_g",
            "daily_fiber_g",
            "daily_sugar_g",
            "daily_alcohol_g",
            "daily_caffeine_mg",
            "daily_water_ml",
            "target_weight",
            "goal_name",
            "goal_note",
        }
    )

    daily_calories: Annotated[float, CoerceNumber(ge=0, le=MAX_CALORIES)] | None = None
    daily_protein_g: GoalG | None = None
    daily_carbs_g: GoalG | None = None
    daily_fat_g: GoalG | None = None
    daily_fiber_g: GoalG | None = None
    daily_sugar_g: GoalG | None = None
    daily_alcohol_g: GoalG | None = None
    daily_caffeine_mg: Annotated[float, CoerceNumber(ge=0, le=MAX_GOAL_MG)] | None = (
        None
    )
    daily_water_ml: Annotated[float, CoerceNumber()] | None = None
    target_weight: Annotated[float, CoerceNumber(gt=0)] | None = None
    unit: Literal["kg", "lb"] | None = None
    date: str | None = None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    clear: Boolean | None = None
    goal_name: str | None = None
    goal_note: str | None = None


class GetGoalProgressArgs(PersonArgs):
    date: str | None = None


# ---- REST


class Goals(BaseModel):
    """A person's standing daily goals: calories, macros and water are targets to
    reach; sugar, alcohol and caffeine limits to stay under (0 is a real limit).
    Null is not set."""

    daily_calories: float | None
    daily_protein_g: float | None
    daily_carbs_g: float | None
    daily_fat_g: float | None
    daily_fiber_g: float | None
    daily_sugar_g: float | None
    daily_alcohol_g: float | None
    daily_caffeine_mg: float | None
    daily_water_ml: float | None
    target_weight_g: float | None
    goal_name: str | None
    goal_note: str | None
    goals_set_on: str | None


class GoalsUpdate(BaseModel):
    """The standing goals to change: only the fields sent change, null clears one.
    At least one daily target must be left (a floor of 0 is none, a limit of 0
    is one). Changing a target records today as the day the goals were set."""

    daily_calories: Annotated[float, Field(ge=0, le=MAX_CALORIES)] | None = None
    daily_protein_g: Annotated[float, Field(ge=0, le=MAX_GOAL_G)] | None = None
    daily_carbs_g: Annotated[float, Field(ge=0, le=MAX_GOAL_G)] | None = None
    daily_fat_g: Annotated[float, Field(ge=0, le=MAX_GOAL_G)] | None = None
    daily_fiber_g: Annotated[float, Field(ge=0, le=MAX_GOAL_G)] | None = None
    daily_sugar_g: Annotated[float, Field(ge=0, le=MAX_GOAL_G)] | None = None
    daily_alcohol_g: Annotated[float, Field(ge=0, le=MAX_GOAL_G)] | None = None
    daily_caffeine_mg: Annotated[float, Field(ge=0, le=MAX_GOAL_MG)] | None = None
    daily_water_ml: Annotated[float, Field(ge=0, le=MAX_WATER_ML)] | None = None
    target_weight_g: (
        Annotated[float, Field(ge=MIN_PLAUSIBLE_WEIGHT_G, le=MAX_PLAUSIBLE_WEIGHT_G)]
        | None
    ) = None
    goal_name: PostgresText | None = None
    goal_note: PostgresText | None = None


class GoalDay(BaseModel):
    """One day's override of the standing targets (null keeps the standing one)."""

    date: str
    daily_calories: float | None
    daily_protein_g: float | None
    daily_carbs_g: float | None
    daily_fat_g: float | None
    daily_fiber_g: float | None
    daily_sugar_g: float | None
    daily_alcohol_g: float | None
    daily_caffeine_mg: float | None
    daily_water_ml: float | None


class GoalsView(BaseModel):
    """The standing goals (null before any are set), and those that apply on
    ``date`` (the day's override laid over them)."""

    goals: Goals | None
    date: str
    for_date: Goals | None


# ---- the recorded tool specs


SET_NUTRITION_GOALS_SPEC = tool_spec(
    "set_nutrition_goals",
    title="Set Nutrition Goals",
    description="Set the user's daily calorie and macro targets and target body weight. Pass only the fields you want to update — omitted fields keep their previous value. Pass null to clear a target. Calories, protein, carbs, fat, fiber and water are targets to REACH; sugar, alcohol and caffeine are limits to STAY UNDER, and progress against them is worded accordingly. For a limit, 0 is a real value ('none at all'), not 'unset'. Omit date, from and to to change the standing defaults; pass date for one calendar day, or from and to (inclusive, YYYY-MM-DD) for a per-day override on each day in the range, at most 92 days per call. Pass clear: true with a date or range to remove those overrides and fall back to the defaults. With clear: true and no date, from or to, every per-day override goes, on any day (targets, name and note only by null). Clearing overrides (clear) or a set target (null) is recorded and undoable for 24 hours, and refused when agent deletes are off for the household or the person, or aimed at another person's goals. goal_name (at most 40 characters) and goal_note (at most 280) label the standing goals; they apply to the defaults only, an omitted one keeps its stored value, and null or blank clears it. Saving any target also records today (in the user's timezone) as the day the goals were set; changing only the name or note leaves that day alone. Targets are the user's own choice; this is not medical or dietary advice.",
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
                "daily_calories": {
                    "description": "Daily calorie target (kcal). Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 20000},
                        {"type": "null"},
                    ],
                },
                "daily_protein_g": {
                    "description": "Daily protein target (grams). Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_carbs_g": {
                    "description": "Daily carbs target (grams). Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_fat_g": {
                    "description": "Daily fat target (grams). Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_fiber_g": {
                    "description": "Daily fiber target (grams), treated as a minimum to reach. Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_sugar_g": {
                    "description": "Daily TOTAL sugar limit (grams), treated as a maximum to stay under. Total sugars include sugar naturally present in fruit and milk, not only added sugar — say so when the user sets one, since public guidance figures usually refer to ADDED sugar and are therefore a much lower number. Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_alcohol_g": {
                    "description": "Daily alcohol limit in grams of pure ethanol, treated as a maximum to stay under. One US standard drink is 14 g, one UK unit is 7.9 g. Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_caffeine_mg": {
                    "description": "Daily caffeine limit in MILLIGRAMS, treated as a maximum to stay under. Reference points to offer when the user has no figure in mind: the EFSA and FDA ceiling for healthy adults is 400 mg/day and 200 mg in pregnancy, and a 240 ml brewed coffee is about 95 mg — so 400 mg is roughly four cups. 0 is a real limit meaning none at all, not 'unset'. Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 99999.99},
                        {"type": "null"},
                    ],
                },
                "daily_water_ml": {
                    "description": "Daily water target (milliliters). Null to clear.",
                    "type": ["number", "null"],
                },
                "target_weight": {
                    "description": "Target body weight in `unit` (defaults to the user's preferred weight unit). Null to clear.",
                    "anyOf": [
                        {"type": "number", "exclusiveMinimum": 0},
                        {"type": "null"},
                    ],
                },
                "unit": {
                    "description": "Unit for target_weight. Defaults to the user's preferred weight unit.",
                    "type": "string",
                    "enum": ["kg", "lb"],
                },
                "date": {
                    "description": "Calendar day (YYYY-MM-DD) to override instead of the defaults. Do not combine with from or to.",
                    "type": "string",
                },
                "from": {
                    "description": "Start of an inclusive override range (YYYY-MM-DD). Requires to.",
                    "type": "string",
                },
                "to": {
                    "description": "End of an inclusive override range (YYYY-MM-DD). Requires from.",
                    "type": "string",
                },
                "clear": {
                    "description": "When true, remove per-day overrides for date or from/to and fall back to the defaults. With no date, from or to: every override, on any day.",
                    "type": "boolean",
                },
                "goal_name": {
                    "description": 'Name for the standing goals, at most 40 characters (for example "Recomp"). Omit to keep the stored name; null or blank to clear it. Defaults only, not per-day overrides.',
                    "type": ["string", "null"],
                },
                "goal_note": {
                    "description": "Short note beside the goal name, at most 280 characters. Omit to keep it; null or blank to clear it. Defaults only.",
                    "type": ["string", "null"],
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
            "required": ["user_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["default", "days"]},
                "days": {"type": "array", "items": {"type": "string"}},
                "goals": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "calories": {"type": ["number", "null"]},
                                "protein_g": {"type": ["number", "null"]},
                                "carbs_g": {"type": ["number", "null"]},
                                "fat_g": {"type": ["number", "null"]},
                                "fiber_g": {"type": ["number", "null"]},
                                "sugar_g": {"type": ["number", "null"]},
                                "alcohol_g": {"type": ["number", "null"]},
                                "caffeine_mg": {"type": ["number", "null"]},
                                "water_ml": {"type": ["number", "null"]},
                                "goal_name": {"type": ["string", "null"]},
                                "goal_note": {"type": ["string", "null"]},
                                "goals_set_on": {"type": ["string", "null"]},
                            },
                            "required": [
                                "calories",
                                "protein_g",
                                "carbs_g",
                                "fat_g",
                                "fiber_g",
                                "sugar_g",
                                "alcohol_g",
                                "caffeine_mg",
                                "water_ml",
                                "goal_name",
                                "goal_note",
                                "goals_set_on",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "target_weight": {"type": ["number", "null"]},
                "weight_unit": {"type": "string", "enum": ["kg", "lb"]},
            },
            "required": ["scope", "days", "goals", "target_weight", "weight_unit"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "daily_calories": {
                    "description": "Daily calorie target (kcal). Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 20000},
                        {"type": "null"},
                    ],
                },
                "daily_protein_g": {
                    "description": "Daily protein target (grams). Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_carbs_g": {
                    "description": "Daily carbs target (grams). Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_fat_g": {
                    "description": "Daily fat target (grams). Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_fiber_g": {
                    "description": "Daily fiber target (grams), treated as a minimum to reach. Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_sugar_g": {
                    "description": "Daily TOTAL sugar limit (grams), treated as a maximum to stay under. Total sugars include sugar naturally present in fruit and milk, not only added sugar — say so when the user sets one, since public guidance figures usually refer to ADDED sugar and are therefore a much lower number. Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_alcohol_g": {
                    "description": "Daily alcohol limit in grams of pure ethanol, treated as a maximum to stay under. One US standard drink is 14 g, one UK unit is 7.9 g. Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 9999.99},
                        {"type": "null"},
                    ],
                },
                "daily_caffeine_mg": {
                    "description": "Daily caffeine limit in MILLIGRAMS, treated as a maximum to stay under. Reference points to offer when the user has no figure in mind: the EFSA and FDA ceiling for healthy adults is 400 mg/day and 200 mg in pregnancy, and a 240 ml brewed coffee is about 95 mg — so 400 mg is roughly four cups. 0 is a real limit meaning none at all, not 'unset'. Null to clear.",
                    "anyOf": [
                        {"type": "number", "minimum": 0, "maximum": 99999.99},
                        {"type": "null"},
                    ],
                },
                "daily_water_ml": {
                    "description": "Daily water target (milliliters). Null to clear.",
                    "type": ["number", "null"],
                },
                "target_weight": {
                    "description": "Target body weight in `unit` (defaults to the user's preferred weight unit). Null to clear.",
                    "anyOf": [
                        {"type": "number", "exclusiveMinimum": 0},
                        {"type": "null"},
                    ],
                },
                "unit": {
                    "description": "Unit for target_weight. Defaults to the user's preferred weight unit.",
                    "type": "string",
                    "enum": ["kg", "lb"],
                },
                "date": {
                    "description": "Calendar day (YYYY-MM-DD) to override instead of the defaults. Do not combine with from or to.",
                    "type": "string",
                },
                "from": {
                    "description": "Start of an inclusive override range (YYYY-MM-DD). Requires to.",
                    "type": "string",
                },
                "to": {
                    "description": "End of an inclusive override range (YYYY-MM-DD). Requires from.",
                    "type": "string",
                },
                "clear": {
                    "description": "When true, remove per-day overrides for date or from/to and fall back to the defaults. With no date, from or to: every override, on any day.",
                    "type": "boolean",
                },
                "goal_name": {
                    "description": 'Name for the standing goals, at most 40 characters (for example "Recomp"). Omit to keep the stored name; null or blank to clear it. Defaults only, not per-day overrides.',
                    "type": ["string", "null"],
                },
                "goal_note": {
                    "description": "Short note beside the goal name, at most 280 characters. Omit to keep it; null or blank to clear it. Defaults only.",
                    "type": ["string", "null"],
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
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["default", "days"]},
                "days": {"type": "array", "items": {"type": "string"}},
                "goals": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "calories": {"type": ["number", "null"]},
                                "protein_g": {"type": ["number", "null"]},
                                "carbs_g": {"type": ["number", "null"]},
                                "fat_g": {"type": ["number", "null"]},
                                "fiber_g": {"type": ["number", "null"]},
                                "sugar_g": {"type": ["number", "null"]},
                                "alcohol_g": {"type": ["number", "null"]},
                                "caffeine_mg": {"type": ["number", "null"]},
                                "water_ml": {"type": ["number", "null"]},
                                "goal_name": {"type": ["string", "null"]},
                                "goal_note": {"type": ["string", "null"]},
                                "goals_set_on": {"type": ["string", "null"]},
                            },
                            "required": [
                                "calories",
                                "protein_g",
                                "carbs_g",
                                "fat_g",
                                "fiber_g",
                                "sugar_g",
                                "alcohol_g",
                                "caffeine_mg",
                                "water_ml",
                                "goal_name",
                                "goal_note",
                                "goals_set_on",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "target_weight": {"type": ["number", "null"]},
                "weight_unit": {"type": "string", "enum": ["kg", "lb"]},
            },
            "required": ["scope", "days", "goals", "target_weight", "weight_unit"],
            "additionalProperties": False,
        },
    },
)


GET_GOAL_PROGRESS_SPEC = tool_spec(
    "get_goal_progress",
    title="Get Goal Progress",
    description="Get progress against daily nutrition goals for a specific date (defaults to today). Renders intake-vs-goal rings plus body-weight progress in clients that support MCP Apps UI, and returns the same data as text elsewhere. Figures are estimates, not medical or dietary advice.",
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
                    "description": "Date in YYYY-MM-DD format. Defaults to today.",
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
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "date": {"type": "string"},
                "meal_count": {"type": "number"},
                "water_entries": {"type": "number"},
                "drink_unit": {
                    "anyOf": [
                        {"type": "string", "enum": ["us", "uk"]},
                        {"type": "null"},
                    ]
                },
                "hidden_nutrients": {"type": "array", "items": {"type": "string"}},
                "goals": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "calories": {"type": ["number", "null"]},
                                "protein_g": {"type": ["number", "null"]},
                                "carbs_g": {"type": ["number", "null"]},
                                "fat_g": {"type": ["number", "null"]},
                                "fiber_g": {"type": ["number", "null"]},
                                "sugar_g": {"type": ["number", "null"]},
                                "alcohol_g": {"type": ["number", "null"]},
                                "caffeine_mg": {"type": ["number", "null"]},
                                "water_ml": {"type": ["number", "null"]},
                                "goal_name": {"type": ["string", "null"]},
                                "goal_note": {"type": ["string", "null"]},
                                "goals_set_on": {"type": ["string", "null"]},
                            },
                            "required": [
                                "calories",
                                "protein_g",
                                "carbs_g",
                                "fat_g",
                                "fiber_g",
                                "sugar_g",
                                "alcohol_g",
                                "caffeine_mg",
                                "water_ml",
                                "goal_name",
                                "goal_note",
                                "goals_set_on",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "totals": {
                    "type": "object",
                    "properties": {
                        "calories": {"type": "number"},
                        "protein_g": {"type": "number"},
                        "carbs_g": {"type": "number"},
                        "fat_g": {"type": "number"},
                        "fiber_g": {"type": "number"},
                        "sugar_g": {"type": "number"},
                        "alcohol_g": {"type": ["number", "null"]},
                        "caffeine_mg": {"type": ["number", "null"]},
                        "water_ml": {"type": "number"},
                    },
                    "required": [
                        "calories",
                        "protein_g",
                        "carbs_g",
                        "fat_g",
                        "fiber_g",
                        "sugar_g",
                        "alcohol_g",
                        "caffeine_mg",
                        "water_ml",
                    ],
                    "additionalProperties": False,
                },
                "weight": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "current": {"type": ["number", "null"]},
                                "target": {"type": ["number", "null"]},
                                "unit": {"type": "string"},
                                "logged_on": {"type": ["string", "null"]},
                            },
                            "required": ["current", "target", "unit", "logged_on"],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "meals": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "description": {"type": "string"},
                            "meal_type": {"type": ["string", "null"]},
                            "date": {"type": ["string", "null"]},
                            "calories": {"type": "number"},
                            "protein_g": {"type": "number"},
                            "carbs_g": {"type": "number"},
                            "fat_g": {"type": "number"},
                            "fiber_g": {"type": "number"},
                            "sugar_g": {"type": "number"},
                            "alcohol_g": {"type": ["number", "null"]},
                            "caffeine_mg": {"type": ["number", "null"]},
                        },
                        "required": [
                            "description",
                            "meal_type",
                            "date",
                            "calories",
                            "protein_g",
                            "carbs_g",
                            "fat_g",
                            "fiber_g",
                            "sugar_g",
                            "alcohol_g",
                            "caffeine_mg",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": [
                "date",
                "meal_count",
                "water_entries",
                "drink_unit",
                "goals",
                "totals",
                "weight",
                "meals",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "date": {
                    "description": "Date in YYYY-MM-DD format. Defaults to today.",
                    "type": "string",
                },
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "date": {"type": "string"},
                "meal_count": {"type": "number"},
                "water_entries": {"type": "number"},
                "drink_unit": {
                    "anyOf": [
                        {"type": "string", "enum": ["us", "uk"]},
                        {"type": "null"},
                    ]
                },
                "hidden_nutrients": {"type": "array", "items": {"type": "string"}},
                "goals": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "calories": {"type": ["number", "null"]},
                                "protein_g": {"type": ["number", "null"]},
                                "carbs_g": {"type": ["number", "null"]},
                                "fat_g": {"type": ["number", "null"]},
                                "fiber_g": {"type": ["number", "null"]},
                                "sugar_g": {"type": ["number", "null"]},
                                "alcohol_g": {"type": ["number", "null"]},
                                "caffeine_mg": {"type": ["number", "null"]},
                                "water_ml": {"type": ["number", "null"]},
                                "goal_name": {"type": ["string", "null"]},
                                "goal_note": {"type": ["string", "null"]},
                                "goals_set_on": {"type": ["string", "null"]},
                            },
                            "required": [
                                "calories",
                                "protein_g",
                                "carbs_g",
                                "fat_g",
                                "fiber_g",
                                "sugar_g",
                                "alcohol_g",
                                "caffeine_mg",
                                "water_ml",
                                "goal_name",
                                "goal_note",
                                "goals_set_on",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "totals": {
                    "type": "object",
                    "properties": {
                        "calories": {"type": "number"},
                        "protein_g": {"type": "number"},
                        "carbs_g": {"type": "number"},
                        "fat_g": {"type": "number"},
                        "fiber_g": {"type": "number"},
                        "sugar_g": {"type": "number"},
                        "alcohol_g": {"type": ["number", "null"]},
                        "caffeine_mg": {"type": ["number", "null"]},
                        "water_ml": {"type": "number"},
                    },
                    "required": [
                        "calories",
                        "protein_g",
                        "carbs_g",
                        "fat_g",
                        "fiber_g",
                        "sugar_g",
                        "alcohol_g",
                        "caffeine_mg",
                        "water_ml",
                    ],
                    "additionalProperties": False,
                },
                "weight": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "current": {"type": ["number", "null"]},
                                "target": {"type": ["number", "null"]},
                                "unit": {"type": "string"},
                                "logged_on": {"type": ["string", "null"]},
                            },
                            "required": ["current", "target", "unit", "logged_on"],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "meals": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "description": {"type": "string"},
                            "meal_type": {"type": ["string", "null"]},
                            "date": {"type": ["string", "null"]},
                            "calories": {"type": "number"},
                            "protein_g": {"type": "number"},
                            "carbs_g": {"type": "number"},
                            "fat_g": {"type": "number"},
                            "fiber_g": {"type": "number"},
                            "sugar_g": {"type": "number"},
                            "alcohol_g": {"type": ["number", "null"]},
                            "caffeine_mg": {"type": ["number", "null"]},
                        },
                        "required": [
                            "description",
                            "meal_type",
                            "date",
                            "calories",
                            "protein_g",
                            "carbs_g",
                            "fat_g",
                            "fiber_g",
                            "sugar_g",
                            "alcohol_g",
                            "caffeine_mg",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": [
                "date",
                "meal_count",
                "water_entries",
                "drink_unit",
                "goals",
                "totals",
                "weight",
                "meals",
            ],
            "additionalProperties": False,
        },
    },
)
