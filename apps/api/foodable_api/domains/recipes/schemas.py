"""The ``recipes`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens), kept verbatim; the parity list check holds them to the recording.
"""

import math
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, GetCoreSchemaHandler
from pydantic_core import core_schema

from foodable_api.core.js_text import js_trim
from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import NutritionWriteArgs, ToolArgs
from foodable_api.core.zod import Boolean, CoerceNumber, ZodNumber, ZodString

type Str = Annotated[str, ZodString()]
type Number = Annotated[float, CoerceNumber()]
type OnSimilar = Literal["ask", "create"]
type MealType = Literal["breakfast", "lunch", "dinner", "snack"]
type Slot = Literal["breakfast", "lunch", "dinner", "snack"]
type Repeat = Literal["once", "weekly", "daily", "weekdays", "days"]
type Verification = Literal["verified", "unverified"]
type FilterId = Literal["cookable", "protein", "quick", "favourites"]
type VariantAction = Literal["remove", "amount", "food", "add"]
type ShareKind = Literal["recipe", "grocery_list"]
# ``RecipeImportStatus``, ``RecipeSourceKind``, ``RecipeProblemCode`` and the
# version line's ``change`` in TS.
type ImportStatus = Literal[
    "imported", "unverified_needs_review", "paste_needed", "no_recipe_in_text",
    "no_recipe_on_page", "robots_disallowed", "site_refused", "not_found", "timeout",
    "duplicate", "invalid_link",
]  # fmt: skip
type SourceKind = Literal[
    "website", "instagram", "facebook", "threads", "tiktok", "pinterest", "youtube",
    "text",
]  # fmt: skip
type ProblemCode = Literal[
    "no_name", "no_ingredients", "ingredient_no_food", "ingredient_no_amount",
    "unresolved_lines", "no_instructions",
]  # fmt: skip
type LineChange = Literal["amount", "food", "add"]


class _Weekday:
    """``z.preprocess`` that reads a blank, null or true/false weekday as NaN, then
    ``z.coerce.number()``: so it is refused, not read as Sunday or Monday."""

    # What runs after the preprocess, for the argument-kinds gate.
    ZOD_PIPE_OUT = CoerceNumber()

    @classmethod
    def check(cls, raw: Any) -> float | int:
        if (
            raw is None
            or isinstance(raw, bool)
            or (isinstance(raw, str) and js_trim(raw) == "")
        ):
            raw = math.nan
        return CoerceNumber().check(raw)

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(cls.check)


type Weekday = Annotated[float, _Weekday]


def widget_meta(key: str) -> dict[str, Any]:
    """``uiMetaForKey``: the ``_meta`` a person with widgets on is sent."""
    uri = f"ui://widget/v2/{key}.html"
    return {"ui": {"resourceUri": uri}, "openai/outputTemplate": uri}


# ---- tool arguments: recipes


class ListRecipesArgs(ToolArgs):
    tag: Str | None = None
    can_make_now: Boolean | None = None
    safe_for: Str | None = None
    verification: Verification | None = None
    filters: list[FilterId] | None = None
    query: Str | None = None


class GetRecipeArgs(ToolArgs):
    id: Str
    member_id: Str | None = None


class CreateRecipeArgs(ToolArgs):
    name: Annotated[str, ZodString(min=1)]
    yield_portions: Number
    instructions: Str | None = None
    source_url: Str | None = None
    tags: list[Str] | None = None
    notes: Str | None = None
    prep_minutes: Number | None = None
    cook_minutes: Number | None = None


class AddRecipeIngredientArgs(ToolArgs):
    NULLABLE = frozenset({"amount"})
    recipe_id: Str
    amount: Number | None = None
    name: Str | None = None
    barcode: Str | None = None
    food_id: Str | None = None
    unit: Str | None = None
    on_similar: OnSimilar | None = None
    new_food: Boolean | None = None


class SetRecipePortionArgs(ToolArgs):
    recipe_id: Str
    member_id: Str
    portion_count: Number


class SetRecipeVariantArgs(ToolArgs):
    NULLABLE = frozenset({"amount"})
    recipe_id: Str
    member_id: Str
    action: VariantAction
    ingredient_id: Str | None = None
    amount: Number | None = None
    unit: Str | None = None
    food_id: Str | None = None


class ClearRecipeVariantArgs(ToolArgs):
    recipe_id: Str
    member_id: Str
    ingredient_id: Str | None = None


class DeleteRecipeArgs(ToolArgs):
    id: Str


class DiscardRecipeDraftArgs(ToolArgs):
    recipe_id: Str


class AddRecipeToGroceryArgs(ToolArgs):
    recipe_id: Str
    store_id: Str
    member_ids: list[Str] | None = None
    total_portions: Number | None = None


class PortionByMember(ToolArgs):
    user_id: Str
    portions: Number


class CookRecipeArgs(ToolArgs):
    recipe_id: Str
    portions_by_member: list[PortionByMember] | None = None
    total_portions: Number | None = None
    deduct_stock: Boolean | None = None
    log_meals: Boolean | None = None
    meal_type: MealType | None = None


class UpdateRecipeArgs(ToolArgs):
    NULLABLE = frozenset(
        {"instructions", "source_url", "notes", "prep_minutes", "cook_minutes"}
    )
    id: Str
    name: Str | None = None
    yield_portions: Number | None = None
    instructions: Str | None = None
    source_url: Str | None = None
    tags: list[Str] | None = None
    notes: Str | None = None
    prep_minutes: Number | None = None
    cook_minutes: Number | None = None


class UpdateRecipeIngredientArgs(ToolArgs):
    NULLABLE = frozenset({"amount", "note"})
    recipe_id: Str
    ingredient_id: Str
    amount: Number | None = None
    unit: Str | None = None
    note: Str | None = None
    food_id: Str | None = None


class RemoveRecipeIngredientArgs(ToolArgs):
    recipe_id: Str
    ingredient_id: Str


class ReorderRecipeIngredientsArgs(ToolArgs):
    recipe_id: Str
    ingredient_ids: list[Str] = Field(min_length=1)


class ImportIngredientArg(ToolArgs):
    NULLABLE = frozenset({"amount"})
    name: Str
    amount: Number | None = None
    unit: Str | None = None
    note: Str | None = None
    food_id: Str | None = None
    barcode: Str | None = None
    new_food: Boolean | None = None


class ImportRecipeFromTextArgs(ToolArgs):
    text: Str
    instructions: Annotated[str, ZodString(max=20_000)] | None = None
    source_url: Str | None = None
    name: Str | None = None
    yield_portions: Number | None = None
    ingredients: list[ImportIngredientArg] | None = None
    tags: list[Str] | None = None
    notes: Str | None = None
    prep_minutes: Number | None = None
    cook_minutes: Number | None = None
    on_similar: OnSimilar | None = None


class VerifyRecipeArgs(ToolArgs):
    recipe_id: Str
    resolved_lines: list[Annotated[str, ZodString(max=2000)]] | None = Field(
        default=None, max_length=200
    )


class SaveRecipeArgs(ToolArgs):
    recipe_id: Str


class ImportRecipeFromUrlArgs(ToolArgs):
    url: Str
    text: Annotated[str, ZodString(max=20_000)] | None = None
    credit: Annotated[str, ZodString(max=120)] | None = None
    retry: Boolean | None = None


class LogRecipePortionArgs(NutritionWriteArgs):
    recipe_id: Str
    portions: Annotated[float, CoerceNumber(gt=0)]
    meal_type: MealType | None = None
    logged_at: Str | None = None
    through: Str | None = None


class LogRecipeForPeopleArgs(ToolArgs):
    recipe_id: Str
    date: Str
    through: Str | None = None
    meal_type: MealType
    member_ids: list[Str] | None = None
    portions: Annotated[float, CoerceNumber(gt=0)] | None = None
    idempotency_key: Str | None = None


# ---- tool arguments: the week plan


class GetWeekPlanArgs(ToolArgs):
    from_: Str | None = Field(default=None, alias="from")


class PlanRecipeArgs(ToolArgs):
    recipe_id: Str
    date: Str
    slot: Slot
    servings: Number | None = None
    repeat: Repeat | None = None
    member_ids: list[Str] | None = None
    days: list[Weekday] | None = None


class UnplanRecipeArgs(ToolArgs):
    plan_id: Str
    scope: Literal["day", "series"] | None = None


class UpdatePlanArgs(ToolArgs):
    plan_id: Str
    recipe_id: Str | None = None
    date: Str | None = None
    slot: Slot | None = None
    servings: Number | None = None
    repeat: Repeat | None = None
    days: list[Weekday] | None = None


class AddPlanMissingToGroceriesArgs(ToolArgs):
    from_: Str | None = Field(default=None, alias="from")
    food_ids: list[Str] | None = None


# ---- tool arguments: sharing


class CreateShareLinkArgs(ToolArgs):
    kind: ShareKind
    target_id: Str | None = None
    expires_in_days: ZodNumber | None = None


class ListShareLinksArgs(ToolArgs):
    pass


class RevokeShareLinkArgs(ToolArgs):
    id: Str


class ImportSharedRecipeArgs(ToolArgs):
    url: Str | None = None
    document: Str | None = None


# ---- the recorded tool specs

ADD_PLAN_MISSING_TO_GROCERIES_SPEC = tool_spec(
    "add_plan_missing_to_groceries",
    title="Add Plan Missing To Groceries",
    description="Put what the week plan still needs, and the kitchen does not hold, on the grocery list: the same lines get_week_plan lists under `missing` for the seven days from `from` (default the household's today; a day before today is refused). A food the list already covers is not added again, so calling it twice adds nothing new; a food whose stock could not be counted is added at the recipe's full amount and listed under `unknown`. Needs at least one store. Pass food_ids to add only those missing foods (the food_id of each `missing` line in get_week_plan); an id that is not missing is ignored, and an empty list adds nothing. Without food_ids every missing line is added. Prefer this to add_grocery_line per missing line, which would skip those checks.",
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
                "from": {
                    "description": "First day of the seven, YYYY-MM-DD, today or later. Defaults to the household's today.",
                    "type": "string",
                },
                "food_ids": {
                    "description": "Only these missing foods go on the list (the food_id of a `missing` line). Omit it to add every missing line; an empty list adds nothing.",
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "added": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "line_id": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                            "store_id": {"type": "string"},
                            "note": {"type": ["string", "null"]},
                        },
                        "required": [
                            "food_id",
                            "display_name",
                            "line_id",
                            "amount",
                            "unit",
                            "store_id",
                            "note",
                        ],
                        "additionalProperties": False,
                    },
                },
                "on_list": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "existing_line_id": {"type": "string"},
                        },
                        "required": ["food_id", "display_name", "existing_line_id"],
                        "additionalProperties": False,
                    },
                },
                "unknown": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "notice": {"type": "string"},
                        },
                        "required": ["food_id", "display_name", "notice"],
                        "additionalProperties": False,
                    },
                },
                "skipped": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                        "required": ["food_id", "display_name", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["added", "on_list", "unknown", "skipped"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "from": {
                    "description": "First day of the seven, YYYY-MM-DD, today or later. Defaults to the household's today.",
                    "type": "string",
                },
                "food_ids": {
                    "description": "Only these missing foods go on the list (the food_id of a `missing` line). Omit it to add every missing line; an empty list adds nothing.",
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "added": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "line_id": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                            "store_id": {"type": "string"},
                            "note": {"type": ["string", "null"]},
                        },
                        "required": [
                            "food_id",
                            "display_name",
                            "line_id",
                            "amount",
                            "unit",
                            "store_id",
                            "note",
                        ],
                        "additionalProperties": False,
                    },
                },
                "on_list": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "existing_line_id": {"type": "string"},
                        },
                        "required": ["food_id", "display_name", "existing_line_id"],
                        "additionalProperties": False,
                    },
                },
                "unknown": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "notice": {"type": "string"},
                        },
                        "required": ["food_id", "display_name", "notice"],
                        "additionalProperties": False,
                    },
                },
                "skipped": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                        "required": ["food_id", "display_name", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["added", "on_list", "unknown", "skipped"],
            "additionalProperties": False,
        },
    },
)


ADD_RECIPE_INGREDIENT_SPEC = tool_spec(
    "add_recipe_ingredient",
    title="Add Recipe Ingredient",
    description="Add a food ingredient to a recipe. Pass a barcode or a manual name. Leave amount out for to-taste / never-measured ingredients; never send 0.",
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
                "recipe_id": {"type": "string"},
                "amount": {"type": ["number", "null"]},
                "name": {"type": "string"},
                "barcode": {"type": "string"},
                "food_id": {"type": "string"},
                "unit": {"type": "string"},
                "on_similar": {
                    "description": 'What to do when a new name is probably an existing food. "ask" (default) writes nothing and returns status "similar_foods" with the candidates so you can ask the person. "create" creates the new food anyway; use it only in unattended or scheduled runs, where the pair then shows up under Possible duplicates.',
                    "type": "string",
                    "enum": ["ask", "create"],
                },
                "new_food": {
                    "description": "true after the person confirmed this is a new food, not one of the similar_foods candidates. Creates it without asking again.",
                    "type": "boolean",
                },
            },
            "required": ["recipe_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["ok", "similar_foods"]},
                "similar_foods": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "candidates": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "food_id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "brand": {"type": ["string", "null"]},
                                        "why": {
                                            "type": "string",
                                            "enum": [
                                                "same_words",
                                                "contains_words",
                                                "word_match",
                                            ],
                                        },
                                    },
                                    "required": ["food_id", "name", "brand", "why"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["name", "candidates"],
                        "additionalProperties": False,
                    },
                },
                "ingredient": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "food_id": {"type": ["string", "null"]},
                                "display_name": {"type": "string"},
                                "amount": {"type": ["number", "null"]},
                                "unit": {"type": ["string", "null"]},
                                "note": {"type": ["string", "null"]},
                            },
                            "required": [
                                "id",
                                "food_id",
                                "display_name",
                                "amount",
                                "unit",
                                "note",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
            },
            "required": ["status", "similar_foods", "ingredient"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "amount": {"type": ["number", "null"]},
                "name": {"type": "string"},
                "barcode": {"type": "string"},
                "food_id": {"type": "string"},
                "unit": {"type": "string"},
                "on_similar": {
                    "description": 'What to do when a new name is probably an existing food. "ask" (default) writes nothing and returns status "similar_foods" with the candidates so you can ask the person. "create" creates the new food anyway; use it only in unattended or scheduled runs, where the pair then shows up under Possible duplicates.',
                    "type": "string",
                    "enum": ["ask", "create"],
                },
                "new_food": {
                    "description": "true after the person confirmed this is a new food, not one of the similar_foods candidates. Creates it without asking again.",
                    "type": "boolean",
                },
            },
            "required": ["recipe_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["ok", "similar_foods"]},
                "similar_foods": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "candidates": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "food_id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "brand": {"type": ["string", "null"]},
                                        "why": {
                                            "type": "string",
                                            "enum": [
                                                "same_words",
                                                "contains_words",
                                                "word_match",
                                            ],
                                        },
                                    },
                                    "required": ["food_id", "name", "brand", "why"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["name", "candidates"],
                        "additionalProperties": False,
                    },
                },
                "ingredient": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "food_id": {"type": ["string", "null"]},
                                "display_name": {"type": "string"},
                                "amount": {"type": ["number", "null"]},
                                "unit": {"type": ["string", "null"]},
                                "note": {"type": ["string", "null"]},
                            },
                            "required": [
                                "id",
                                "food_id",
                                "display_name",
                                "amount",
                                "unit",
                                "note",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
            },
            "required": ["status", "similar_foods", "ingredient"],
            "additionalProperties": False,
        },
    },
)


ADD_RECIPE_TO_GROCERY_SPEC = tool_spec(
    "add_recipe_to_grocery",
    title="Add Recipe to Grocery",
    description="Add a recipe's remainder to a grocery store, netting fridge stock. Size it with member_ids (the sum of those members' saved portions: one meal, nothing left over; each member's portions use that member's own version of the recipe) and/or total_portions. For a whole batch (baking a loaf, a casserole) pass total_portions = the recipe's yield_portions; for leftovers (\"cook once, eat twice\") pass more than the members' sum. total_portions may not be less than the members' sum. Returns the per-ingredient remainder.",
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
                "recipe_id": {"type": "string"},
                "store_id": {"type": "string"},
                "member_ids": {"type": "array", "items": {"type": "string"}},
                "total_portions": {"type": "number"},
            },
            "required": ["recipe_id", "store_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "total_portions": {"type": "number"},
                "remainder": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "display_name": {"type": "string"},
                            "skipped": {"type": "boolean"},
                            "unmeasured": {"type": "boolean"},
                            "need": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "amount": {"type": "number"},
                                            "unit": {"type": "string"},
                                        },
                                        "required": ["amount", "unit"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "remainder": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "amount": {"type": "number"},
                                            "unit": {"type": "string"},
                                        },
                                        "required": ["amount", "unit"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "note": {"type": ["string", "null"]},
                        },
                        "required": [
                            "display_name",
                            "skipped",
                            "unmeasured",
                            "need",
                            "remainder",
                            "note",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["total_portions", "remainder"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "store_id": {"type": "string"},
                "member_ids": {"type": "array", "items": {"type": "string"}},
                "total_portions": {"type": "number"},
            },
            "required": ["recipe_id", "store_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "total_portions": {"type": "number"},
                "remainder": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "display_name": {"type": "string"},
                            "skipped": {"type": "boolean"},
                            "unmeasured": {"type": "boolean"},
                            "need": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "amount": {"type": "number"},
                                            "unit": {"type": "string"},
                                        },
                                        "required": ["amount", "unit"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "remainder": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "amount": {"type": "number"},
                                            "unit": {"type": "string"},
                                        },
                                        "required": ["amount", "unit"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "note": {"type": ["string", "null"]},
                        },
                        "required": [
                            "display_name",
                            "skipped",
                            "unmeasured",
                            "need",
                            "remainder",
                            "note",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["total_portions", "remainder"],
            "additionalProperties": False,
        },
    },
)


CLEAR_RECIPE_VARIANT_SPEC = tool_spec(
    "clear_recipe_variant",
    title="Clear Recipe Version",
    description="Take back a member's own changes to a recipe: all of them, or one ingredient's (ingredient_id: the base ingredient, or an added one's override_id). Only yours, or anyone's when you act for the owner. Can be undone for 24 hours.",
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
                "recipe_id": {"type": "string"},
                "member_id": {"type": "string"},
                "ingredient_id": {"type": "string"},
            },
            "required": ["recipe_id", "member_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "member_id": {"type": "string"},
                "ingredient_id": {"type": "string"},
            },
            "required": ["recipe_id", "member_id"],
        },
        "outputSchema": None,
    },
)


COOK_RECIPE_SPEC = tool_spec(
    "cook_recipe",
    title="Cook Recipe",
    description="Deduct scaled ingredients from the fridge (cook movements, oldest expiry first) and, with log_meals on (the default), log a recipe-portion meal for each household member named in portions_by_member, in the same transaction as the stock moves. Returns shortfalls instead of going negative. The amount cooked defaults to the sum of portions_by_member (one meal, nothing left over). For a whole batch pass total_portions = the recipe's yield_portions; for leftovers pass more than the members' sum. Only portions_by_member are logged as eaten; the rest is cooked but not logged. A name that is not a household member is refused (nothing is cooked); with log_meals false the portions only size the batch. total_portions may not be less than the members' sum, and portions_by_member may be empty when nobody eats yet (baking ahead).",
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
                "recipe_id": {"type": "string"},
                "portions_by_member": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "user_id": {"type": "string"},
                            "portions": {"type": "number"},
                        },
                        "required": ["user_id", "portions"],
                    },
                },
                "total_portions": {"type": "number"},
                "deduct_stock": {"type": "boolean"},
                "log_meals": {"type": "boolean"},
                "meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
            },
            "required": ["recipe_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "total_portions": {"type": "number"},
                "shortfalls": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                        },
                        "required": ["food_id", "display_name", "amount", "unit"],
                        "additionalProperties": False,
                    },
                },
                "meal_ids": {"type": "array", "items": {"type": "string"}},
                "unmeasured": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                        },
                        "required": ["food_id", "display_name"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["total_portions", "shortfalls", "meal_ids", "unmeasured"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "portions_by_member": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "user_id": {"type": "string"},
                            "portions": {"type": "number"},
                        },
                        "required": ["user_id", "portions"],
                    },
                },
                "total_portions": {"type": "number"},
                "deduct_stock": {"type": "boolean"},
                "log_meals": {"type": "boolean"},
                "meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
            },
            "required": ["recipe_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "total_portions": {"type": "number"},
                "shortfalls": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                        },
                        "required": ["food_id", "display_name", "amount", "unit"],
                        "additionalProperties": False,
                    },
                },
                "meal_ids": {"type": "array", "items": {"type": "string"}},
                "unmeasured": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                        },
                        "required": ["food_id", "display_name"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["total_portions", "shortfalls", "meal_ids", "unmeasured"],
            "additionalProperties": False,
        },
    },
)


CREATE_RECIPE_SPEC = tool_spec(
    "create_recipe",
    title="Create Recipe",
    description="Create a household recipe with a cook yield. The caller is the creator.",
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
                "name": {"type": "string", "minLength": 1},
                "yield_portions": {"type": "number"},
                "instructions": {
                    "description": 'Method steps, one per line. Leave a blank line between steps to write one step over several lines. Numbering ("1.", "Step 2:") is optional and stripped on display.',
                    "type": "string",
                },
                "source_url": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string"},
                "prep_minutes": {"type": "number"},
                "cook_minutes": {"type": "number"},
            },
            "required": ["name", "yield_portions"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "yield_portions": {"type": "number"},
                "creator_id": {"type": "string"},
                "instructions": {"type": ["string", "null"]},
                "source_url": {"type": ["string", "null"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": ["string", "null"]},
                "prep_minutes": {"type": ["number", "null"]},
                "cook_minutes": {"type": ["number", "null"]},
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
                "draft_expires_at": {"type": ["string", "null"]},
            },
            "required": [
                "id",
                "name",
                "yield_portions",
                "creator_id",
                "instructions",
                "source_url",
                "tags",
                "notes",
                "prep_minutes",
                "cook_minutes",
                "verification",
                "draft_expires_at",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "yield_portions": {"type": "number"},
                "instructions": {
                    "description": 'Method steps, one per line. Leave a blank line between steps to write one step over several lines. Numbering ("1.", "Step 2:") is optional and stripped on display.',
                    "type": "string",
                },
                "source_url": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string"},
                "prep_minutes": {"type": "number"},
                "cook_minutes": {"type": "number"},
            },
            "required": ["name", "yield_portions"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "yield_portions": {"type": "number"},
                "creator_id": {"type": "string"},
                "instructions": {"type": ["string", "null"]},
                "source_url": {"type": ["string", "null"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": ["string", "null"]},
                "prep_minutes": {"type": ["number", "null"]},
                "cook_minutes": {"type": ["number", "null"]},
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
                "draft_expires_at": {"type": ["string", "null"]},
            },
            "required": [
                "id",
                "name",
                "yield_portions",
                "creator_id",
                "instructions",
                "source_url",
                "tags",
                "notes",
                "prep_minutes",
                "cook_minutes",
                "verification",
                "draft_expires_at",
            ],
            "additionalProperties": False,
        },
    },
)


CREATE_SHARE_LINK_SPEC = tool_spec(
    "create_share_link",
    title="Create Share Link",
    description='Create a public, read-only link to one recipe or to the household\'s grocery list, for anyone who has the link (no account needed). The link is returned once in url and cannot be shown again; to hand out another, create another. kind is "recipe" (target_id = the recipe id) or "grocery_list" (no target_id). expires_in_days is a whole number from 1 to 365; leave it out for a link that never expires. Anyone holding the link can read the shared recipe or list, so confirm with the person before creating one. Revoke it with revoke_share_link.',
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
                "kind": {"type": "string", "enum": ["recipe", "grocery_list"]},
                "target_id": {
                    "description": "The recipe id. Required for kind recipe.",
                    "type": "string",
                },
                "expires_in_days": {
                    "description": "Whole days from 1 to 365. Omit for a link that never expires.",
                    "type": "number",
                },
            },
            "required": ["kind"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["recipe", "grocery_list"]},
                "target_id": {"type": ["string", "null"]},
                "url": {"type": "string"},
                "created_at": {"type": "string"},
                "expires_at": {"type": ["string", "null"]},
            },
            "required": ["id", "kind", "target_id", "url", "created_at", "expires_at"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "kind": {"type": "string", "enum": ["recipe", "grocery_list"]},
                "target_id": {
                    "description": "The recipe id. Required for kind recipe.",
                    "type": "string",
                },
                "expires_in_days": {
                    "description": "Whole days from 1 to 365. Omit for a link that never expires.",
                    "type": "number",
                },
            },
            "required": ["kind"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["recipe", "grocery_list"]},
                "target_id": {"type": ["string", "null"]},
                "url": {"type": "string"},
                "created_at": {"type": "string"},
                "expires_at": {"type": ["string", "null"]},
            },
            "required": ["id", "kind", "target_id", "url", "created_at", "expires_at"],
            "additionalProperties": False,
        },
    },
)


DELETE_RECIPE_SPEC = tool_spec(
    "delete_recipe",
    title="Delete Recipe",
    description="Delete a recipe. Only the creator or the household owner may delete.",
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
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "outputSchema": None,
    },
)


DISCARD_RECIPE_DRAFT_SPEC = tool_spec(
    "discard_recipe_draft",
    title="Discard Recipe Draft",
    description="Discard an unsaved import (a draft). Only its importer or the owner may.",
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
            "properties": {"recipe_id": {"type": "string"}},
            "required": ["recipe_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"recipe_id": {"type": "string"}},
            "required": ["recipe_id"],
        },
        "outputSchema": None,
    },
)


GET_RECIPE_SPEC = tool_spec(
    "get_recipe",
    title="Get Recipe",
    description="Get a recipe as viewed by a household member, including per-portion and per-person amounts. `notices` surface allergens and recipe gaps in one place; when macros are incomplete, `macros_per_portion.incomplete` is true. `mention_warnings` lists foods an imported recipe's steps use that its ingredients lack; they never block anything, so ask the user and call add_recipe_ingredient only if they say yes.",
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
            "properties": {"id": {"type": "string"}, "member_id": {"type": "string"}},
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "yield_portions": {"type": "number"},
                "creator_id": {"type": "string"},
                "instructions": {"type": ["string", "null"]},
                "source_url": {"type": ["string", "null"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": ["string", "null"]},
                "prep_minutes": {"type": ["number", "null"]},
                "cook_minutes": {"type": ["number", "null"]},
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
                "draft_expires_at": {"type": ["string", "null"]},
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "instructions split into steps, as the recipe page numbers them",
                },
                "portion_count": {"type": "number"},
                "macros_per_portion": {
                    "type": "object",
                    "properties": {
                        "calories": {"type": ["number", "null"]},
                        "protein_g": {"type": ["number", "null"]},
                        "carbs_g": {"type": ["number", "null"]},
                        "fat_g": {"type": ["number", "null"]},
                        "fiber_g": {"type": ["number", "null"]},
                        "sugar_g": {"type": ["number", "null"]},
                        "alcohol_g": {"type": ["number", "null"]},
                        "incomplete": {"type": "boolean"},
                    },
                    "required": [
                        "calories",
                        "protein_g",
                        "carbs_g",
                        "fat_g",
                        "fiber_g",
                        "sugar_g",
                        "alcohol_g",
                        "incomplete",
                    ],
                    "additionalProperties": False,
                },
                "notices": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {
                                "type": "string",
                                "enum": [
                                    "fridge.expired",
                                    "fridge.expiring",
                                    "grocery.allergen",
                                    "recipe.allergen",
                                    "recipe.no_food",
                                    "recipe.no_amount",
                                    "recipe.no_nutrition",
                                    "recipe.partial_nutrition",
                                    "recipe.unknown_unit",
                                    "recipe.missing_grams_per_each",
                                    "recipe.missing_grams_per_ml",
                                    "food.possible_duplicate",
                                    "food.product_allergen",
                                    "food.product_trace",
                                    "food.product_gluten",
                                    "food.product_goal",
                                    "food.product_dislike",
                                    "grocery.restocked",
                                    "grocery.running_low",
                                    "plan.missing_ingredient",
                                    "nutrition.weigh_in_due",
                                ],
                            },
                            "severity": {
                                "type": "string",
                                "enum": ["block", "warn", "info"],
                                "description": "block: raise with the person before acting; warn: something is wrong; info: a suggestion",
                            },
                            "subject": {
                                "type": "object",
                                "properties": {
                                    "kind": {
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
                                    "id": {"type": "string"},
                                    "recipe_id": {"type": ["string", "null"]},
                                },
                                "required": ["kind", "id", "recipe_id"],
                                "additionalProperties": False,
                            },
                            "related": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "kind": {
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
                                        "id": {"type": "string"},
                                        "name": {"type": "string"},
                                    },
                                    "required": ["kind", "id", "name"],
                                    "additionalProperties": False,
                                },
                            },
                            "message": {
                                "type": "string",
                                "description": "Full sentence for the model and UI, from the notice registry.",
                            },
                            "action": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {"label": {"type": "string"}},
                                        "required": ["label"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "title": {"type": "string"},
                            "detail": {"type": ["string", "null"]},
                            "group_key": {"type": "string"},
                            "group_label": {"type": "string"},
                            "dot_tone": {
                                "anyOf": [
                                    {"type": "string", "enum": ["over", "warn", "dim"]},
                                    {"type": "null"},
                                ]
                            },
                            "detail_tone": {
                                "anyOf": [
                                    {"type": "string", "enum": ["over", "warn", "dim"]},
                                    {"type": "null"},
                                ]
                            },
                            "can_dismiss": {"type": "boolean"},
                            "dismiss_label": {"type": "string"},
                            "dismiss": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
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
                                            "related_id": {"type": ["string", "null"]},
                                        },
                                        "required": [
                                            "code",
                                            "subject_kind",
                                            "subject_id",
                                            "related_id",
                                        ],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": [
                            "code",
                            "severity",
                            "subject",
                            "related",
                            "message",
                            "action",
                            "title",
                            "detail",
                            "group_key",
                            "group_label",
                            "dot_tone",
                            "detail_tone",
                            "can_dismiss",
                            "dismiss_label",
                            "dismiss",
                        ],
                        "additionalProperties": False,
                    },
                },
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "unit": {"type": ["string", "null"]},
                            "note": {"type": ["string", "null"]},
                            "food_id": {"type": ["string", "null"]},
                            "per_portion_amount": {"type": ["number", "null"]},
                            "person_amount": {"type": ["number", "null"]},
                            "change": {
                                "anyOf": [
                                    {
                                        "type": "string",
                                        "enum": ["amount", "food", "add"],
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "product": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "food_id": {"type": "string"},
                                            "name": {"type": "string"},
                                        },
                                        "required": ["food_id", "name"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "missing": {
                                "type": "boolean",
                                "description": "true when the fridge cannot cover this ingredient for one serving; false when it can or when cook_preview is null",
                            },
                        },
                        "required": [
                            "id",
                            "display_name",
                            "amount",
                            "unit",
                            "note",
                            "food_id",
                            "per_portion_amount",
                            "person_amount",
                            "change",
                            "product",
                            "missing",
                        ],
                        "additionalProperties": False,
                    },
                },
                "variant": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "override_count": {"type": "number"},
                                "removed": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string"},
                                            "display_name": {"type": "string"},
                                        },
                                        "required": ["id", "display_name"],
                                        "additionalProperties": False,
                                    },
                                },
                            },
                            "required": ["override_count", "removed"],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ],
                    "description": "the viewing member's own version: ingredients are then theirs, removed are the base ingredients it leaves out",
                },
                "draft": {"type": "boolean"},
                "ready_to_save": {"type": "boolean"},
                "problems": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "ingredient_id": {"type": ["string", "null"]},
                            "line": {"type": ["string", "null"]},
                        },
                        "required": ["code", "message", "ingredient_id", "line"],
                        "additionalProperties": False,
                    },
                },
                "import": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "source_kind": {"type": "string"},
                                "source_url": {"type": ["string", "null"]},
                                "source_text": {"type": ["string", "null"]},
                                "source_text_origin": {"type": ["string", "null"]},
                                "transcript": {"type": ["string", "null"]},
                                "credit": {"type": ["string", "null"]},
                                "unresolved_lines": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "imported_at": {"type": "string"},
                            },
                            "required": [
                                "source_kind",
                                "source_url",
                                "source_text",
                                "source_text_origin",
                                "transcript",
                                "credit",
                                "unresolved_lines",
                                "imported_at",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "mention_warnings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food": {"type": "string"},
                            "key": {"type": "string"},
                            "food_id": {"type": ["string", "null"]},
                            "excerpt": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "note": {"type": ["string", "null"]},
                            "message": {"type": "string"},
                        },
                        "required": [
                            "food",
                            "key",
                            "food_id",
                            "excerpt",
                            "amount",
                            "note",
                            "message",
                        ],
                        "additionalProperties": False,
                    },
                    "description": "foods the steps name that the ingredients do not; advice only, it never changes verification",
                },
                "cook_preview": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "total_portions": {"type": "number"},
                                "lines": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "food_id": {"type": "string"},
                                            "display_name": {"type": "string"},
                                            "from_item_id": {"type": "string"},
                                            "unit": {"type": "string"},
                                            "before": {"type": "number"},
                                            "after": {"type": "number"},
                                        },
                                        "required": [
                                            "food_id",
                                            "display_name",
                                            "from_item_id",
                                            "unit",
                                            "before",
                                            "after",
                                        ],
                                        "additionalProperties": False,
                                    },
                                },
                                "shortfalls": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "food_id": {
                                                "description": "null for an ingredient not linked to a food",
                                                "type": ["string", "null"],
                                            },
                                            "display_name": {"type": "string"},
                                            "amount": {"type": "number"},
                                            "unit": {"type": "string"},
                                            "unknown_factor": {
                                                "type": "boolean",
                                                "description": "some stock of this food could not be counted, so the real shortfall may be smaller",
                                            },
                                        },
                                        "required": [
                                            "food_id",
                                            "display_name",
                                            "amount",
                                            "unit",
                                            "unknown_factor",
                                        ],
                                        "additionalProperties": False,
                                    },
                                },
                                "unmeasured": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "food_id": {"type": ["string", "null"]},
                                            "display_name": {"type": "string"},
                                        },
                                        "required": ["food_id", "display_name"],
                                        "additionalProperties": False,
                                    },
                                },
                                "cookable": {"type": "boolean"},
                            },
                            "required": [
                                "total_portions",
                                "lines",
                                "shortfalls",
                                "unmeasured",
                                "cookable",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ],
                    "description": "what cooking one serving takes from the fridge; null when the recipe cannot be previewed",
                },
                "suggested_meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                    "description": "the meal slot it is now for the viewing member (their timezone, UTC when unset); pass it as meal_type to log_recipe_portion",
                },
            },
            "required": [
                "id",
                "name",
                "yield_portions",
                "creator_id",
                "instructions",
                "source_url",
                "tags",
                "notes",
                "prep_minutes",
                "cook_minutes",
                "verification",
                "draft_expires_at",
                "steps",
                "portion_count",
                "macros_per_portion",
                "notices",
                "ingredients",
                "variant",
                "draft",
                "ready_to_save",
                "problems",
                "import",
                "mention_warnings",
                "cook_preview",
                "suggested_meal_type",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"id": {"type": "string"}, "member_id": {"type": "string"}},
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "yield_portions": {"type": "number"},
                "creator_id": {"type": "string"},
                "instructions": {"type": ["string", "null"]},
                "source_url": {"type": ["string", "null"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": ["string", "null"]},
                "prep_minutes": {"type": ["number", "null"]},
                "cook_minutes": {"type": ["number", "null"]},
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
                "draft_expires_at": {"type": ["string", "null"]},
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "instructions split into steps, as the recipe page numbers them",
                },
                "portion_count": {"type": "number"},
                "macros_per_portion": {
                    "type": "object",
                    "properties": {
                        "calories": {"type": ["number", "null"]},
                        "protein_g": {"type": ["number", "null"]},
                        "carbs_g": {"type": ["number", "null"]},
                        "fat_g": {"type": ["number", "null"]},
                        "fiber_g": {"type": ["number", "null"]},
                        "sugar_g": {"type": ["number", "null"]},
                        "alcohol_g": {"type": ["number", "null"]},
                        "incomplete": {"type": "boolean"},
                    },
                    "required": [
                        "calories",
                        "protein_g",
                        "carbs_g",
                        "fat_g",
                        "fiber_g",
                        "sugar_g",
                        "alcohol_g",
                        "incomplete",
                    ],
                    "additionalProperties": False,
                },
                "notices": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {
                                "type": "string",
                                "enum": [
                                    "fridge.expired",
                                    "fridge.expiring",
                                    "grocery.allergen",
                                    "recipe.allergen",
                                    "recipe.no_food",
                                    "recipe.no_amount",
                                    "recipe.no_nutrition",
                                    "recipe.partial_nutrition",
                                    "recipe.unknown_unit",
                                    "recipe.missing_grams_per_each",
                                    "recipe.missing_grams_per_ml",
                                    "food.possible_duplicate",
                                    "food.product_allergen",
                                    "food.product_trace",
                                    "food.product_gluten",
                                    "food.product_goal",
                                    "food.product_dislike",
                                    "grocery.restocked",
                                    "grocery.running_low",
                                    "plan.missing_ingredient",
                                    "nutrition.weigh_in_due",
                                ],
                            },
                            "severity": {
                                "type": "string",
                                "enum": ["block", "warn", "info"],
                                "description": "block: raise with the person before acting; warn: something is wrong; info: a suggestion",
                            },
                            "subject": {
                                "type": "object",
                                "properties": {
                                    "kind": {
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
                                    "id": {"type": "string"},
                                    "recipe_id": {"type": ["string", "null"]},
                                },
                                "required": ["kind", "id", "recipe_id"],
                                "additionalProperties": False,
                            },
                            "related": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "kind": {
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
                                        "id": {"type": "string"},
                                        "name": {"type": "string"},
                                    },
                                    "required": ["kind", "id", "name"],
                                    "additionalProperties": False,
                                },
                            },
                            "message": {
                                "type": "string",
                                "description": "Full sentence for the model and UI, from the notice registry.",
                            },
                            "action": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {"label": {"type": "string"}},
                                        "required": ["label"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "title": {"type": "string"},
                            "detail": {"type": ["string", "null"]},
                            "group_key": {"type": "string"},
                            "group_label": {"type": "string"},
                            "dot_tone": {
                                "anyOf": [
                                    {"type": "string", "enum": ["over", "warn", "dim"]},
                                    {"type": "null"},
                                ]
                            },
                            "detail_tone": {
                                "anyOf": [
                                    {"type": "string", "enum": ["over", "warn", "dim"]},
                                    {"type": "null"},
                                ]
                            },
                            "can_dismiss": {"type": "boolean"},
                            "dismiss_label": {"type": "string"},
                            "dismiss": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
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
                                            "related_id": {"type": ["string", "null"]},
                                        },
                                        "required": [
                                            "code",
                                            "subject_kind",
                                            "subject_id",
                                            "related_id",
                                        ],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": [
                            "code",
                            "severity",
                            "subject",
                            "related",
                            "message",
                            "action",
                            "title",
                            "detail",
                            "group_key",
                            "group_label",
                            "dot_tone",
                            "detail_tone",
                            "can_dismiss",
                            "dismiss_label",
                            "dismiss",
                        ],
                        "additionalProperties": False,
                    },
                },
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "unit": {"type": ["string", "null"]},
                            "note": {"type": ["string", "null"]},
                            "food_id": {"type": ["string", "null"]},
                            "per_portion_amount": {"type": ["number", "null"]},
                            "person_amount": {"type": ["number", "null"]},
                            "change": {
                                "anyOf": [
                                    {
                                        "type": "string",
                                        "enum": ["amount", "food", "add"],
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "product": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "food_id": {"type": "string"},
                                            "name": {"type": "string"},
                                        },
                                        "required": ["food_id", "name"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "missing": {
                                "type": "boolean",
                                "description": "true when the fridge cannot cover this ingredient for one serving; false when it can or when cook_preview is null",
                            },
                        },
                        "required": [
                            "id",
                            "display_name",
                            "amount",
                            "unit",
                            "note",
                            "food_id",
                            "per_portion_amount",
                            "person_amount",
                            "change",
                            "product",
                            "missing",
                        ],
                        "additionalProperties": False,
                    },
                },
                "variant": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "override_count": {"type": "number"},
                                "removed": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string"},
                                            "display_name": {"type": "string"},
                                        },
                                        "required": ["id", "display_name"],
                                        "additionalProperties": False,
                                    },
                                },
                            },
                            "required": ["override_count", "removed"],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ],
                    "description": "the viewing member's own version: ingredients are then theirs, removed are the base ingredients it leaves out",
                },
                "draft": {"type": "boolean"},
                "ready_to_save": {"type": "boolean"},
                "problems": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "ingredient_id": {"type": ["string", "null"]},
                            "line": {"type": ["string", "null"]},
                        },
                        "required": ["code", "message", "ingredient_id", "line"],
                        "additionalProperties": False,
                    },
                },
                "import": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "source_kind": {"type": "string"},
                                "source_url": {"type": ["string", "null"]},
                                "source_text": {"type": ["string", "null"]},
                                "source_text_origin": {"type": ["string", "null"]},
                                "transcript": {"type": ["string", "null"]},
                                "credit": {"type": ["string", "null"]},
                                "unresolved_lines": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "imported_at": {"type": "string"},
                            },
                            "required": [
                                "source_kind",
                                "source_url",
                                "source_text",
                                "source_text_origin",
                                "transcript",
                                "credit",
                                "unresolved_lines",
                                "imported_at",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "mention_warnings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food": {"type": "string"},
                            "key": {"type": "string"},
                            "food_id": {"type": ["string", "null"]},
                            "excerpt": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "note": {"type": ["string", "null"]},
                            "message": {"type": "string"},
                        },
                        "required": [
                            "food",
                            "key",
                            "food_id",
                            "excerpt",
                            "amount",
                            "note",
                            "message",
                        ],
                        "additionalProperties": False,
                    },
                    "description": "foods the steps name that the ingredients do not; advice only, it never changes verification",
                },
                "cook_preview": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "total_portions": {"type": "number"},
                                "lines": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "food_id": {"type": "string"},
                                            "display_name": {"type": "string"},
                                            "from_item_id": {"type": "string"},
                                            "unit": {"type": "string"},
                                            "before": {"type": "number"},
                                            "after": {"type": "number"},
                                        },
                                        "required": [
                                            "food_id",
                                            "display_name",
                                            "from_item_id",
                                            "unit",
                                            "before",
                                            "after",
                                        ],
                                        "additionalProperties": False,
                                    },
                                },
                                "shortfalls": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "food_id": {
                                                "description": "null for an ingredient not linked to a food",
                                                "type": ["string", "null"],
                                            },
                                            "display_name": {"type": "string"},
                                            "amount": {"type": "number"},
                                            "unit": {"type": "string"},
                                            "unknown_factor": {
                                                "type": "boolean",
                                                "description": "some stock of this food could not be counted, so the real shortfall may be smaller",
                                            },
                                        },
                                        "required": [
                                            "food_id",
                                            "display_name",
                                            "amount",
                                            "unit",
                                            "unknown_factor",
                                        ],
                                        "additionalProperties": False,
                                    },
                                },
                                "unmeasured": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "food_id": {"type": ["string", "null"]},
                                            "display_name": {"type": "string"},
                                        },
                                        "required": ["food_id", "display_name"],
                                        "additionalProperties": False,
                                    },
                                },
                                "cookable": {"type": "boolean"},
                            },
                            "required": [
                                "total_portions",
                                "lines",
                                "shortfalls",
                                "unmeasured",
                                "cookable",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ],
                    "description": "what cooking one serving takes from the fridge; null when the recipe cannot be previewed",
                },
                "suggested_meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                    "description": "the meal slot it is now for the viewing member (their timezone, UTC when unset); pass it as meal_type to log_recipe_portion",
                },
            },
            "required": [
                "id",
                "name",
                "yield_portions",
                "creator_id",
                "instructions",
                "source_url",
                "tags",
                "notes",
                "prep_minutes",
                "cook_minutes",
                "verification",
                "draft_expires_at",
                "steps",
                "portion_count",
                "macros_per_portion",
                "notices",
                "ingredients",
                "variant",
                "draft",
                "ready_to_save",
                "problems",
                "import",
                "mention_warnings",
                "cook_preview",
                "suggested_meal_type",
            ],
            "additionalProperties": False,
        },
    },
)


GET_WEEK_PLAN_SPEC = tool_spec(
    "get_week_plan",
    title="Get Week Plan",
    description="Read the household's week plan: seven days from `from` (default the household's today), each with the recipes planned on it by meal slot, what the planned recipes still need that the kitchen does not hold (`missing`), and the plan's open `notices` (dismiss_notice takes each one's `dismiss` fields). Each plan has a plan_id for unplan_recipe (`repeats: true` on a repeating plan's day). To put the missing foods on the grocery list call add_plan_missing_to_groceries.",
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
                "from": {
                    "description": "First day, YYYY-MM-DD. Defaults to the household's today.",
                    "type": "string",
                }
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "today": {"type": "string"},
                "from": {"type": "string"},
                "planned_count": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "days": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "date": {"type": "string"},
                            "weekday": {"type": "string"},
                            "plans": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "plan_id": {"type": "string"},
                                        "recipe_id": {"type": "string"},
                                        "recipe_name": {"type": "string"},
                                        "slot": {
                                            "type": "string",
                                            "enum": [
                                                "breakfast",
                                                "lunch",
                                                "dinner",
                                                "snack",
                                            ],
                                        },
                                        "servings": {"type": "number"},
                                        "repeats": {"type": "boolean"},
                                        "member_ids": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "kcal_per_portion": {
                                            "type": ["number", "null"]
                                        },
                                    },
                                    "required": [
                                        "plan_id",
                                        "recipe_id",
                                        "recipe_name",
                                        "slot",
                                        "servings",
                                        "kcal_per_portion",
                                    ],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["date", "weekday", "plans"],
                        "additionalProperties": False,
                    },
                },
                "missing": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "unit": {"type": ["string", "null"]},
                            "unknown": {"type": "boolean"},
                            "unmeasured": {"type": "boolean"},
                            "needed_by": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "plan_id": {"type": "string"},
                                        "recipe_id": {"type": "string"},
                                        "recipe_name": {"type": "string"},
                                        "date": {"type": "string"},
                                        "slot": {
                                            "type": "string",
                                            "enum": [
                                                "breakfast",
                                                "lunch",
                                                "dinner",
                                                "snack",
                                            ],
                                        },
                                    },
                                    "required": [
                                        "plan_id",
                                        "recipe_id",
                                        "recipe_name",
                                        "date",
                                        "slot",
                                    ],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": [
                            "food_id",
                            "display_name",
                            "amount",
                            "unit",
                            "unknown",
                            "unmeasured",
                            "needed_by",
                        ],
                        "additionalProperties": False,
                    },
                },
                "notices": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "dismiss": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "code": {"type": "string"},
                                            "subject_kind": {
                                                "type": "string",
                                                "const": "food",
                                            },
                                            "subject_id": {"type": "string"},
                                            "related_id": {"type": ["string", "null"]},
                                        },
                                        "required": [
                                            "code",
                                            "subject_kind",
                                            "subject_id",
                                            "related_id",
                                        ],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": ["code", "message", "dismiss"],
                        "additionalProperties": {},
                    },
                },
            },
            "required": [
                "today",
                "from",
                "planned_count",
                "days",
                "missing",
                "notices",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "from": {
                    "description": "First day, YYYY-MM-DD. Defaults to the household's today.",
                    "type": "string",
                }
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "today": {"type": "string"},
                "from": {"type": "string"},
                "planned_count": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "days": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "date": {"type": "string"},
                            "weekday": {"type": "string"},
                            "plans": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "plan_id": {"type": "string"},
                                        "recipe_id": {"type": "string"},
                                        "recipe_name": {"type": "string"},
                                        "slot": {
                                            "type": "string",
                                            "enum": [
                                                "breakfast",
                                                "lunch",
                                                "dinner",
                                                "snack",
                                            ],
                                        },
                                        "servings": {"type": "number"},
                                        "repeats": {"type": "boolean"},
                                        "member_ids": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "kcal_per_portion": {
                                            "type": ["number", "null"]
                                        },
                                    },
                                    "required": [
                                        "plan_id",
                                        "recipe_id",
                                        "recipe_name",
                                        "slot",
                                        "servings",
                                        "kcal_per_portion",
                                    ],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["date", "weekday", "plans"],
                        "additionalProperties": False,
                    },
                },
                "missing": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "unit": {"type": ["string", "null"]},
                            "unknown": {"type": "boolean"},
                            "unmeasured": {"type": "boolean"},
                            "needed_by": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "plan_id": {"type": "string"},
                                        "recipe_id": {"type": "string"},
                                        "recipe_name": {"type": "string"},
                                        "date": {"type": "string"},
                                        "slot": {
                                            "type": "string",
                                            "enum": [
                                                "breakfast",
                                                "lunch",
                                                "dinner",
                                                "snack",
                                            ],
                                        },
                                    },
                                    "required": [
                                        "plan_id",
                                        "recipe_id",
                                        "recipe_name",
                                        "date",
                                        "slot",
                                    ],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": [
                            "food_id",
                            "display_name",
                            "amount",
                            "unit",
                            "unknown",
                            "unmeasured",
                            "needed_by",
                        ],
                        "additionalProperties": False,
                    },
                },
                "notices": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "dismiss": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "code": {"type": "string"},
                                            "subject_kind": {
                                                "type": "string",
                                                "const": "food",
                                            },
                                            "subject_id": {"type": "string"},
                                            "related_id": {"type": ["string", "null"]},
                                        },
                                        "required": [
                                            "code",
                                            "subject_kind",
                                            "subject_id",
                                            "related_id",
                                        ],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": ["code", "message", "dismiss"],
                        "additionalProperties": {},
                    },
                },
            },
            "required": [
                "today",
                "from",
                "planned_count",
                "days",
                "missing",
                "notices",
            ],
            "additionalProperties": False,
        },
    },
)


IMPORT_RECIPE_FROM_TEXT_SPEC = tool_spec(
    "import_recipe_from_text",
    title="Import Recipe From Text",
    description='Create a recipe from structured fields the agent extracted from recipe text. Pass text (raw source, required) and structured ingredients. It is a draft until saved. Pass the steps in instructions; without them it cannot be saved. Leave an ingredient\'s amount out only when it is not measured, and then set its note to "to taste" (or "as needed", "for garnish"); an ingredient with no amount and no such note blocks saving. The server find-or-creates catalog foods and returns nutrition or unit gaps. Use get_household_config recipe_search_places for where this household looks up recipes. Do not store the recipe as a food. When it returns similar_foods, ask the person about every listed ingredient at once, then call again passing each chosen food_id on that ingredient or new_food: true. mention_warnings lists foods the steps use that the ingredients lack: they never block or unverify a recipe; ask the person, and call add_recipe_ingredient only if they say yes.',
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
                "text": {"type": "string"},
                "instructions": {"type": "string", "maxLength": 20000},
                "source_url": {"type": "string"},
                "name": {"type": "string"},
                "yield_portions": {"type": "number"},
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "unit": {"type": "string"},
                            "note": {"type": "string"},
                            "food_id": {"type": "string"},
                            "barcode": {"type": "string"},
                            "new_food": {
                                "description": "true after the person confirmed this is a new food, not one of the similar_foods candidates. Creates it without asking again.",
                                "type": "boolean",
                            },
                        },
                        "required": ["name"],
                    },
                },
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string"},
                "prep_minutes": {"type": "number"},
                "cook_minutes": {"type": "number"},
                "on_similar": {
                    "description": 'What to do when a new name is probably an existing food. "ask" (default) writes nothing and returns status "similar_foods" with the candidates so you can ask the person. "create" creates the new food anyway; use it only in unattended or scheduled runs, where the pair then shows up under Possible duplicates.',
                    "type": "string",
                    "enum": ["ask", "create"],
                },
            },
            "required": ["text"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["ok", "similar_foods"]},
                "similar_foods": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "candidates": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "food_id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "brand": {"type": ["string", "null"]},
                                        "why": {
                                            "type": "string",
                                            "enum": [
                                                "same_words",
                                                "contains_words",
                                                "word_match",
                                            ],
                                        },
                                    },
                                    "required": ["food_id", "name", "brand", "why"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["name", "candidates"],
                        "additionalProperties": False,
                    },
                },
                "recipe": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "name": {"type": "string"},
                                "yield_portions": {"type": "number"},
                                "creator_id": {"type": "string"},
                                "instructions": {"type": ["string", "null"]},
                                "source_url": {"type": ["string", "null"]},
                                "tags": {"type": "array", "items": {"type": "string"}},
                                "notes": {"type": ["string", "null"]},
                                "prep_minutes": {"type": ["number", "null"]},
                                "cook_minutes": {"type": ["number", "null"]},
                                "verification": {
                                    "type": "string",
                                    "enum": ["verified", "unverified"],
                                },
                                "draft_expires_at": {"type": ["string", "null"]},
                            },
                            "required": [
                                "id",
                                "name",
                                "yield_portions",
                                "creator_id",
                                "instructions",
                                "source_url",
                                "tags",
                                "notes",
                                "prep_minutes",
                                "cook_minutes",
                                "verification",
                                "draft_expires_at",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "unit": {"type": ["string", "null"]},
                            "note": {"type": ["string", "null"]},
                            "missing": {
                                "type": "array",
                                "items": {
                                    "type": "string",
                                    "enum": [
                                        "nutrition",
                                        "amount",
                                        "grams_per_each",
                                        "grams_per_ml",
                                    ],
                                },
                            },
                        },
                        "required": [
                            "id",
                            "food_id",
                            "display_name",
                            "amount",
                            "unit",
                            "note",
                            "missing",
                        ],
                        "additionalProperties": False,
                    },
                },
                "recipe_search_places": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "kind": {"type": "string"},
                            "url": {"type": ["string", "null"]},
                        },
                        "required": ["name", "kind", "url"],
                        "additionalProperties": False,
                    },
                },
                "verification": {
                    "anyOf": [
                        {"type": "string", "enum": ["verified", "unverified"]},
                        {"type": "null"},
                    ]
                },
                "problems": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "ingredient_id": {"type": ["string", "null"]},
                            "line": {"type": ["string", "null"]},
                        },
                        "required": ["code", "message", "ingredient_id", "line"],
                        "additionalProperties": False,
                    },
                },
                "mention_warnings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food": {"type": "string"},
                            "key": {"type": "string"},
                            "food_id": {"type": ["string", "null"]},
                            "excerpt": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "note": {"type": ["string", "null"]},
                            "message": {"type": "string"},
                        },
                        "required": [
                            "food",
                            "key",
                            "food_id",
                            "excerpt",
                            "amount",
                            "note",
                            "message",
                        ],
                        "additionalProperties": False,
                    },
                },
                "draft": {"type": "boolean"},
                "ready_to_save": {"type": "boolean"},
                "draft_expires_at": {"type": ["string", "null"]},
            },
            "required": [
                "status",
                "similar_foods",
                "recipe",
                "ingredients",
                "recipe_search_places",
                "verification",
                "problems",
                "mention_warnings",
                "draft",
                "ready_to_save",
                "draft_expires_at",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "text": {"type": "string"},
                "instructions": {"type": "string", "maxLength": 20000},
                "source_url": {"type": "string"},
                "name": {"type": "string"},
                "yield_portions": {"type": "number"},
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "unit": {"type": "string"},
                            "note": {"type": "string"},
                            "food_id": {"type": "string"},
                            "barcode": {"type": "string"},
                            "new_food": {
                                "description": "true after the person confirmed this is a new food, not one of the similar_foods candidates. Creates it without asking again.",
                                "type": "boolean",
                            },
                        },
                        "required": ["name"],
                    },
                },
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string"},
                "prep_minutes": {"type": "number"},
                "cook_minutes": {"type": "number"},
                "on_similar": {
                    "description": 'What to do when a new name is probably an existing food. "ask" (default) writes nothing and returns status "similar_foods" with the candidates so you can ask the person. "create" creates the new food anyway; use it only in unattended or scheduled runs, where the pair then shows up under Possible duplicates.',
                    "type": "string",
                    "enum": ["ask", "create"],
                },
            },
            "required": ["text"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["ok", "similar_foods"]},
                "similar_foods": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "candidates": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "food_id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "brand": {"type": ["string", "null"]},
                                        "why": {
                                            "type": "string",
                                            "enum": [
                                                "same_words",
                                                "contains_words",
                                                "word_match",
                                            ],
                                        },
                                    },
                                    "required": ["food_id", "name", "brand", "why"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["name", "candidates"],
                        "additionalProperties": False,
                    },
                },
                "recipe": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "name": {"type": "string"},
                                "yield_portions": {"type": "number"},
                                "creator_id": {"type": "string"},
                                "instructions": {"type": ["string", "null"]},
                                "source_url": {"type": ["string", "null"]},
                                "tags": {"type": "array", "items": {"type": "string"}},
                                "notes": {"type": ["string", "null"]},
                                "prep_minutes": {"type": ["number", "null"]},
                                "cook_minutes": {"type": ["number", "null"]},
                                "verification": {
                                    "type": "string",
                                    "enum": ["verified", "unverified"],
                                },
                                "draft_expires_at": {"type": ["string", "null"]},
                            },
                            "required": [
                                "id",
                                "name",
                                "yield_portions",
                                "creator_id",
                                "instructions",
                                "source_url",
                                "tags",
                                "notes",
                                "prep_minutes",
                                "cook_minutes",
                                "verification",
                                "draft_expires_at",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "food_id": {"type": ["string", "null"]},
                            "display_name": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "unit": {"type": ["string", "null"]},
                            "note": {"type": ["string", "null"]},
                            "missing": {
                                "type": "array",
                                "items": {
                                    "type": "string",
                                    "enum": [
                                        "nutrition",
                                        "amount",
                                        "grams_per_each",
                                        "grams_per_ml",
                                    ],
                                },
                            },
                        },
                        "required": [
                            "id",
                            "food_id",
                            "display_name",
                            "amount",
                            "unit",
                            "note",
                            "missing",
                        ],
                        "additionalProperties": False,
                    },
                },
                "recipe_search_places": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "kind": {"type": "string"},
                            "url": {"type": ["string", "null"]},
                        },
                        "required": ["name", "kind", "url"],
                        "additionalProperties": False,
                    },
                },
                "verification": {
                    "anyOf": [
                        {"type": "string", "enum": ["verified", "unverified"]},
                        {"type": "null"},
                    ]
                },
                "problems": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "ingredient_id": {"type": ["string", "null"]},
                            "line": {"type": ["string", "null"]},
                        },
                        "required": ["code", "message", "ingredient_id", "line"],
                        "additionalProperties": False,
                    },
                },
                "mention_warnings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food": {"type": "string"},
                            "key": {"type": "string"},
                            "food_id": {"type": ["string", "null"]},
                            "excerpt": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "note": {"type": ["string", "null"]},
                            "message": {"type": "string"},
                        },
                        "required": [
                            "food",
                            "key",
                            "food_id",
                            "excerpt",
                            "amount",
                            "note",
                            "message",
                        ],
                        "additionalProperties": False,
                    },
                },
                "draft": {"type": "boolean"},
                "ready_to_save": {"type": "boolean"},
                "draft_expires_at": {"type": ["string", "null"]},
            },
            "required": [
                "status",
                "similar_foods",
                "recipe",
                "ingredients",
                "recipe_search_places",
                "verification",
                "problems",
                "mention_warnings",
                "draft",
                "ready_to_save",
                "draft_expires_at",
            ],
            "additionalProperties": False,
        },
    },
)


IMPORT_RECIPE_FROM_URL_SPEC = tool_spec(
    "import_recipe_from_url",
    title="Import Recipe From URL",
    description="Import a recipe from a link. For a recipe website, reads the page's published recipe data. For a social post (Instagram, TikTok, Facebook, Threads, Pinterest, YouTube), returns status paste_needed when no text is given — ask the user to paste the caption (for Pinterest, first ask for the recipe website the pin links to, otherwise the recipe text), then call again with text. The household may have turned on an opt-in TikTok or Facebook reader; if status is still paste_needed, reader_failure explains why and you should ask for the caption. Never open, fetch, or browse the post yourself. When status is no_recipe_in_text, the caption has no recipe — ask the user to type it or send a screenshot. Returns unresolved_lines and problems so you can fix the draft and call verify_recipe. mention_warnings lists foods the steps use that the ingredients lack: they never block or unverify a recipe; ask the user, and call add_recipe_ingredient only if they say yes.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "HTTPS link to a recipe page or social post.",
                },
                "text": {
                    "description": "The caption or recipe the user pasted. Needed for Instagram, Facebook, Threads, TikTok, Pinterest and YouTube links.",
                    "type": "string",
                    "maxLength": 20000,
                },
                "credit": {
                    "description": "Optional creator name the user typed.",
                    "type": "string",
                    "maxLength": 120,
                },
                "retry": {
                    "description": "Check the link again even if Foodable remembers the site refusing or the page being gone.",
                    "type": "boolean",
                },
            },
            "required": ["url"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": [
                        "imported",
                        "unverified_needs_review",
                        "paste_needed",
                        "no_recipe_in_text",
                        "no_recipe_on_page",
                        "robots_disallowed",
                        "site_refused",
                        "not_found",
                        "timeout",
                        "duplicate",
                        "invalid_link",
                    ],
                },
                "recipe_id": {"type": ["string", "null"]},
                "recipe_name": {"type": ["string", "null"]},
                "verification": {
                    "anyOf": [
                        {"type": "string", "enum": ["verified", "unverified"]},
                        {"type": "null"},
                    ]
                },
                "problems": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "ingredient_id": {"type": ["string", "null"]},
                            "line": {"type": ["string", "null"]},
                        },
                        "required": ["code", "message", "ingredient_id", "line"],
                        "additionalProperties": False,
                    },
                },
                "source": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "kind": {"type": "string"},
                                "url": {"type": ["string", "null"]},
                                "label": {"type": "string"},
                            },
                            "required": ["kind", "url", "label"],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "unresolved_lines": {"type": "array", "items": {"type": "string"}},
                "reader_failure": {"type": ["string", "null"]},
                "message": {"type": "string"},
                "from_memory": {"type": "boolean"},
                "remembered_until": {"type": ["string", "null"]},
                "mention_warnings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food": {"type": "string"},
                            "key": {"type": "string"},
                            "food_id": {"type": ["string", "null"]},
                            "excerpt": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "note": {"type": ["string", "null"]},
                            "message": {"type": "string"},
                        },
                        "required": [
                            "food",
                            "key",
                            "food_id",
                            "excerpt",
                            "amount",
                            "note",
                            "message",
                        ],
                        "additionalProperties": False,
                    },
                },
                "draft": {"type": "boolean"},
                "ready_to_save": {"type": "boolean"},
                "draft_expires_at": {"type": ["string", "null"]},
            },
            "required": [
                "status",
                "recipe_id",
                "recipe_name",
                "verification",
                "problems",
                "source",
                "unresolved_lines",
                "reader_failure",
                "message",
                "from_memory",
                "remembered_until",
                "mention_warnings",
                "draft",
                "ready_to_save",
                "draft_expires_at",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "HTTPS link to a recipe page or social post.",
                },
                "text": {
                    "description": "The caption or recipe the user pasted. Needed for Instagram, Facebook, Threads, TikTok, Pinterest and YouTube links.",
                    "type": "string",
                    "maxLength": 20000,
                },
                "credit": {
                    "description": "Optional creator name the user typed.",
                    "type": "string",
                    "maxLength": 120,
                },
                "retry": {
                    "description": "Check the link again even if Foodable remembers the site refusing or the page being gone.",
                    "type": "boolean",
                },
            },
            "required": ["url"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": [
                        "imported",
                        "unverified_needs_review",
                        "paste_needed",
                        "no_recipe_in_text",
                        "no_recipe_on_page",
                        "robots_disallowed",
                        "site_refused",
                        "not_found",
                        "timeout",
                        "duplicate",
                        "invalid_link",
                    ],
                },
                "recipe_id": {"type": ["string", "null"]},
                "recipe_name": {"type": ["string", "null"]},
                "verification": {
                    "anyOf": [
                        {"type": "string", "enum": ["verified", "unverified"]},
                        {"type": "null"},
                    ]
                },
                "problems": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "ingredient_id": {"type": ["string", "null"]},
                            "line": {"type": ["string", "null"]},
                        },
                        "required": ["code", "message", "ingredient_id", "line"],
                        "additionalProperties": False,
                    },
                },
                "source": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "kind": {"type": "string"},
                                "url": {"type": ["string", "null"]},
                                "label": {"type": "string"},
                            },
                            "required": ["kind", "url", "label"],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "unresolved_lines": {"type": "array", "items": {"type": "string"}},
                "reader_failure": {"type": ["string", "null"]},
                "message": {"type": "string"},
                "from_memory": {"type": "boolean"},
                "remembered_until": {"type": ["string", "null"]},
                "mention_warnings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food": {"type": "string"},
                            "key": {"type": "string"},
                            "food_id": {"type": ["string", "null"]},
                            "excerpt": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "note": {"type": ["string", "null"]},
                            "message": {"type": "string"},
                        },
                        "required": [
                            "food",
                            "key",
                            "food_id",
                            "excerpt",
                            "amount",
                            "note",
                            "message",
                        ],
                        "additionalProperties": False,
                    },
                },
                "draft": {"type": "boolean"},
                "ready_to_save": {"type": "boolean"},
                "draft_expires_at": {"type": ["string", "null"]},
            },
            "required": [
                "status",
                "recipe_id",
                "recipe_name",
                "verification",
                "problems",
                "source",
                "unresolved_lines",
                "reader_failure",
                "message",
                "from_memory",
                "remembered_until",
                "mention_warnings",
                "draft",
                "ready_to_save",
                "draft_expires_at",
            ],
            "additionalProperties": False,
        },
    },
)


IMPORT_SHARED_RECIPE_SPEC = tool_spec(
    "import_shared_recipe",
    title="Import Shared Recipe",
    description='Import a recipe that another Foodable household shared, as a new copy in this household (later edits on either side do not sync). Give either url (the share link, https://…/s/…, which Foodable fetches) or document (the recipe\'s JSON, pasted). Each ingredient is matched by name to a food the household already has, which is never changed, or created with the nutrition the document ships; a value the document leaves out stays unknown, so the recipe can show as incomplete until it is filled in. A recipe whose name is already taken is saved as "Name (2)". Returns status imported with the new recipe id, its name and how many ingredients matched or were created, or status failed with an error_code and a message saying what to fix; nothing is written when it fails.',
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "url": {
                    "description": "A share link another Foodable made, https://…/s/<token>. Not both url and document.",
                    "type": "string",
                },
                "document": {
                    "description": "The shared recipe's JSON, as text. Not both url and document.",
                    "type": "string",
                },
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["imported", "failed"]},
                "recipe_id": {"type": ["string", "null"]},
                "recipe_name": {"type": ["string", "null"]},
                "renamed_from": {"type": ["string", "null"]},
                "matched": {"type": "number"},
                "created": {"type": "number"},
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "food_id": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["matched", "created"],
                            },
                        },
                        "required": ["name", "food_id", "status"],
                        "additionalProperties": False,
                    },
                },
                "error_code": {
                    "anyOf": [
                        {
                            "type": "string",
                            "enum": [
                                "not_share_link",
                                "not_found",
                                "unreachable",
                                "too_large",
                                "not_recipe",
                                "unsupported_version",
                                "invalid_input",
                            ],
                        },
                        {"type": "null"},
                    ]
                },
                "message": {"type": "string"},
            },
            "required": [
                "status",
                "recipe_id",
                "recipe_name",
                "renamed_from",
                "matched",
                "created",
                "ingredients",
                "error_code",
                "message",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "url": {
                    "description": "A share link another Foodable made, https://…/s/<token>. Not both url and document.",
                    "type": "string",
                },
                "document": {
                    "description": "The shared recipe's JSON, as text. Not both url and document.",
                    "type": "string",
                },
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["imported", "failed"]},
                "recipe_id": {"type": ["string", "null"]},
                "recipe_name": {"type": ["string", "null"]},
                "renamed_from": {"type": ["string", "null"]},
                "matched": {"type": "number"},
                "created": {"type": "number"},
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "food_id": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["matched", "created"],
                            },
                        },
                        "required": ["name", "food_id", "status"],
                        "additionalProperties": False,
                    },
                },
                "error_code": {
                    "anyOf": [
                        {
                            "type": "string",
                            "enum": [
                                "not_share_link",
                                "not_found",
                                "unreachable",
                                "too_large",
                                "not_recipe",
                                "unsupported_version",
                                "invalid_input",
                            ],
                        },
                        {"type": "null"},
                    ]
                },
                "message": {"type": "string"},
            },
            "required": [
                "status",
                "recipe_id",
                "recipe_name",
                "renamed_from",
                "matched",
                "created",
                "ingredients",
                "error_code",
                "message",
            ],
            "additionalProperties": False,
        },
    },
)


LIST_RECIPES_SPEC = tool_spec(
    "list_recipes",
    title="List Recipes",
    description="List household recipes. Filter by tag, recipes whose fridge stock fully covers every ingredient (can_make_now), or recipes safe for a member (no catalog allergen hits and no dislikes). `filters`: all must hold; `favourites` is your own stars, `cookable` is can_make_now. `query`: name contains. `verification: unverified` lists drafts instead.",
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
                "tag": {"type": "string"},
                "can_make_now": {"type": "boolean"},
                "safe_for": {"type": "string"},
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
                "filters": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["cookable", "protein", "quick", "favourites"],
                    },
                },
                "query": {"type": "string"},
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "recipes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "yield_portions": {"type": "number"},
                            "creator_id": {"type": "string"},
                            "instructions": {"type": ["string", "null"]},
                            "source_url": {"type": ["string", "null"]},
                            "tags": {"type": "array", "items": {"type": "string"}},
                            "notes": {"type": ["string", "null"]},
                            "prep_minutes": {"type": ["number", "null"]},
                            "cook_minutes": {"type": ["number", "null"]},
                            "verification": {
                                "type": "string",
                                "enum": ["verified", "unverified"],
                            },
                            "draft_expires_at": {"type": ["string", "null"]},
                        },
                        "required": [
                            "id",
                            "name",
                            "yield_portions",
                            "creator_id",
                            "instructions",
                            "source_url",
                            "tags",
                            "notes",
                            "prep_minutes",
                            "cook_minutes",
                            "verification",
                            "draft_expires_at",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["recipes"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "tag": {"type": "string"},
                "can_make_now": {"type": "boolean"},
                "safe_for": {"type": "string"},
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
                "filters": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["cookable", "protein", "quick", "favourites"],
                    },
                },
                "query": {"type": "string"},
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "recipes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "yield_portions": {"type": "number"},
                            "creator_id": {"type": "string"},
                            "instructions": {"type": ["string", "null"]},
                            "source_url": {"type": ["string", "null"]},
                            "tags": {"type": "array", "items": {"type": "string"}},
                            "notes": {"type": ["string", "null"]},
                            "prep_minutes": {"type": ["number", "null"]},
                            "cook_minutes": {"type": ["number", "null"]},
                            "verification": {
                                "type": "string",
                                "enum": ["verified", "unverified"],
                            },
                            "draft_expires_at": {"type": ["string", "null"]},
                        },
                        "required": [
                            "id",
                            "name",
                            "yield_portions",
                            "creator_id",
                            "instructions",
                            "source_url",
                            "tags",
                            "notes",
                            "prep_minutes",
                            "cook_minutes",
                            "verification",
                            "draft_expires_at",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["recipes"],
            "additionalProperties": False,
        },
    },
)


LIST_SHARE_LINKS_SPEC = tool_spec(
    "list_share_links",
    title="List Share Links",
    description="List the household's active share links (not revoked, not expired): id, kind, the recipe name for a recipe link, when it was made and who made it, and when it expires. The link addresses themselves cannot be recovered; create a new link to get one.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {"type": "object", "properties": {}},
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "links": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "kind": {
                                "type": "string",
                                "enum": ["recipe", "grocery_list"],
                            },
                            "target_id": {"type": ["string", "null"]},
                            "recipe_name": {"type": ["string", "null"]},
                            "created_at": {"type": "string"},
                            "expires_at": {"type": ["string", "null"]},
                            "created_by": {"type": ["string", "null"]},
                            "created_by_name": {"type": ["string", "null"]},
                        },
                        "required": [
                            "id",
                            "kind",
                            "target_id",
                            "recipe_name",
                            "created_at",
                            "expires_at",
                            "created_by",
                            "created_by_name",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["links"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {"type": "object", "properties": {}},
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "links": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "kind": {
                                "type": "string",
                                "enum": ["recipe", "grocery_list"],
                            },
                            "target_id": {"type": ["string", "null"]},
                            "recipe_name": {"type": ["string", "null"]},
                            "created_at": {"type": "string"},
                            "expires_at": {"type": ["string", "null"]},
                            "created_by": {"type": ["string", "null"]},
                            "created_by_name": {"type": ["string", "null"]},
                        },
                        "required": [
                            "id",
                            "kind",
                            "target_id",
                            "recipe_name",
                            "created_at",
                            "expires_at",
                            "created_by",
                            "created_by_name",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["links"],
            "additionalProperties": False,
        },
    },
)


LOG_RECIPE_PORTION_SPEC = tool_spec(
    "log_recipe_portion",
    title="Log Recipe Portion",
    description="Log a meal as one recipe portion. Per-person macros come from the recipe's catalog foods (macrosForPerson). Prefer this when the user ate a known household recipe rather than estimating free-text macros.",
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
                "recipe_id": {
                    "type": "string",
                    "description": "Recipe to log a portion of.",
                },
                "portions": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "How many portions of the recipe were eaten.",
                },
                "meal_type": {
                    "description": "Type of meal. Defaults to snack when omitted.",
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
                "logged_at": {
                    "description": 'When this actually happened (defaults to now). Accepts a full ISO 8601 timestamp with an offset or Z ("2026-01-05T08:30:00+02:00"), an offset-less local time ("2026-01-05T08:30"), or a bare date ("2026-01-05", anchored at local noon). Offset-less values are resolved in the user\'s saved timezone, so pass the local time exactly as the user gives it and do NOT convert it to UTC yourself. Do NOT ask the user what time it is. If you don\'t know the current date or time, omit this field entirely and the server stamps the entry with the current time. Only supply it for an entry that happened at some other moment, and call get_current_time if you need the user\'s local clock to work that moment out. A meal may be logged on any past day and on any day up to a year ahead (to pre-log it).',
                    "type": "string",
                },
                "through": {
                    "description": 'Log the same portion on every day from the logged_at day through this day (YYYY-MM-DD, both ends included, at most 62 days): one meal per day at the same local time, all sharing one batch that "Delete this and later" removes together. Omit it for a single meal. With no logged_at the range starts today.',
                    "type": "string",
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
            "required": ["recipe_id", "portions", "user_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["logged", "updated"]},
                "status": {"type": "string", "enum": ["ok", "similar_foods"]},
                "similar_foods": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "candidates": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "food_id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "brand": {"type": ["string", "null"]},
                                        "why": {
                                            "type": "string",
                                            "enum": [
                                                "same_words",
                                                "contains_words",
                                                "word_match",
                                            ],
                                        },
                                    },
                                    "required": ["food_id", "name", "brand", "why"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["name", "candidates"],
                        "additionalProperties": False,
                    },
                },
                "date": {"type": "string"},
                "drink_unit": {
                    "anyOf": [
                        {"type": "string", "enum": ["us", "uk"]},
                        {"type": "null"},
                    ]
                },
                "hidden_nutrients": {"type": "array", "items": {"type": "string"}},
                "logged_meal": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "description": {"type": "string"},
                                "meal_type": {"type": ["string", "null"]},
                                "calories": {"type": ["number", "null"]},
                                "protein_g": {"type": ["number", "null"]},
                                "carbs_g": {"type": ["number", "null"]},
                                "fat_g": {"type": ["number", "null"]},
                                "fiber_g": {"type": ["number", "null"]},
                                "sugar_g": {"type": ["number", "null"]},
                                "alcohol_g": {"type": ["number", "null"]},
                                "caffeine_mg": {"type": ["number", "null"]},
                            },
                            "required": [
                                "description",
                                "meal_type",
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
                        {"type": "null"},
                    ]
                },
                "has_goals": {"type": "boolean"},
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
                "action",
                "status",
                "similar_foods",
                "date",
                "drink_unit",
                "logged_meal",
                "has_goals",
                "goals",
                "totals",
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
                "recipe_id": {
                    "type": "string",
                    "description": "Recipe to log a portion of.",
                },
                "portions": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "How many portions of the recipe were eaten.",
                },
                "meal_type": {
                    "description": "Type of meal. Defaults to snack when omitted.",
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
                "logged_at": {
                    "description": 'When this actually happened (defaults to now). Accepts a full ISO 8601 timestamp with an offset or Z ("2026-01-05T08:30:00+02:00"), an offset-less local time ("2026-01-05T08:30"), or a bare date ("2026-01-05", anchored at local noon). Offset-less values are resolved in the user\'s saved timezone, so pass the local time exactly as the user gives it and do NOT convert it to UTC yourself. Do NOT ask the user what time it is. If you don\'t know the current date or time, omit this field entirely and the server stamps the entry with the current time. Only supply it for an entry that happened at some other moment, and call get_current_time if you need the user\'s local clock to work that moment out. A meal may be logged on any past day and on any day up to a year ahead (to pre-log it).',
                    "type": "string",
                },
                "through": {
                    "description": 'Log the same portion on every day from the logged_at day through this day (YYYY-MM-DD, both ends included, at most 62 days): one meal per day at the same local time, all sharing one batch that "Delete this and later" removes together. Omit it for a single meal. With no logged_at the range starts today.',
                    "type": "string",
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
            "required": ["recipe_id", "portions"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["logged", "updated"]},
                "status": {"type": "string", "enum": ["ok", "similar_foods"]},
                "similar_foods": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "candidates": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "food_id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "brand": {"type": ["string", "null"]},
                                        "why": {
                                            "type": "string",
                                            "enum": [
                                                "same_words",
                                                "contains_words",
                                                "word_match",
                                            ],
                                        },
                                    },
                                    "required": ["food_id", "name", "brand", "why"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["name", "candidates"],
                        "additionalProperties": False,
                    },
                },
                "date": {"type": "string"},
                "drink_unit": {
                    "anyOf": [
                        {"type": "string", "enum": ["us", "uk"]},
                        {"type": "null"},
                    ]
                },
                "hidden_nutrients": {"type": "array", "items": {"type": "string"}},
                "logged_meal": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "description": {"type": "string"},
                                "meal_type": {"type": ["string", "null"]},
                                "calories": {"type": ["number", "null"]},
                                "protein_g": {"type": ["number", "null"]},
                                "carbs_g": {"type": ["number", "null"]},
                                "fat_g": {"type": ["number", "null"]},
                                "fiber_g": {"type": ["number", "null"]},
                                "sugar_g": {"type": ["number", "null"]},
                                "alcohol_g": {"type": ["number", "null"]},
                                "caffeine_mg": {"type": ["number", "null"]},
                            },
                            "required": [
                                "description",
                                "meal_type",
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
                        {"type": "null"},
                    ]
                },
                "has_goals": {"type": "boolean"},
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
                "action",
                "status",
                "similar_foods",
                "date",
                "drink_unit",
                "logged_meal",
                "has_goals",
                "goals",
                "totals",
                "meals",
            ],
            "additionalProperties": False,
        },
    },
)


PLAN_RECIPE_SPEC = tool_spec(
    "plan_recipe",
    title="Plan Recipe",
    description="Put a recipe on the household's week plan for a day and meal slot. `date` is YYYY-MM-DD in the household's calendar and must be today or later; `slot` is breakfast, lunch, dinner or snack; `servings` defaults to the recipe's yield. A recipe already on that day and slot (once or by a repeat) comes back unchanged (already_planned true), whatever servings; servings change in the app. Repeats of one recipe and slot may not overlap. `repeat` (default once) plans it from `date` weekly, daily, on weekdays (Mon-Fri) or on `days` (0 = Sunday to 6); plan_id is its first day. `member_ids`: who eats it; the plan is their saved portions added up (`servings` ignored), and the week's needs use each one's own version.",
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
                "recipe_id": {"type": "string"},
                "date": {"type": "string", "description": "The day, YYYY-MM-DD."},
                "slot": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
                "servings": {"type": "number"},
                "repeat": {
                    "type": "string",
                    "enum": ["once", "weekly", "daily", "weekdays", "days"],
                },
                "member_ids": {"type": "array", "items": {"type": "string"}},
                "days": {"type": "array", "items": {"type": "number"}},
            },
            "required": ["recipe_id", "date", "slot"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "plan": {
                    "type": "object",
                    "properties": {
                        "plan_id": {"type": "string"},
                        "recipe_id": {"type": "string"},
                        "recipe_name": {"type": "string"},
                        "date": {"type": "string"},
                        "slot": {
                            "type": "string",
                            "enum": ["breakfast", "lunch", "dinner", "snack"],
                        },
                        "servings": {"type": "number"},
                        "repeats": {"type": "boolean"},
                        "member_ids": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": [
                        "plan_id",
                        "recipe_id",
                        "recipe_name",
                        "date",
                        "slot",
                        "servings",
                    ],
                    "additionalProperties": False,
                },
                "already_planned": {"type": "boolean"},
            },
            "required": ["plan", "already_planned"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "date": {"type": "string", "description": "The day, YYYY-MM-DD."},
                "slot": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
                "servings": {"type": "number"},
                "repeat": {
                    "type": "string",
                    "enum": ["once", "weekly", "daily", "weekdays", "days"],
                },
                "member_ids": {"type": "array", "items": {"type": "string"}},
                "days": {"type": "array", "items": {"type": "number"}},
            },
            "required": ["recipe_id", "date", "slot"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "plan": {
                    "type": "object",
                    "properties": {
                        "plan_id": {"type": "string"},
                        "recipe_id": {"type": "string"},
                        "recipe_name": {"type": "string"},
                        "date": {"type": "string"},
                        "slot": {
                            "type": "string",
                            "enum": ["breakfast", "lunch", "dinner", "snack"],
                        },
                        "servings": {"type": "number"},
                        "repeats": {"type": "boolean"},
                        "member_ids": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": [
                        "plan_id",
                        "recipe_id",
                        "recipe_name",
                        "date",
                        "slot",
                        "servings",
                    ],
                    "additionalProperties": False,
                },
                "already_planned": {"type": "boolean"},
            },
            "required": ["plan", "already_planned"],
            "additionalProperties": False,
        },
    },
)


LOG_RECIPE_FOR_PEOPLE_SPEC = tool_spec(
    "log_recipe_for_people",
    title="Log Recipe For People",
    description="Log a saved recipe as meals in the household members' own logs: one meal per person per day, each built from that person's portions of the recipe and the version of it they eat, on `date` (or every day through `through`, at most 62) as `meal_type`. Use it to pre-log what the household will eat, or to log a meal cooked for several people at once; the meals count in each person's day like any other, and a day ahead shows with the meals on Today. Members of the household only; without `member_ids` it logs everyone, at their saved portions. A draft recipe is refused. Pass `idempotency_key` so a repeat writes nothing more. Two or more days share one batch that `delete_meal` with scope following removes together.",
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
                "recipe_id": {"type": "string", "description": "Saved recipe to log."},
                "date": {
                    "type": "string",
                    "description": "The day, YYYY-MM-DD, in each person's own timezone (their meal is logged at local noon). Any past day, or a day up to a year ahead to pre-log it.",
                },
                "through": {
                    "type": "string",
                    "description": 'Log every day from date through this day (YYYY-MM-DD, both ends included, at most 62 days): one meal per person per day, all sharing one batch that "Delete this and later" removes together. Omit it for a single day.',
                },
                "meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                    "description": "The meal this is logged under.",
                },
                "member_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Household members to log it for (each once, at least one). Omit it for every member.",
                },
                "portions": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Portions for each person named (at most 999). Omit it to use each person's saved portion of this recipe (one when they have none).",
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "A key for this log, at most 200 characters: repeating the call with it writes nothing more and answers the first call's meals.",
                },
            },
            "required": ["recipe_id", "date", "meal_type"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "meal_ids": {"type": "array", "items": {"type": "string"}},
                "log_batch_id": {"type": ["string", "null"]},
            },
            "required": ["meal_ids", "log_batch_id"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string", "description": "Saved recipe to log."},
                "date": {
                    "type": "string",
                    "description": "The day, YYYY-MM-DD, in each person's own timezone (their meal is logged at local noon). Any past day, or a day up to a year ahead to pre-log it.",
                },
                "through": {
                    "type": "string",
                    "description": 'Log every day from date through this day (YYYY-MM-DD, both ends included, at most 62 days): one meal per person per day, all sharing one batch that "Delete this and later" removes together. Omit it for a single day.',
                },
                "meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                    "description": "The meal this is logged under.",
                },
                "member_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Household members to log it for (each once, at least one). Omit it for every member.",
                },
                "portions": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Portions for each person named (at most 999). Omit it to use each person's saved portion of this recipe (one when they have none).",
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "A key for this log, at most 200 characters: repeating the call with it writes nothing more and answers the first call's meals.",
                },
            },
            "required": ["recipe_id", "date", "meal_type"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "meal_ids": {"type": "array", "items": {"type": "string"}},
                "log_batch_id": {"type": ["string", "null"]},
            },
            "required": ["meal_ids", "log_batch_id"],
            "additionalProperties": False,
        },
    },
)


REMOVE_RECIPE_INGREDIENT_SPEC = tool_spec(
    "remove_recipe_ingredient",
    title="Remove Recipe Ingredient",
    description="Remove an ingredient from a recipe.",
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
                "recipe_id": {"type": "string"},
                "ingredient_id": {"type": "string"},
            },
            "required": ["recipe_id", "ingredient_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "ingredient_id": {"type": "string"},
            },
            "required": ["recipe_id", "ingredient_id"],
        },
        "outputSchema": None,
    },
)


REORDER_RECIPE_INGREDIENTS_SPEC = tool_spec(
    "reorder_recipe_ingredients",
    title="Reorder Recipe Ingredients",
    description="Set the ingredient order for a recipe. Pass every ingredient id exactly once.",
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
                "recipe_id": {"type": "string"},
                "ingredient_ids": {
                    "minItems": 1,
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["recipe_id", "ingredient_ids"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "ingredient_ids": {
                    "minItems": 1,
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["recipe_id", "ingredient_ids"],
        },
        "outputSchema": None,
    },
)


REVOKE_SHARE_LINK_SPEC = tool_spec(
    "revoke_share_link",
    title="Revoke Share Link",
    description="Revoke a share link of this household by id (from list_share_links or create_share_link): the link stops working at once. Revoking a link that is already revoked succeeds and changes nothing; an unknown id, or one from another household, is not found.",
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
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["recipe", "grocery_list"]},
                "revoked_at": {"type": "string"},
            },
            "required": ["id", "kind", "revoked_at"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["recipe", "grocery_list"]},
                "revoked_at": {"type": "string"},
            },
            "required": ["id", "kind", "revoked_at"],
            "additionalProperties": False,
        },
    },
)


SAVE_RECIPE_SPEC = tool_spec(
    "save_recipe",
    title="Save Recipe",
    description="Save an imported draft as a household recipe. Call it only when the person says so in chat. It saves only when the check passes, else lists what is left.",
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
            "properties": {"recipe_id": {"type": "string"}},
            "required": ["recipe_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["saved", "already_saved", "not_ready"],
                },
                "recipe_id": {"type": "string"},
                "recipe_name": {"type": "string"},
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
                "problems": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "ingredient_id": {"type": ["string", "null"]},
                            "line": {"type": ["string", "null"]},
                        },
                        "required": ["code", "message", "ingredient_id", "line"],
                        "additionalProperties": False,
                    },
                    "description": "what is left to fix when the check refused the save",
                },
            },
            "required": [
                "status",
                "recipe_id",
                "recipe_name",
                "verification",
                "problems",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"recipe_id": {"type": "string"}},
            "required": ["recipe_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["saved", "already_saved", "not_ready"],
                },
                "recipe_id": {"type": "string"},
                "recipe_name": {"type": "string"},
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
                "problems": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "ingredient_id": {"type": ["string", "null"]},
                            "line": {"type": ["string", "null"]},
                        },
                        "required": ["code", "message", "ingredient_id", "line"],
                        "additionalProperties": False,
                    },
                    "description": "what is left to fix when the check refused the save",
                },
            },
            "required": [
                "status",
                "recipe_id",
                "recipe_name",
                "verification",
                "problems",
            ],
            "additionalProperties": False,
        },
    },
)


SET_RECIPE_PORTION_SPEC = tool_spec(
    "set_recipe_portion",
    title="Set Recipe Portion",
    description="Set how many portions a member eats of a recipe: the person you act for (on a household token, the owner), or anyone when you act for the owner.",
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
                "recipe_id": {"type": "string"},
                "member_id": {"type": "string"},
                "portion_count": {"type": "number"},
            },
            "required": ["recipe_id", "member_id", "portion_count"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "member_id": {"type": "string"},
                "portion_count": {"type": "number"},
            },
            "required": ["recipe_id", "member_id", "portion_count"],
        },
        "outputSchema": None,
    },
)


SET_RECIPE_VARIANT_SPEC = tool_spec(
    "set_recipe_variant",
    title="Set Recipe Version",
    description="Change a member's own version of a recipe, one ingredient at a time; the base stays as it is. The member is the person you act for (on a household token, the owner), or anyone when you act for the owner. action: remove, amount (amount and unit; no amount is to taste), food (another food in its place, optionally with an amount), add (food_id, amount and unit). ingredient_id is the base ingredient, except for add. Setting it again replaces the change. Cook, groceries, the week plan and logged meals use each member's version.",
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
                "recipe_id": {"type": "string"},
                "member_id": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": ["remove", "amount", "food", "add"],
                },
                "ingredient_id": {"type": "string"},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": "string"},
                "food_id": {"type": "string"},
            },
            "required": ["recipe_id", "member_id", "action"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "member_id": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": ["remove", "amount", "food", "add"],
                },
                "ingredient_id": {"type": "string"},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": "string"},
                "food_id": {"type": "string"},
            },
            "required": ["recipe_id", "member_id", "action"],
        },
        "outputSchema": None,
    },
)


UNPLAN_RECIPE_SPEC = tool_spec(
    "unplan_recipe",
    title="Unplan Recipe",
    description="Remove one entry from the household's week plan by its plan_id (from get_week_plan or plan_recipe). A repeating plan's day (`repeats: true`) goes alone (scope day, default) or with its whole series from that day on (scope series): ask the person which, never choose. The recipe is untouched.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "plan_id": {"type": "string"},
                "scope": {"type": "string", "enum": ["day", "series"]},
            },
            "required": ["plan_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "removed": {"type": "boolean", "const": True},
                "plan_id": {"type": "string"},
            },
            "required": ["removed", "plan_id"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "plan_id": {"type": "string"},
                "scope": {"type": "string", "enum": ["day", "series"]},
            },
            "required": ["plan_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "removed": {"type": "boolean", "const": True},
                "plan_id": {"type": "string"},
            },
            "required": ["removed", "plan_id"],
            "additionalProperties": False,
        },
    },
)


UPDATE_PLAN_SPEC = tool_spec(
    "update_plan",
    title="Update Plan",
    description="Change one week-plan entry by plan_id: `recipe_id`, `date` (YYYY-MM-DD, today or later), `slot`, `servings`, `repeat`, `days` (0 = Sunday). Only fields that differ change. On a repeating plan's day, recipe, date, slot and servings change that day only; `repeat` or `days` change the series from that day on. The plan_id in the answer is the entry's now: it can differ from the one you passed.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "plan_id": {"type": "string"},
                "recipe_id": {"type": "string"},
                "date": {"type": "string"},
                "slot": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
                "servings": {"type": "number"},
                "repeat": {
                    "type": "string",
                    "enum": ["once", "weekly", "daily", "weekdays", "days"],
                },
                "days": {"type": "array", "items": {"type": "number"}},
            },
            "required": ["plan_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "plan": {
                    "type": "object",
                    "properties": {
                        "plan_id": {"type": "string"},
                        "recipe_id": {"type": "string"},
                        "recipe_name": {"type": "string"},
                        "date": {"type": "string"},
                        "slot": {
                            "type": "string",
                            "enum": ["breakfast", "lunch", "dinner", "snack"],
                        },
                        "servings": {"type": "number"},
                        "repeats": {"type": "boolean"},
                        "member_ids": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": [
                        "plan_id",
                        "recipe_id",
                        "recipe_name",
                        "date",
                        "slot",
                        "servings",
                    ],
                    "additionalProperties": False,
                },
                "repeat": {
                    "type": "string",
                    "enum": ["once", "weekly", "daily", "weekdays", "days"],
                },
                "changed": {"type": "boolean"},
                "already_planned": {"type": "boolean"},
            },
            "required": ["plan", "repeat", "changed", "already_planned"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "plan_id": {"type": "string"},
                "recipe_id": {"type": "string"},
                "date": {"type": "string"},
                "slot": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
                "servings": {"type": "number"},
                "repeat": {
                    "type": "string",
                    "enum": ["once", "weekly", "daily", "weekdays", "days"],
                },
                "days": {"type": "array", "items": {"type": "number"}},
            },
            "required": ["plan_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "plan": {
                    "type": "object",
                    "properties": {
                        "plan_id": {"type": "string"},
                        "recipe_id": {"type": "string"},
                        "recipe_name": {"type": "string"},
                        "date": {"type": "string"},
                        "slot": {
                            "type": "string",
                            "enum": ["breakfast", "lunch", "dinner", "snack"],
                        },
                        "servings": {"type": "number"},
                        "repeats": {"type": "boolean"},
                        "member_ids": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": [
                        "plan_id",
                        "recipe_id",
                        "recipe_name",
                        "date",
                        "slot",
                        "servings",
                    ],
                    "additionalProperties": False,
                },
                "repeat": {
                    "type": "string",
                    "enum": ["once", "weekly", "daily", "weekdays", "days"],
                },
                "changed": {"type": "boolean"},
                "already_planned": {"type": "boolean"},
            },
            "required": ["plan", "repeat", "changed", "already_planned"],
            "additionalProperties": False,
        },
    },
)


UPDATE_RECIPE_SPEC = tool_spec(
    "update_recipe",
    title="Update Recipe",
    description="Update a recipe's name, yield, instructions, source URL, tags, notes, or prep and cook times.",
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
                "id": {"type": "string"},
                "name": {"type": "string"},
                "yield_portions": {"type": "number"},
                "instructions": {
                    "description": 'Method steps, one per line. Leave a blank line between steps to write one step over several lines. Numbering ("1.", "Step 2:") is optional and stripped on display. null clears them.',
                    "type": ["string", "null"],
                },
                "source_url": {"type": ["string", "null"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": ["string", "null"]},
                "prep_minutes": {"type": ["number", "null"]},
                "cook_minutes": {"type": ["number", "null"]},
            },
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "yield_portions": {"type": "number"},
                "creator_id": {"type": "string"},
                "instructions": {"type": ["string", "null"]},
                "source_url": {"type": ["string", "null"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": ["string", "null"]},
                "prep_minutes": {"type": ["number", "null"]},
                "cook_minutes": {"type": ["number", "null"]},
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
                "draft_expires_at": {"type": ["string", "null"]},
            },
            "required": [
                "id",
                "name",
                "yield_portions",
                "creator_id",
                "instructions",
                "source_url",
                "tags",
                "notes",
                "prep_minutes",
                "cook_minutes",
                "verification",
                "draft_expires_at",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "yield_portions": {"type": "number"},
                "instructions": {
                    "description": 'Method steps, one per line. Leave a blank line between steps to write one step over several lines. Numbering ("1.", "Step 2:") is optional and stripped on display. null clears them.',
                    "type": ["string", "null"],
                },
                "source_url": {"type": ["string", "null"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": ["string", "null"]},
                "prep_minutes": {"type": ["number", "null"]},
                "cook_minutes": {"type": ["number", "null"]},
            },
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "yield_portions": {"type": "number"},
                "creator_id": {"type": "string"},
                "instructions": {"type": ["string", "null"]},
                "source_url": {"type": ["string", "null"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": ["string", "null"]},
                "prep_minutes": {"type": ["number", "null"]},
                "cook_minutes": {"type": ["number", "null"]},
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
                "draft_expires_at": {"type": ["string", "null"]},
            },
            "required": [
                "id",
                "name",
                "yield_portions",
                "creator_id",
                "instructions",
                "source_url",
                "tags",
                "notes",
                "prep_minutes",
                "cook_minutes",
                "verification",
                "draft_expires_at",
            ],
            "additionalProperties": False,
        },
    },
)


UPDATE_RECIPE_INGREDIENT_SPEC = tool_spec(
    "update_recipe_ingredient",
    title="Update Recipe Ingredient",
    description="Update a recipe ingredient amount, unit, or note (for example diced or room temp), or swap its food with food_id (the line keeps its place, note and amount unless you send them). Leave amount null for to-taste / never-measured ingredients; never send 0.",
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
                "recipe_id": {"type": "string"},
                "ingredient_id": {"type": "string"},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": "string"},
                "note": {"type": ["string", "null"]},
                "food_id": {"type": "string"},
            },
            "required": ["recipe_id", "ingredient_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "ingredient_id": {"type": "string"},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": "string"},
                "note": {"type": ["string", "null"]},
                "food_id": {"type": "string"},
            },
            "required": ["recipe_id", "ingredient_id"],
        },
        "outputSchema": None,
    },
)


VERIFY_RECIPE_SPEC = tool_spec(
    "verify_recipe",
    title="Verify Recipe",
    description="Run the deterministic check on a recipe. It never saves a draft (save_recipe does). Use after fixing an imported draft. It also lists mention_warnings (foods the steps use that the ingredients lack), which never affect the result. Pass resolved_lines with the unresolved import lines you have dealt with (added as ingredients, or not needed); they are removed before the check runs, and any other unresolved lines still count.",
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
                "recipe_id": {"type": "string"},
                "resolved_lines": {
                    "description": "Unresolved import lines you have handled, copied exactly from get_recipe.",
                    "maxItems": 200,
                    "type": "array",
                    "items": {"type": "string", "maxLength": 2000},
                },
            },
            "required": ["recipe_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["verified", "unverified", "not_found"],
                },
                "recipe_id": {"type": "string"},
                "verification": {
                    "anyOf": [
                        {"type": "string", "enum": ["verified", "unverified"]},
                        {"type": "null"},
                    ]
                },
                "problems": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "ingredient_id": {"type": ["string", "null"]},
                            "line": {"type": ["string", "null"]},
                        },
                        "required": ["code", "message", "ingredient_id", "line"],
                        "additionalProperties": False,
                    },
                },
                "mention_warnings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food": {"type": "string"},
                            "key": {"type": "string"},
                            "food_id": {"type": ["string", "null"]},
                            "excerpt": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "note": {"type": ["string", "null"]},
                            "message": {"type": "string"},
                        },
                        "required": [
                            "food",
                            "key",
                            "food_id",
                            "excerpt",
                            "amount",
                            "note",
                            "message",
                        ],
                        "additionalProperties": False,
                    },
                },
                "draft": {"type": "boolean"},
                "ready_to_save": {"type": "boolean"},
                "draft_expires_at": {"type": ["string", "null"]},
            },
            "required": [
                "status",
                "recipe_id",
                "verification",
                "problems",
                "mention_warnings",
                "draft",
                "ready_to_save",
                "draft_expires_at",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "recipe_id": {"type": "string"},
                "resolved_lines": {
                    "description": "Unresolved import lines you have handled, copied exactly from get_recipe.",
                    "maxItems": 200,
                    "type": "array",
                    "items": {"type": "string", "maxLength": 2000},
                },
            },
            "required": ["recipe_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["verified", "unverified", "not_found"],
                },
                "recipe_id": {"type": "string"},
                "verification": {
                    "anyOf": [
                        {"type": "string", "enum": ["verified", "unverified"]},
                        {"type": "null"},
                    ]
                },
                "problems": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "message": {"type": "string"},
                            "ingredient_id": {"type": ["string", "null"]},
                            "line": {"type": ["string", "null"]},
                        },
                        "required": ["code", "message", "ingredient_id", "line"],
                        "additionalProperties": False,
                    },
                },
                "mention_warnings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food": {"type": "string"},
                            "key": {"type": "string"},
                            "food_id": {"type": ["string", "null"]},
                            "excerpt": {"type": "string"},
                            "amount": {"type": ["number", "null"]},
                            "note": {"type": ["string", "null"]},
                            "message": {"type": "string"},
                        },
                        "required": [
                            "food",
                            "key",
                            "food_id",
                            "excerpt",
                            "amount",
                            "note",
                            "message",
                        ],
                        "additionalProperties": False,
                    },
                },
                "draft": {"type": "boolean"},
                "ready_to_save": {"type": "boolean"},
                "draft_expires_at": {"type": ["string", "null"]},
            },
            "required": [
                "status",
                "recipe_id",
                "verification",
                "problems",
                "mention_warnings",
                "draft",
                "ready_to_save",
                "draft_expires_at",
            ],
            "additionalProperties": False,
        },
    },
)


# ---- the REST shapes (``/api/v1/recipes``)


class QuantityOut(BaseModel):
    amount: float
    unit: str


class RecipeOut(BaseModel):
    """A recipe as stored; ``verification`` ``unverified`` is a draft, deleted at
    ``draft_expires_at`` unless saved."""

    id: str
    creator_id: str
    name: str
    yield_portions: float
    instructions: str | None
    source_url: str | None
    tags: list[str]
    notes: str | None
    prep_minutes: float | None
    cook_minutes: float | None
    verification: Verification
    draft_expires_at: str | None


class RecipeList(BaseModel):
    recipes: list[RecipeOut]


class RecipeCreate(BaseModel):
    name: Annotated[str, ZodString(min=1)]
    yield_portions: float = 1
    instructions: str | None = None
    source_url: str | None = None
    tags: list[str] | None = None
    notes: str | None = None
    prep_minutes: float | None = None
    cook_minutes: float | None = None


class RecipeUpdate(BaseModel):
    """Only the fields sent change; ``null`` clears an optional one."""

    name: str | None = None
    yield_portions: float | None = None
    instructions: str | None = None
    source_url: str | None = None
    tags: list[str] | None = None
    notes: str | None = None
    prep_minutes: float | None = None
    cook_minutes: float | None = None


class IngredientOut(BaseModel):
    id: str
    recipe_id: str
    display_name: str
    quantity: QuantityOut | None
    food_id: str | None
    sort_order: int
    note: str | None


class RecipeLineOut(IngredientOut):
    """A line of the viewer's version: ``change`` says how it differs from the base
    recipe, and the amounts are per portion and for the viewer's portions."""

    change: LineChange | None
    per_portion_amount: float | None
    person_amount: float | None


class RecipeDetail(BaseModel):
    recipe: RecipeOut
    portion_count: float
    has_version: bool
    lines: list[RecipeLineOut]


class IngredientCreate(BaseModel):
    """A catalog ``food_id``, or a ``name`` resolved to a catalog food. A name that
    looks like a food already there is a 409 with ``similar`` unless ``new_food``;
    ``remember_alias`` keeps the name typed as an alias of the food picked."""

    food_id: UUID | None = None
    name: str | None = None
    amount: float | None = None
    unit: str | None = None
    note: str | None = None
    new_food: bool = False
    remember_alias: str | None = None


class IngredientUpdate(BaseModel):
    """Only the fields sent change. The food is ``food_id``, or ``food_name`` asked
    about like an add (``new_food``, ``remember_alias``)."""

    amount: float | None = None
    unit: str | None = None
    note: str | None = None
    food_id: UUID | None = None
    food_name: str | None = None
    new_food: bool = False
    remember_alias: str | None = None


class RecipeSaved(BaseModel):
    """``saved`` false: the draft failed its check, with the ``problems``."""

    saved: bool
    already_saved: bool
    problems: list[str]
    recipe: RecipeOut


class PortionSet(BaseModel):
    portion_count: float


class PortionOut(BaseModel):
    recipe_id: str
    user_id: str
    portion_count: float


class VariantChangeSet(BaseModel):
    action: VariantAction
    ingredient_id: UUID | None = None
    amount: float | None = None
    unit: str | None = None
    food_id: UUID | None = None


class VariantChangeOut(BaseModel):
    id: str
    recipe_id: str
    user_id: str
    ingredient_id: str | None
    action: VariantAction
    amount: float | None
    unit: str | None
    food_id: str | None
    display_name: str | None


class VariantCleared(BaseModel):
    cleared: int


class CookPerson(BaseModel):
    """A household member the cook is for, with the portions they ate (or will):
    their own version of the recipe is cooked for those portions, and Ate it logs
    them a meal."""

    member_id: UUID
    portions: float


class CookCreate(BaseModel):
    """The web's cook sheet: ``total_portions`` (up to 999), whose version comes off
    the kitchen (``version``: a member of the household, else the base) and
    ``submit_key``, one submit of the sheet, so a repeat takes nothing. With
    ``log_meals`` (Ate it) each person in ``people`` is logged a meal now, at their
    portions of their own version, under ``meal_type`` (else the slot of the
    viewer's clock), in the same transaction as the cook; without it (Cooked it) the
    stock moves and nothing is logged."""

    total_portions: float
    deduct_stock: bool = True
    version: UUID | None = None
    people: list[CookPerson] = Field(default_factory=lambda: [])
    log_meals: bool = False
    submit_key: str | None = None
    meal_type: str | None = None
    # Legacy, remove after the next release: a cook sheet loaded before the people rows
    # still posts it. Sent with neither ``people`` nor ``log_meals``, it is Ate it
    # for the person cooking at one portion, as it was.
    log_serving: bool | None = None


class CookShortfallOut(BaseModel):
    food_id: str
    display_name: str
    amount: float
    unit: str
    unknown_factor: bool


class CookUnmeasuredOut(BaseModel):
    food_id: str | None
    display_name: str


class CookOut(BaseModel):
    total_portions: float
    shortfalls: list[CookShortfallOut]
    unmeasured: list[CookUnmeasuredOut]
    # The submit key named a cook that already ran: nothing was taken.
    already_cooked: bool
    # The meals Ate it logged (none for Cooked it or a repeat).
    meal_ids: list[UUID] = Field(default_factory=lambda: [])


class RecipeLogCreate(BaseModel):
    """A recipe logged for people: ``date`` (and ``through``, both ``YYYY-MM-DD``)
    in each person's own zone, the ``meal_type`` and who ate it, at what portions.
    ``submit_key`` is one submit of the sheet, so a repeat writes nothing."""

    date: str
    through: str | None = None
    meal_type: str
    people: list[CookPerson]
    submit_key: str | None = None


class RecipeLoggedOut(BaseModel):
    """The meals the log wrote (day by day); ``log_batch_id`` is null for one day."""

    meal_ids: list[UUID]
    log_batch_id: UUID | None


class RecipeEatenRow(BaseModel):
    """One member's meal that holds the recipe."""

    meal_id: str
    user_id: str
    day: str
    meal_type: str | None
    portions: float


class RecipeEatenRows(BaseModel):
    """Who has the recipe in a meal today and on one other day (the cook sheet's
    people). ``today`` is the household's."""

    today: str
    meals: list[RecipeEatenRow]


class MissingNeededByOut(BaseModel):
    """A recipe meal a missing food is needed for."""

    meal_id: str
    recipe_id: str
    recipe_name: str
    date: str
    slot: str


class MissingLineOut(BaseModel):
    food_id: str | None
    display_name: str
    amount: float | None
    unit: str | None
    unknown: bool
    unmeasured: bool
    needed_by: list[MissingNeededByOut]


class MissingOut(BaseModel):
    """What the recipe meals in a range still need beyond the fridge."""

    missing: list[MissingLineOut]


class MissingGroceryCreate(BaseModel):
    """Which missing foods go on the list; left out, every one of the range's."""

    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from")
    to: str
    food_ids: list[UUID] | None = None


class PlanCreate(BaseModel):
    """``slot`` and ``repeat`` are checked by the plan rules, so a bad one reads as
    the web's words ("A repeat must be one of once, weekly, …")."""

    recipe_id: UUID
    date: str
    slot: str
    servings: float | None = None
    repeat: str | None = None
    days: list[float] | None = None
    member_ids: list[UUID] = Field(default_factory=list[UUID])


class PlanOut(BaseModel):
    plan_id: str
    recipe_id: str
    recipe_name: str
    date: str
    slot: Slot
    servings: float
    repeats: bool
    member_ids: list[str]


class PlanCreated(BaseModel):
    """``planned_servings``: the plan's own servings as stored; ``asked_servings``:
    what this request would have planned (its servings, or the named people's
    portions). An ``already_planned`` answer with the two equal is a repeat."""

    plan: PlanOut
    already_planned: bool
    planned_servings: float
    asked_servings: float


class ShareLinkCreate(BaseModel):
    kind: ShareKind
    recipe_id: UUID | None = None
    expires_in_days: int | None = None


class ShareLinkOut(BaseModel):
    id: str
    kind: ShareKind
    target_id: str | None
    created_by: str | None
    created_at: str
    expires_at: str | None
    revoked_at: str | None


class ShareLinkCreated(BaseModel):
    """``url`` carries the token: it is shown once and only its hash is kept."""

    link: ShareLinkOut
    url: str


class ShareLinkList(BaseModel):
    links: list[ShareLinkOut]


class GroceryLineAdded(BaseModel):
    """The line the food landed on; ``already_on_list`` when an unticked line of it
    was there already."""

    line_id: str
    store_id: str
    already_on_list: bool


class PlanUpdate(BaseModel):
    """Only the fields sent change. ``days`` goes with ``repeat`` ``days``."""

    recipe_id: str | None = None
    date: str | None = None
    slot: str | None = None
    servings: float | None = None
    repeat: str | None = None
    days: list[float] | None = None


class PlanUpdated(BaseModel):
    plan: PlanOut
    repeat: Repeat
    changed: bool
    already_planned: bool


class PlanMissingCreate(BaseModel):
    """Which missing foods go on the list; left out, every one of the week's."""

    food_ids: list[UUID] | None = None
    date_from: str | None = None


class PlanMissingAddedLine(BaseModel):
    line_id: str
    food_id: str | None
    display_name: str
    amount: float | None
    unit: str | None
    store_id: str | None
    note: str | None


class PlanMissingListedLine(BaseModel):
    food_id: str | None
    display_name: str
    existing_line_id: str


class PlanMissingUnknownLine(BaseModel):
    food_id: str | None
    display_name: str
    notice: str


class PlanMissingSkippedLine(BaseModel):
    """A missing food that did not go on the list. ``reason`` is a sentence, as in
    TS (``reason: string``): "no food" for a line without one, else what the
    grocery write refused with (any of its input errors' messages)."""

    food_id: str | None
    display_name: str
    reason: str


class PlanMissingAdded(BaseModel):
    """``missing``: how many lines the week was missing before any was added."""

    missing: int
    added: list[PlanMissingAddedLine]
    on_list: list[PlanMissingListedLine]
    unknown: list[PlanMissingUnknownLine]
    skipped: list[PlanMissingSkippedLine]


type TextOrigin = Literal["pasted", "shared"]


class ImportFromUrl(BaseModel):
    """A recipe link, with the post's caption pasted beside it when the site cannot
    be read. ``retry`` reads a link Foodable remembers as refused or gone."""

    url: str
    text: str | None = None
    credit: str | None = None
    text_origin: TextOrigin = "pasted"
    retry: bool = False
    # What the paused reader's check reads when it is not ``text`` (the web's
    # caption beside a website link, which the import itself does not read).
    paused_text: str | None = None


class ImportFromText(BaseModel):
    text: str
    credit: str | None = None
    text_origin: TextOrigin = "pasted"


class ImportShared(BaseModel):
    """Either a share link from another Foodable or that recipe's JSON document."""

    url: str | None = None
    document: str | None = None


class ImportProblemOut(BaseModel):
    code: ProblemCode
    message: str
    ingredient_id: str | None
    line: str | None


class ImportSourceOut(BaseModel):
    kind: SourceKind
    url: str | None
    label: str


class ImportOutcomeOut(BaseModel):
    """What an import did. ``imported`` and ``unverified_needs_review`` made a
    draft (``recipe_id``); ``duplicate`` names the earlier one; every other status
    made nothing and ``message`` says why."""

    status: ImportStatus
    recipe_id: str | None
    recipe_name: str | None
    verification: Verification | None
    problems: list[ImportProblemOut]
    source: ImportSourceOut | None
    unresolved_lines: list[str]
    reader_failure: str | None
    message: str
    from_memory: bool
    remembered_until: str | None


class SharedImportOut(BaseModel):
    recipe: RecipeOut
    matched: int
    created: int
    renamed_from: str | None


class VersionDifferenceOut(BaseModel):
    """How one member's version differs from the base at one place. ``ref`` and
    ``row_key`` are what an align of this change sends back."""

    kind: Literal["removed", "amount", "swapped", "added"]
    ref: str
    row_key: str
    ingredient_id: str | None
    display_name: str
    base: QuantityOut | None
    version: QuantityOut | None
    food_id: str | None
    food_name: str | None


class MemberOut(BaseModel):
    user_id: str
    display_name: str


class MemberVersionOut(MemberOut):
    override_count: int
    differences: list[VersionDifferenceOut]


class VersionsCompareOut(BaseModel):
    recipe_id: str
    base: list[IngredientOut]
    versions: list[MemberVersionOut]
    using_base: list[MemberOut]


class AlignCreate(BaseModel):
    """One member's change pushed into the base: ``ref`` and ``row_key`` as the
    compare read gave them."""

    user_id: UUID
    ref: str
    row_key: str


class AlignKeptOut(BaseModel):
    user_id: str
    action: VariantAction


class AlignOut(BaseModel):
    kind: Literal["amount", "swapped", "added"]
    ingredient_id: str
    removed: int
    converted: int
    kept: list[AlignKeptOut]


class ResetPreviewOut(BaseModel):
    """What a reset would take back; the reset sends ``row_keys`` back."""

    user_id: str
    override_count: int
    row_keys: list[str]
    differences: list[VersionDifferenceOut]


class ResetCreate(BaseModel):
    row_keys: list[str]


class ResetDone(BaseModel):
    reset: int


class RecipeGroceryCreate(BaseModel):
    """What the recipe still needs after the fridge, on the list at ``store_id``:
    for the named members' versions and portions, or ``total_portions``."""

    store_id: UUID
    member_ids: list[UUID] = Field(default_factory=list[UUID])
    total_portions: float | None = None


class GroceryLineOut(BaseModel):
    id: str
    store_id: str
    food_id: str | None
    display_name: str
    amount: float
    unit: str
    note: str | None


class RemainderLineOut(BaseModel):
    display_name: str
    need: QuantityOut | None
    remainder: QuantityOut | None
    skipped: bool
    unmeasured: bool


class RecipeGroceryAdded(BaseModel):
    total_portions: float
    added: list[GroceryLineOut]
    lines: list[RemainderLineOut]


class SharedIngredientOut(BaseModel):
    name: str
    amount: float | None
    unit: str | None
    note: str | None


class SharedRecipeOut(BaseModel):
    name: str
    portions: float
    instructions: str | None
    tags: list[str]
    ingredients: list[SharedIngredientOut]


class SharedGroceryLineOut(BaseModel):
    name: str
    amount: float
    unit: str
    checked: bool


class SharedStoreOut(BaseModel):
    name: str
    lines: list[SharedGroceryLineOut]


class SharedGroceryListOut(BaseModel):
    stores: list[SharedStoreOut]


class ShareDocumentFoodOut(BaseModel):
    """A food's nutrition per 100 g (per 100 ml when ``nutrition_basis`` says
    ``100ml``; the key is left out otherwise) and its unit factors; null is unknown."""

    calories: float | None
    protein_g: float | None
    carbs_g: float | None
    fat_g: float | None
    fiber_g: float | None
    sugar_g: float | None
    saturated_fat_g: float | None
    alcohol_g: float | None
    caffeine_mg: float | None
    grams_per_ml: float | None
    grams_per_each: float | None
    nutrition_basis: Literal["100g", "100ml"] | None = None


class ShareDocumentIngredientOut(BaseModel):
    food_name: str
    amount: float | None
    unit: str | None
    food: ShareDocumentFoodOut


class ShareDocumentOut(BaseModel):
    """The portable recipe document another Foodable deploy imports (version 1):
    the recipe's text, amounts and each food's nutrition, nothing of the
    household."""

    version: Literal[1]
    name: str
    portions: float
    instructions: str | None
    tags: list[str]
    ingredients: list[ShareDocumentIngredientOut]


class ShareViewOut(BaseModel):
    """What a share link shows a visitor: one recipe, or the grocery list by store."""

    kind: Literal["recipe", "grocery_list"]
    recipe: SharedRecipeOut | None = None
    list: SharedGroceryListOut | None = None


# ---- the rows the web's recipe pages lay out (``/api/v1/views/recipe-pages``)


class RecipeRow(BaseModel):
    """A recipe row as stored, every column the pages read."""

    id: str
    household_id: str
    creator_id: str
    name: str
    yield_portions: float
    instructions: str | None
    source_url: str | None
    tags: list[str]
    notes: str | None
    prep_minutes: float | None
    cook_minutes: float | None
    verification: Verification
    draft_expires_at: str | None
    updated_at: str | None


class IngredientRow(BaseModel):
    id: str
    household_id: str
    recipe_id: str
    display_name: str
    quantity: QuantityOut | None
    food_id: str | None
    sort_order: int
    note: str | None


class OverrideRow(BaseModel):
    """One line of a member's version of a recipe."""

    id: str
    household_id: str
    recipe_id: str
    user_id: str
    ingredient_id: str | None
    action: VariantAction
    amount: float | None
    unit: str | None
    food_id: str | None
    display_name: str | None
    created_at: str
    updated_at: str


class PortionRow(BaseModel):
    recipe_id: str
    household_id: str
    user_id: str
    portion_count: float


class ImportProblemRow(BaseModel):
    code: str
    message: str
    ingredient_id: str | None
    line: str | None


class ImportRow(BaseModel):
    """What an import kept: its source, the lines it could not read, the problems
    its check found and the mention warnings dismissed."""

    recipe_id: str
    household_id: str
    source_kind: str
    source_url: str | None
    source_text: str | None
    source_text_origin: str | None
    transcript: str | None
    credit: str | None
    unresolved_lines: list[str]
    problems: list[ImportProblemRow]
    dismissed_mentions: list[str]
    imported_at: str


class RecipeRows(BaseModel):
    """The household's recipes (saved and drafts) and their ingredients, or one
    recipe's rows (``recipe_id``) with its versions, portions and import too. The
    viewer's favourites either way."""

    recipes: list[RecipeRow]
    ingredients: list[IngredientRow]
    overrides: list[OverrideRow]
    portions: list[PortionRow]
    imports: list[ImportRow]
    favourite_ids: list[str]


class PlanRow(BaseModel):
    """A plan entry: a stored one-off, or one day of a repeat (``rule_id``, its id
    ``rule:<rule>:<day>``)."""

    id: str
    household_id: str
    recipe_id: str
    date: str
    slot: Slot
    servings: float
    member_ids: list[str]
    created_by: str | None
    created_at: str
    rule_id: str | None


class PlanRuleRow(BaseModel):
    id: str
    household_id: str
    recipe_id: str
    slot: Slot
    servings: float
    starts_on: str
    repeat: Repeat
    days: list[int]
    ends_on: str | None
    skipped_on: list[str]
    member_ids: list[str]
    created_by: str | None
    created_at: str


class PlanRows(BaseModel):
    """The plan entries from ``date_from`` to ``date_to``, the repeats they are days
    of, and what a plan naming people is totalled from (those recipes' versions and
    the named people's portions). ``today`` and ``timezone`` are the household's."""

    today: str
    timezone: str
    plans: list[PlanRow]
    rules: list[PlanRuleRow]
    overrides: list[OverrideRow]
    portions: list[PortionRow]


class FavouriteSet(BaseModel):
    on: bool


class MentionKey(BaseModel):
    """A mention warning, by the key its card posted."""

    key: str


class UnresolvedLineResolve(BaseModel):
    """An unreadable import line made an ingredient: a catalog ``food_id``, or a
    ``name`` asked about like an add."""

    line: str
    food_id: UUID | None = None
    name: str | None = None
    amount: float | None = None
    unit: str | None = None
    new_food: bool = False
    remember_alias: str | None = None


class UnresolvedLineDrop(BaseModel):
    line: str


class FetchRefusalList(BaseModel):
    """The hosts still refusing recipe links, newest first."""

    hosts: list[str]


class FetchRefusalsCleared(BaseModel):
    cleared: int
