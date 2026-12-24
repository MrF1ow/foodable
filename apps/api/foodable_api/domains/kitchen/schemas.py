"""The ``kitchen`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens), kept verbatim; the parity list check holds them to the recording.
"""

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import ToolArgs
from foodable_api.core.zod import Boolean, CoerceNumber, ZodString, ZodUuid
from foodable_api.domains.foods.schemas import MacrosIn

type Str = Annotated[str, ZodString()]
type OnSimilar = Literal["ask", "create"]
type ItemKind = Literal["food", "supply"]
BULK_MAX_IDS = 200


def widget_meta(key: str) -> dict[str, Any]:
    """``uiMetaForKey``: the ``_meta`` a person with widgets on is sent."""
    uri = f"ui://widget/v2/{key}.html"
    return {"ui": {"resourceUri": uri}, "openai/outputTemplate": uri}


# ---- tool arguments: the fridge


class GetFridgeArgs(ToolArgs):
    pass


class AddFridgeLocationArgs(ToolArgs):
    name: Annotated[str, ZodString(min=1)]


class DeleteFridgeLocationArgs(ToolArgs):
    id: Str


class AddFridgeItemArgs(ToolArgs):
    location_id: Str
    kind: ItemKind
    amount: Annotated[float, CoerceNumber()]
    name: Str | None = None
    barcode: Str | None = None
    food_id: Str | None = None
    unit: Str | None = None
    on_similar: OnSimilar | None = None
    new_food: Boolean | None = None


class UpdateFridgeItemArgs(ToolArgs):
    id: Str
    amount: Annotated[float, CoerceNumber()] | None = None
    unit: Str | None = None
    location_id: Str | None = None


class DeleteFridgeItemArgs(ToolArgs):
    id: Str


class ListExpiringArgs(ToolArgs):
    days: Annotated[int, CoerceNumber(int=True, ge=0, le=365)] | None = None


class EatFridgeItemArgs(ToolArgs):
    id: Str
    amount: Annotated[float, CoerceNumber()] | None = None
    meal_type: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    member_id: Str | None = None


class DiscardFridgeItemArgs(ToolArgs):
    id: Str
    amount: Annotated[float, CoerceNumber()] | None = None


class MoveFridgeItemsArgs(ToolArgs):
    ids: list[ZodUuid] = Field(min_length=1, max_length=BULK_MAX_IDS)
    location_id: ZodUuid


class DeleteFridgeItemsArgs(ToolArgs):
    ids: list[ZodUuid] = Field(min_length=1, max_length=BULK_MAX_IDS)


# ---- tool arguments: the grocery list


class ListGroceryLinesArgs(ToolArgs):
    pass


class AddGroceryLineArgs(ToolArgs):
    store_id: Str | None = None
    kind: ItemKind
    amount: Annotated[float, CoerceNumber()] | None = None
    name: Str | None = None
    barcode: Str | None = None
    food_id: Str | None = None
    unit: Str | None = None
    section_id: Str | None = None
    on_similar: OnSimilar | None = None
    new_food: Boolean | None = None


class CheckGroceryLineArgs(ToolArgs):
    id: Str
    checked: Boolean | None = None


class DeleteGroceryLineArgs(ToolArgs):
    id: Str


class ClearCheckedGroceryLinesArgs(ToolArgs):
    pass


class PutAwayAmount(ToolArgs):
    line_id: Str
    amount: Annotated[float, CoerceNumber()]
    unit: Str | None = None


class PutAwayGroceryLinesArgs(ToolArgs):
    line_ids: list[Str] = Field(min_length=1)
    location_id: Str | None = None
    product_food_ids: dict[str, Str | None] | None = None
    amounts: list[PutAwayAmount] | None = None


class ClearGroceryListArgs(ToolArgs):
    store_id: ZodUuid | None = None


class MoveGroceryLinesArgs(ToolArgs):
    line_ids: list[ZodUuid] = Field(min_length=1, max_length=BULK_MAX_IDS)
    store_id: ZodUuid | None = None
    section: Annotated[str, ZodString(min=1, trim=True)] | None = None


class UpdateGroceryLineArgs(ToolArgs):
    NULLABLE = frozenset({"note"})

    id: ZodUuid
    amount: Annotated[float, CoerceNumber()] | None = None
    unit: Annotated[str, ZodString(min=1, max=40, trim=True)] | None = None
    note: Annotated[str, ZodString(max=500)] | None = None
    store_id: ZodUuid | None = None
    section: Annotated[str, ZodString(min=1, trim=True)] | None = None


class DeleteGroceryLinesArgs(ToolArgs):
    ids: list[ZodUuid] = Field(min_length=1, max_length=BULK_MAX_IDS)


# ---- tool arguments: stores

type SectionName = Annotated[str, ZodString(min=1, max=100, trim=True)]
type SectionRef = Annotated[str, ZodString(min=1, trim=True)]


class ListStoresArgs(ToolArgs):
    pass


class CreateStoreArgs(ToolArgs):
    name: SectionName
    sections: list[SectionName] | None = Field(
        default=None, min_length=1, max_length=50
    )


class UpdateStoreArgs(ToolArgs):
    id: ZodUuid
    name: SectionName | None = None
    is_default: Boolean | None = None
    use_usual_store: Boolean | None = None


class DeleteStoreArgs(ToolArgs):
    id: ZodUuid
    lines: Literal["move", "delete"] | None = None
    move_to: ZodUuid | None = None


class ReorderStoresArgs(ToolArgs):
    ordered_ids: list[ZodUuid] = Field(min_length=1, max_length=200)


class SectionRename(BaseModel):
    section: SectionRef
    name: SectionName


class SetStoreSectionsArgs(ToolArgs):
    store_id: ZodUuid
    remove: list[SectionRef] | None = Field(default=None, max_length=50)
    add: list[SectionName] | None = Field(default=None, max_length=50)
    rename: list[SectionRename] | None = Field(default=None, max_length=50)
    hide: list[SectionRef] | None = Field(default=None, max_length=50)
    show: list[SectionRef] | None = Field(default=None, max_length=50)
    order: list[SectionRef] | None = Field(default=None, max_length=100)


# ---- the recorded tool specs

ADD_FRIDGE_ITEM_SPEC = tool_spec(
    "add_fridge_item",
    title="Add Fridge Item",
    description="Add a food or supply to a fridge location. Food defaults to the catalog food's default_unit when unit is omitted. Pass a barcode for packaged food, a name for a manual food, and name plus unit for a supply.",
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
                "location_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "amount": {"type": "number"},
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
            "required": ["location_id", "kind", "amount"],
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
                "id": {"type": ["string", "null"]},
                "display_name": {"type": ["string", "null"]},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": ["string", "null"]},
            },
            "required": [
                "status",
                "similar_foods",
                "id",
                "display_name",
                "amount",
                "unit",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "location_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "amount": {"type": "number"},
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
            "required": ["location_id", "kind", "amount"],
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
                "id": {"type": ["string", "null"]},
                "display_name": {"type": ["string", "null"]},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": ["string", "null"]},
            },
            "required": [
                "status",
                "similar_foods",
                "id",
                "display_name",
                "amount",
                "unit",
            ],
            "additionalProperties": False,
        },
    },
)


ADD_FRIDGE_LOCATION_SPEC = tool_spec(
    "add_fridge_location",
    title="Add Fridge Location",
    description="Add a named fridge or pantry location.",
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
                "name": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Location name",
                }
            },
            "required": ["name"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
            "required": ["id", "name"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "name": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Location name",
                }
            },
            "required": ["name"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
            "required": ["id", "name"],
            "additionalProperties": False,
        },
    },
)


ADD_GROCERY_LINE_SPEC = tool_spec(
    "add_grocery_line",
    title="Add Grocery Line",
    description="Add a food or supply line to the grocery list. Pass store_id only when you want to choose the store; when store_id is omitted the server picks in order: that food's usual store, else a store where the food's family already has a line, else the first household store. Pass amount only when you want to choose the quantity; when amount is omitted the server uses the food's usual amount, else 1 of the unit you pass, else 1 of its default unit, except that a default of g or ml (or none) reads as 1 each, never 1 g. Omit section_id to let the server pick the section within the chosen store: where that food already sits, else the aisle its name suggests, else Other. If the food is already on the list at that store (unticked), no second line is added: the existing line is returned and already_on_list is true. Reports already-have when fridge stock matches. Allergen matches for household members are in this result's `notices`.",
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
                "store_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "amount": {"type": "number"},
                "name": {"type": "string"},
                "barcode": {"type": "string"},
                "food_id": {"type": "string"},
                "unit": {"type": "string"},
                "section_id": {"type": "string"},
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
            "required": ["kind"],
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
                "already_on_list": {"type": "boolean"},
                "id": {"type": ["string", "null"]},
                "display_name": {"type": ["string", "null"]},
                "already_have": {"type": ["string", "null"]},
                "store_id": {"type": ["string", "null"]},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": ["string", "null"]},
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
            },
            "required": [
                "status",
                "similar_foods",
                "already_on_list",
                "id",
                "display_name",
                "already_have",
                "store_id",
                "amount",
                "unit",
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
                "store_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "amount": {"type": "number"},
                "name": {"type": "string"},
                "barcode": {"type": "string"},
                "food_id": {"type": "string"},
                "unit": {"type": "string"},
                "section_id": {"type": "string"},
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
            "required": ["kind"],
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
                "already_on_list": {"type": "boolean"},
                "id": {"type": ["string", "null"]},
                "display_name": {"type": ["string", "null"]},
                "already_have": {"type": ["string", "null"]},
                "store_id": {"type": ["string", "null"]},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": ["string", "null"]},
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
            },
            "required": [
                "status",
                "similar_foods",
                "already_on_list",
                "id",
                "display_name",
                "already_have",
                "store_id",
                "amount",
                "unit",
                "notices",
            ],
            "additionalProperties": False,
        },
    },
)


CHECK_GROCERY_LINE_SPEC = tool_spec(
    "check_grocery_line",
    title="Check Grocery Line",
    description="Mark a grocery line checked or unchecked. Checking does not add the item to the fridge.",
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
            "properties": {"id": {"type": "string"}, "checked": {"type": "boolean"}},
            "required": ["id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"id": {"type": "string"}, "checked": {"type": "boolean"}},
            "required": ["id"],
        },
        "outputSchema": None,
    },
)


CLEAR_CHECKED_GROCERY_LINES_SPEC = tool_spec(
    "clear_checked_grocery_lines",
    title="Clear Checked Grocery Lines",
    description="Remove every checked grocery line.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household={
        "inputSchema": {"type": "object", "properties": {}},
        "outputSchema": None,
    },
    user={"inputSchema": {"type": "object", "properties": {}}, "outputSchema": None},
)


CLEAR_GROCERY_LIST_SPEC = tool_spec(
    "clear_grocery_list",
    title="Clear Grocery List",
    description="Remove every grocery line, ticked or not, or only one store's lines (store_id from list_stores). clear_checked_grocery_lines removes just the ticked ones. Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes.",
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
                "store_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                }
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "removed": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "checked": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "unchecked": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "store_id": {"type": ["string", "null"]},
                "store": {"type": ["string", "null"]},
            },
            "required": ["removed", "checked", "unchecked", "store_id", "store"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "store_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                }
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "removed": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "checked": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "unchecked": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "store_id": {"type": ["string", "null"]},
                "store": {"type": ["string", "null"]},
            },
            "required": ["removed", "checked", "unchecked", "store_id", "store"],
            "additionalProperties": False,
        },
    },
)


CREATE_STORE_SPEC = tool_spec(
    "create_store",
    title="Create Store",
    description="Add a grocery store. Without `sections` it gets the app's default sections (Produce, Dairy, Meat & seafood, Bakery, Frozen, Pantry, Beverages, Household, Other). With `sections` it gets exactly those, in that order, and an Other section last. Owner or admin only, like the app.",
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
                "name": {"type": "string", "minLength": 1, "maxLength": 100},
                "sections": {
                    "description": "Section names in walk order. Leave out for the app's default sections.",
                    "minItems": 1,
                    "maxItems": 50,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 100},
                },
            },
            "required": ["name"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "sections": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "position": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                            "hidden": {"type": "boolean"},
                            "is_other": {"type": "boolean"},
                            "line_count": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                        },
                        "required": [
                            "id",
                            "name",
                            "position",
                            "hidden",
                            "is_other",
                            "line_count",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["id", "name", "sections"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 100},
                "sections": {
                    "description": "Section names in walk order. Leave out for the app's default sections.",
                    "minItems": 1,
                    "maxItems": 50,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 100},
                },
            },
            "required": ["name"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "sections": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "position": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                            "hidden": {"type": "boolean"},
                            "is_other": {"type": "boolean"},
                            "line_count": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                        },
                        "required": [
                            "id",
                            "name",
                            "position",
                            "hidden",
                            "is_other",
                            "line_count",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["id", "name", "sections"],
            "additionalProperties": False,
        },
    },
)


DELETE_FRIDGE_ITEM_SPEC = tool_spec(
    "delete_fridge_item",
    title="Delete Fridge Item",
    description="Remove one fridge item.",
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


DELETE_FRIDGE_ITEMS_SPEC = tool_spec(
    "delete_fridge_items",
    title="Delete Fridge Items",
    description="Remove several fridge items (ids from get_fridge), each exactly as delete_fridge_item does: the stock ledger records the removal. An id that is no fridge item refuses the whole call and removes nothing. Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes.",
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
                "ids": {
                    "minItems": 1,
                    "maxItems": 200,
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                        "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                    },
                }
            },
            "required": ["ids"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "deleted": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                        },
                        "required": ["id", "display_name", "amount", "unit"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["deleted"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "ids": {
                    "minItems": 1,
                    "maxItems": 200,
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                        "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                    },
                }
            },
            "required": ["ids"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "deleted": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                        },
                        "required": ["id", "display_name", "amount", "unit"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["deleted"],
            "additionalProperties": False,
        },
    },
)


DELETE_FRIDGE_LOCATION_SPEC = tool_spec(
    "delete_fridge_location",
    title="Delete Fridge Location",
    description="Delete a fridge location and the items filed under it.",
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
            "properties": {"id": {"type": "string", "description": "Location id"}},
            "required": ["id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"id": {"type": "string", "description": "Location id"}},
            "required": ["id"],
        },
        "outputSchema": None,
    },
)


DELETE_GROCERY_LINE_SPEC = tool_spec(
    "delete_grocery_line",
    title="Delete Grocery Line",
    description="Remove one grocery line.",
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


DELETE_GROCERY_LINES_SPEC = tool_spec(
    "delete_grocery_lines",
    title="Delete Grocery Lines",
    description="Remove several grocery lines (ids from list_grocery_lines), each exactly as delete_grocery_line does. An id that is no grocery line refuses the whole call and removes nothing. Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes.",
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
                "ids": {
                    "minItems": 1,
                    "maxItems": 200,
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                        "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                    },
                }
            },
            "required": ["ids"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "deleted": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                        },
                        "required": ["id", "display_name", "amount", "unit"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["deleted"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "ids": {
                    "minItems": 1,
                    "maxItems": 200,
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                        "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                    },
                }
            },
            "required": ["ids"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "deleted": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                        },
                        "required": ["id", "display_name", "amount", "unit"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["deleted"],
            "additionalProperties": False,
        },
    },
)


DELETE_STORE_SPEC = tool_spec(
    "delete_store",
    title="Delete Store",
    description='Delete a store and its sections and store rules. A store with grocery lines needs a choice: lines "move" sends them to another store (move_to, else the default store when it is another store, else the first other one; each keeps its aisle by name, else lands in Other) or "delete" removes them. Deleting the default store clears that preference; foods whose usual store it was lose it. Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes. Owner or admin only.',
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
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "lines": {
                    "description": "What to do with the store's grocery lines. Required when it has any.",
                    "type": "string",
                    "enum": ["move", "delete"],
                },
                "move_to": {
                    "description": 'The store to move the lines to, with lines "move".',
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
            },
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "deleted": {"type": "boolean"},
                "id": {"type": "string"},
                "name": {"type": ["string", "null"]},
                "moved_lines": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "deleted_lines": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "moved_to": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "name": {"type": "string"},
                            },
                            "required": ["id", "name"],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "cleared_default": {"type": "boolean"},
            },
            "required": [
                "deleted",
                "id",
                "name",
                "moved_lines",
                "deleted_lines",
                "moved_to",
                "cleared_default",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "lines": {
                    "description": "What to do with the store's grocery lines. Required when it has any.",
                    "type": "string",
                    "enum": ["move", "delete"],
                },
                "move_to": {
                    "description": 'The store to move the lines to, with lines "move".',
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
            },
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "deleted": {"type": "boolean"},
                "id": {"type": "string"},
                "name": {"type": ["string", "null"]},
                "moved_lines": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "deleted_lines": {
                    "type": "integer",
                    "minimum": -9007199254740991,
                    "maximum": 9007199254740991,
                },
                "moved_to": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "name": {"type": "string"},
                            },
                            "required": ["id", "name"],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
                "cleared_default": {"type": "boolean"},
            },
            "required": [
                "deleted",
                "id",
                "name",
                "moved_lines",
                "deleted_lines",
                "moved_to",
                "cleared_default",
            ],
            "additionalProperties": False,
        },
    },
)


DISCARD_FRIDGE_ITEM_SPEC = tool_spec(
    "discard_fridge_item",
    title="Discard Fridge Item",
    description="Toss a fridge item. Records a discard movement and never goes negative.",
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
            "properties": {"id": {"type": "string"}, "amount": {"type": "number"}},
            "required": ["id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"id": {"type": "string"}, "amount": {"type": "number"}},
            "required": ["id"],
        },
        "outputSchema": None,
    },
)


EAT_FRIDGE_ITEM_SPEC = tool_spec(
    "eat_fridge_item",
    title="Eat Fridge Item",
    description="Deduct a fridge item as eaten (oldest-lot item, never negative) and log a food-backed meal through the same meal-items path as log_meal. Household supplies (kind 'supply') are deducted as used and log no meal (meal_id null). The meal is the caller's: member_id may only name the person you act for (on a household token, the owner); another member is refused.",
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
                "id": {"type": "string"},
                "amount": {"type": "number"},
                "meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
                "member_id": {"type": "string"},
            },
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "shortfall": {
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
                "meal_id": {"type": ["string", "null"]},
            },
            "required": ["shortfall", "meal_id"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "id": {"type": "string"},
                "amount": {"type": "number"},
                "meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
                "member_id": {"type": "string"},
            },
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "shortfall": {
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
                "meal_id": {"type": ["string", "null"]},
            },
            "required": ["shortfall", "meal_id"],
            "additionalProperties": False,
        },
    },
)


GET_FRIDGE_SPEC = tool_spec(
    "get_fridge",
    title="Get Fridge",
    description="List household fridge and pantry locations with the items filed in each. Use the location ids for add_fridge_item. Each item includes `notices` for expiry when dated.",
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
                "locations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "sort_order": {"type": "number"},
                            "items": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string"},
                                        "location_id": {"type": "string"},
                                        "location": {"type": "string"},
                                        "kind": {
                                            "type": "string",
                                            "enum": ["food", "supply"],
                                        },
                                        "display_name": {"type": "string"},
                                        "amount": {"type": "number"},
                                        "unit": {"type": "string"},
                                        "expires_on": {"type": ["string", "null"]},
                                        "days_left": {"type": ["number", "null"]},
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
                                                        "enum": [
                                                            "block",
                                                            "warn",
                                                            "info",
                                                        ],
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
                                                            "recipe_id": {
                                                                "type": [
                                                                    "string",
                                                                    "null",
                                                                ]
                                                            },
                                                        },
                                                        "required": [
                                                            "kind",
                                                            "id",
                                                            "recipe_id",
                                                        ],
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
                                                                "id": {
                                                                    "type": "string"
                                                                },
                                                                "name": {
                                                                    "type": "string"
                                                                },
                                                            },
                                                            "required": [
                                                                "kind",
                                                                "id",
                                                                "name",
                                                            ],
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
                                                                "properties": {
                                                                    "label": {
                                                                        "type": "string"
                                                                    }
                                                                },
                                                                "required": ["label"],
                                                                "additionalProperties": False,
                                                            },
                                                            {"type": "null"},
                                                        ]
                                                    },
                                                    "title": {"type": "string"},
                                                    "detail": {
                                                        "type": ["string", "null"]
                                                    },
                                                    "group_key": {"type": "string"},
                                                    "group_label": {"type": "string"},
                                                    "dot_tone": {
                                                        "anyOf": [
                                                            {
                                                                "type": "string",
                                                                "enum": [
                                                                    "over",
                                                                    "warn",
                                                                    "dim",
                                                                ],
                                                            },
                                                            {"type": "null"},
                                                        ]
                                                    },
                                                    "detail_tone": {
                                                        "anyOf": [
                                                            {
                                                                "type": "string",
                                                                "enum": [
                                                                    "over",
                                                                    "warn",
                                                                    "dim",
                                                                ],
                                                            },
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
                                                                    "code": {
                                                                        "type": "string"
                                                                    },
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
                                                                    "subject_id": {
                                                                        "type": "string"
                                                                    },
                                                                    "related_id": {
                                                                        "type": [
                                                                            "string",
                                                                            "null",
                                                                        ]
                                                                    },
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
                                    },
                                    "required": [
                                        "id",
                                        "location_id",
                                        "location",
                                        "kind",
                                        "display_name",
                                        "amount",
                                        "unit",
                                        "expires_on",
                                        "days_left",
                                        "notices",
                                    ],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["id", "name", "sort_order", "items"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["locations"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {"type": "object", "properties": {}},
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "locations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "sort_order": {"type": "number"},
                            "items": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string"},
                                        "location_id": {"type": "string"},
                                        "location": {"type": "string"},
                                        "kind": {
                                            "type": "string",
                                            "enum": ["food", "supply"],
                                        },
                                        "display_name": {"type": "string"},
                                        "amount": {"type": "number"},
                                        "unit": {"type": "string"},
                                        "expires_on": {"type": ["string", "null"]},
                                        "days_left": {"type": ["number", "null"]},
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
                                                        "enum": [
                                                            "block",
                                                            "warn",
                                                            "info",
                                                        ],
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
                                                            "recipe_id": {
                                                                "type": [
                                                                    "string",
                                                                    "null",
                                                                ]
                                                            },
                                                        },
                                                        "required": [
                                                            "kind",
                                                            "id",
                                                            "recipe_id",
                                                        ],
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
                                                                "id": {
                                                                    "type": "string"
                                                                },
                                                                "name": {
                                                                    "type": "string"
                                                                },
                                                            },
                                                            "required": [
                                                                "kind",
                                                                "id",
                                                                "name",
                                                            ],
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
                                                                "properties": {
                                                                    "label": {
                                                                        "type": "string"
                                                                    }
                                                                },
                                                                "required": ["label"],
                                                                "additionalProperties": False,
                                                            },
                                                            {"type": "null"},
                                                        ]
                                                    },
                                                    "title": {"type": "string"},
                                                    "detail": {
                                                        "type": ["string", "null"]
                                                    },
                                                    "group_key": {"type": "string"},
                                                    "group_label": {"type": "string"},
                                                    "dot_tone": {
                                                        "anyOf": [
                                                            {
                                                                "type": "string",
                                                                "enum": [
                                                                    "over",
                                                                    "warn",
                                                                    "dim",
                                                                ],
                                                            },
                                                            {"type": "null"},
                                                        ]
                                                    },
                                                    "detail_tone": {
                                                        "anyOf": [
                                                            {
                                                                "type": "string",
                                                                "enum": [
                                                                    "over",
                                                                    "warn",
                                                                    "dim",
                                                                ],
                                                            },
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
                                                                    "code": {
                                                                        "type": "string"
                                                                    },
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
                                                                    "subject_id": {
                                                                        "type": "string"
                                                                    },
                                                                    "related_id": {
                                                                        "type": [
                                                                            "string",
                                                                            "null",
                                                                        ]
                                                                    },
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
                                    },
                                    "required": [
                                        "id",
                                        "location_id",
                                        "location",
                                        "kind",
                                        "display_name",
                                        "amount",
                                        "unit",
                                        "expires_on",
                                        "days_left",
                                        "notices",
                                    ],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["id", "name", "sort_order", "items"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["locations"],
            "additionalProperties": False,
        },
    },
)


LIST_EXPIRING_SPEC = tool_spec(
    "list_expiring",
    title="List Expiring",
    description="List fridge items that expire within the given number of days (default 3), including already expired items. Oldest first.",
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
            "properties": {"days": {"type": "integer", "minimum": 0, "maximum": 365}},
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                            "expires_on": {"type": "string"},
                            "location": {"type": "string"},
                            "days_left": {"type": "number"},
                            "recipe": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string"},
                                            "name": {"type": "string"},
                                        },
                                        "required": ["id", "name"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": [
                            "id",
                            "display_name",
                            "amount",
                            "unit",
                            "expires_on",
                            "location",
                            "days_left",
                            "recipe",
                        ],
                        "additionalProperties": False,
                    },
                },
                "featured": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "name": {"type": "string"},
                                "uses": {"type": "number"},
                                "minutes": {"type": ["number", "null"]},
                                "calories": {"type": ["number", "null"]},
                                "protein_g": {"type": ["number", "null"]},
                                "carbs_g": {"type": ["number", "null"]},
                                "fat_g": {"type": ["number", "null"]},
                            },
                            "required": [
                                "id",
                                "name",
                                "uses",
                                "minutes",
                                "calories",
                                "protein_g",
                                "carbs_g",
                                "fat_g",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
            },
            "required": ["items", "featured"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"days": {"type": "integer", "minimum": 0, "maximum": 365}},
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                            "expires_on": {"type": "string"},
                            "location": {"type": "string"},
                            "days_left": {"type": "number"},
                            "recipe": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string"},
                                            "name": {"type": "string"},
                                        },
                                        "required": ["id", "name"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": [
                            "id",
                            "display_name",
                            "amount",
                            "unit",
                            "expires_on",
                            "location",
                            "days_left",
                            "recipe",
                        ],
                        "additionalProperties": False,
                    },
                },
                "featured": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "name": {"type": "string"},
                                "uses": {"type": "number"},
                                "minutes": {"type": ["number", "null"]},
                                "calories": {"type": ["number", "null"]},
                                "protein_g": {"type": ["number", "null"]},
                                "carbs_g": {"type": ["number", "null"]},
                                "fat_g": {"type": ["number", "null"]},
                            },
                            "required": [
                                "id",
                                "name",
                                "uses",
                                "minutes",
                                "calories",
                                "protein_g",
                                "carbs_g",
                                "fat_g",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
            },
            "required": ["items", "featured"],
            "additionalProperties": False,
        },
    },
)


LIST_GROCERY_LINES_SPEC = tool_spec(
    "list_grocery_lines",
    title="List Grocery Lines",
    description="List grocery lines grouped by store and section, with already-have against the fridge. Each line has its id (the `[id: …]` in the text), checked state and `notices` (e.g. allergens); pass ids to check_grocery_line, delete_grocery_line or put_away_grocery_lines.",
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
                "stores": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "sections": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "lines": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "id": {"type": "string"},
                                                    "store_id": {"type": "string"},
                                                    "section_id": {"type": "string"},
                                                    "display_name": {"type": "string"},
                                                    "amount": {"type": "number"},
                                                    "unit": {"type": "string"},
                                                    "checked": {"type": "boolean"},
                                                    "source": {
                                                        "type": "string",
                                                        "enum": [
                                                            "manual",
                                                            "recipe",
                                                            "restock",
                                                            "notice",
                                                            "plan",
                                                        ],
                                                    },
                                                    "source_fridge_item_id": {
                                                        "type": ["string", "null"]
                                                    },
                                                    "note": {
                                                        "type": ["string", "null"]
                                                    },
                                                    "already_have": {
                                                        "type": ["string", "null"]
                                                    },
                                                    "store": {"type": "string"},
                                                    "product_name": {
                                                        "type": ["string", "null"]
                                                    },
                                                    "usual": {"type": "boolean"},
                                                    "product": {
                                                        "anyOf": [
                                                            {
                                                                "type": "object",
                                                                "properties": {
                                                                    "food_id": {
                                                                        "type": "string"
                                                                    },
                                                                    "name": {
                                                                        "type": "string"
                                                                    },
                                                                },
                                                                "required": [
                                                                    "food_id",
                                                                    "name",
                                                                ],
                                                                "additionalProperties": False,
                                                            },
                                                            {"type": "null"},
                                                        ]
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
                                                                    "enum": [
                                                                        "block",
                                                                        "warn",
                                                                        "info",
                                                                    ],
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
                                                                        "id": {
                                                                            "type": "string"
                                                                        },
                                                                        "recipe_id": {
                                                                            "type": [
                                                                                "string",
                                                                                "null",
                                                                            ]
                                                                        },
                                                                    },
                                                                    "required": [
                                                                        "kind",
                                                                        "id",
                                                                        "recipe_id",
                                                                    ],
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
                                                                            "id": {
                                                                                "type": "string"
                                                                            },
                                                                            "name": {
                                                                                "type": "string"
                                                                            },
                                                                        },
                                                                        "required": [
                                                                            "kind",
                                                                            "id",
                                                                            "name",
                                                                        ],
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
                                                                            "properties": {
                                                                                "label": {
                                                                                    "type": "string"
                                                                                }
                                                                            },
                                                                            "required": [
                                                                                "label"
                                                                            ],
                                                                            "additionalProperties": False,
                                                                        },
                                                                        {
                                                                            "type": "null"
                                                                        },
                                                                    ]
                                                                },
                                                                "title": {
                                                                    "type": "string"
                                                                },
                                                                "detail": {
                                                                    "type": [
                                                                        "string",
                                                                        "null",
                                                                    ]
                                                                },
                                                                "group_key": {
                                                                    "type": "string"
                                                                },
                                                                "group_label": {
                                                                    "type": "string"
                                                                },
                                                                "dot_tone": {
                                                                    "anyOf": [
                                                                        {
                                                                            "type": "string",
                                                                            "enum": [
                                                                                "over",
                                                                                "warn",
                                                                                "dim",
                                                                            ],
                                                                        },
                                                                        {
                                                                            "type": "null"
                                                                        },
                                                                    ]
                                                                },
                                                                "detail_tone": {
                                                                    "anyOf": [
                                                                        {
                                                                            "type": "string",
                                                                            "enum": [
                                                                                "over",
                                                                                "warn",
                                                                                "dim",
                                                                            ],
                                                                        },
                                                                        {
                                                                            "type": "null"
                                                                        },
                                                                    ]
                                                                },
                                                                "can_dismiss": {
                                                                    "type": "boolean"
                                                                },
                                                                "dismiss_label": {
                                                                    "type": "string"
                                                                },
                                                                "dismiss": {
                                                                    "anyOf": [
                                                                        {
                                                                            "type": "object",
                                                                            "properties": {
                                                                                "code": {
                                                                                    "type": "string"
                                                                                },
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
                                                                                "subject_id": {
                                                                                    "type": "string"
                                                                                },
                                                                                "related_id": {
                                                                                    "type": [
                                                                                        "string",
                                                                                        "null",
                                                                                    ]
                                                                                },
                                                                            },
                                                                            "required": [
                                                                                "code",
                                                                                "subject_kind",
                                                                                "subject_id",
                                                                                "related_id",
                                                                            ],
                                                                            "additionalProperties": False,
                                                                        },
                                                                        {
                                                                            "type": "null"
                                                                        },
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
                                                },
                                                "required": [
                                                    "id",
                                                    "store_id",
                                                    "section_id",
                                                    "display_name",
                                                    "amount",
                                                    "unit",
                                                    "checked",
                                                    "source",
                                                    "source_fridge_item_id",
                                                    "note",
                                                    "already_have",
                                                    "store",
                                                    "product_name",
                                                    "usual",
                                                    "product",
                                                    "notices",
                                                ],
                                                "additionalProperties": False,
                                            },
                                        },
                                    },
                                    "required": ["id", "name", "lines"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["id", "name", "sections"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["stores"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {"type": "object", "properties": {}},
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "stores": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "sections": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "lines": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "id": {"type": "string"},
                                                    "store_id": {"type": "string"},
                                                    "section_id": {"type": "string"},
                                                    "display_name": {"type": "string"},
                                                    "amount": {"type": "number"},
                                                    "unit": {"type": "string"},
                                                    "checked": {"type": "boolean"},
                                                    "source": {
                                                        "type": "string",
                                                        "enum": [
                                                            "manual",
                                                            "recipe",
                                                            "restock",
                                                            "notice",
                                                            "plan",
                                                        ],
                                                    },
                                                    "source_fridge_item_id": {
                                                        "type": ["string", "null"]
                                                    },
                                                    "note": {
                                                        "type": ["string", "null"]
                                                    },
                                                    "already_have": {
                                                        "type": ["string", "null"]
                                                    },
                                                    "store": {"type": "string"},
                                                    "product_name": {
                                                        "type": ["string", "null"]
                                                    },
                                                    "usual": {"type": "boolean"},
                                                    "product": {
                                                        "anyOf": [
                                                            {
                                                                "type": "object",
                                                                "properties": {
                                                                    "food_id": {
                                                                        "type": "string"
                                                                    },
                                                                    "name": {
                                                                        "type": "string"
                                                                    },
                                                                },
                                                                "required": [
                                                                    "food_id",
                                                                    "name",
                                                                ],
                                                                "additionalProperties": False,
                                                            },
                                                            {"type": "null"},
                                                        ]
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
                                                                    "enum": [
                                                                        "block",
                                                                        "warn",
                                                                        "info",
                                                                    ],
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
                                                                        "id": {
                                                                            "type": "string"
                                                                        },
                                                                        "recipe_id": {
                                                                            "type": [
                                                                                "string",
                                                                                "null",
                                                                            ]
                                                                        },
                                                                    },
                                                                    "required": [
                                                                        "kind",
                                                                        "id",
                                                                        "recipe_id",
                                                                    ],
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
                                                                            "id": {
                                                                                "type": "string"
                                                                            },
                                                                            "name": {
                                                                                "type": "string"
                                                                            },
                                                                        },
                                                                        "required": [
                                                                            "kind",
                                                                            "id",
                                                                            "name",
                                                                        ],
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
                                                                            "properties": {
                                                                                "label": {
                                                                                    "type": "string"
                                                                                }
                                                                            },
                                                                            "required": [
                                                                                "label"
                                                                            ],
                                                                            "additionalProperties": False,
                                                                        },
                                                                        {
                                                                            "type": "null"
                                                                        },
                                                                    ]
                                                                },
                                                                "title": {
                                                                    "type": "string"
                                                                },
                                                                "detail": {
                                                                    "type": [
                                                                        "string",
                                                                        "null",
                                                                    ]
                                                                },
                                                                "group_key": {
                                                                    "type": "string"
                                                                },
                                                                "group_label": {
                                                                    "type": "string"
                                                                },
                                                                "dot_tone": {
                                                                    "anyOf": [
                                                                        {
                                                                            "type": "string",
                                                                            "enum": [
                                                                                "over",
                                                                                "warn",
                                                                                "dim",
                                                                            ],
                                                                        },
                                                                        {
                                                                            "type": "null"
                                                                        },
                                                                    ]
                                                                },
                                                                "detail_tone": {
                                                                    "anyOf": [
                                                                        {
                                                                            "type": "string",
                                                                            "enum": [
                                                                                "over",
                                                                                "warn",
                                                                                "dim",
                                                                            ],
                                                                        },
                                                                        {
                                                                            "type": "null"
                                                                        },
                                                                    ]
                                                                },
                                                                "can_dismiss": {
                                                                    "type": "boolean"
                                                                },
                                                                "dismiss_label": {
                                                                    "type": "string"
                                                                },
                                                                "dismiss": {
                                                                    "anyOf": [
                                                                        {
                                                                            "type": "object",
                                                                            "properties": {
                                                                                "code": {
                                                                                    "type": "string"
                                                                                },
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
                                                                                "subject_id": {
                                                                                    "type": "string"
                                                                                },
                                                                                "related_id": {
                                                                                    "type": [
                                                                                        "string",
                                                                                        "null",
                                                                                    ]
                                                                                },
                                                                            },
                                                                            "required": [
                                                                                "code",
                                                                                "subject_kind",
                                                                                "subject_id",
                                                                                "related_id",
                                                                            ],
                                                                            "additionalProperties": False,
                                                                        },
                                                                        {
                                                                            "type": "null"
                                                                        },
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
                                                },
                                                "required": [
                                                    "id",
                                                    "store_id",
                                                    "section_id",
                                                    "display_name",
                                                    "amount",
                                                    "unit",
                                                    "checked",
                                                    "source",
                                                    "source_fridge_item_id",
                                                    "note",
                                                    "already_have",
                                                    "store",
                                                    "product_name",
                                                    "usual",
                                                    "product",
                                                    "notices",
                                                ],
                                                "additionalProperties": False,
                                            },
                                        },
                                    },
                                    "required": ["id", "name", "lines"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["id", "name", "sections"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["stores"],
            "additionalProperties": False,
        },
    },
)


LIST_STORES_SPEC = tool_spec(
    "list_stores",
    title="List Stores",
    description="List the household's grocery stores in order, each with its sections (order, hidden, line counts) and how many grocery lines it holds, plus the grocery preferences (default store, use a food's usual store first). Call it before changing stores or sections: the ids come from here.",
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
                "default_store_id": {"type": ["string", "null"]},
                "use_usual_store": {"type": "boolean"},
                "stores": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "position": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                            "is_default": {"type": "boolean"},
                            "line_count": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                            "sections": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "position": {
                                            "type": "integer",
                                            "minimum": -9007199254740991,
                                            "maximum": 9007199254740991,
                                        },
                                        "hidden": {"type": "boolean"},
                                        "is_other": {"type": "boolean"},
                                        "line_count": {
                                            "type": "integer",
                                            "minimum": -9007199254740991,
                                            "maximum": 9007199254740991,
                                        },
                                    },
                                    "required": [
                                        "id",
                                        "name",
                                        "position",
                                        "hidden",
                                        "is_other",
                                        "line_count",
                                    ],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": [
                            "id",
                            "name",
                            "position",
                            "is_default",
                            "line_count",
                            "sections",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["default_store_id", "use_usual_store", "stores"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {"type": "object", "properties": {}},
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "default_store_id": {"type": ["string", "null"]},
                "use_usual_store": {"type": "boolean"},
                "stores": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "position": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                            "is_default": {"type": "boolean"},
                            "line_count": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                            "sections": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "position": {
                                            "type": "integer",
                                            "minimum": -9007199254740991,
                                            "maximum": 9007199254740991,
                                        },
                                        "hidden": {"type": "boolean"},
                                        "is_other": {"type": "boolean"},
                                        "line_count": {
                                            "type": "integer",
                                            "minimum": -9007199254740991,
                                            "maximum": 9007199254740991,
                                        },
                                    },
                                    "required": [
                                        "id",
                                        "name",
                                        "position",
                                        "hidden",
                                        "is_other",
                                        "line_count",
                                    ],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": [
                            "id",
                            "name",
                            "position",
                            "is_default",
                            "line_count",
                            "sections",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["default_store_id", "use_usual_store", "stores"],
            "additionalProperties": False,
        },
    },
)


MOVE_FRIDGE_ITEMS_SPEC = tool_spec(
    "move_fridge_items",
    title="Move Fridge Items",
    description="Move several fridge items to one location (ids from get_fridge, location_id from get_fridge locations). Quantities and dates stay as they are. An id that is no fridge item refuses the whole call and moves nothing. Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes.",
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
                "ids": {
                    "minItems": 1,
                    "maxItems": 200,
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                        "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                    },
                },
                "location_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
            },
            "required": ["ids", "location_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "location_id": {"type": "string"},
                "location": {"type": "string"},
                "moved": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "from_location_id": {"type": "string"},
                            "from_location": {"type": "string"},
                        },
                        "required": [
                            "id",
                            "display_name",
                            "from_location_id",
                            "from_location",
                        ],
                        "additionalProperties": False,
                    },
                },
                "unchanged": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["location_id", "location", "moved", "unchanged"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "ids": {
                    "minItems": 1,
                    "maxItems": 200,
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                        "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                    },
                },
                "location_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
            },
            "required": ["ids", "location_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "location_id": {"type": "string"},
                "location": {"type": "string"},
                "moved": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "from_location_id": {"type": "string"},
                            "from_location": {"type": "string"},
                        },
                        "required": [
                            "id",
                            "display_name",
                            "from_location_id",
                            "from_location",
                        ],
                        "additionalProperties": False,
                    },
                },
                "unchanged": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["location_id", "location", "moved", "unchanged"],
            "additionalProperties": False,
        },
    },
)


MOVE_GROCERY_LINES_SPEC = tool_spec(
    "move_grocery_lines",
    title="Move Grocery Lines",
    description="Move grocery lines to another store and/or section. Pass store_id, section (a section of the destination store, by name or id) or both. Moving to another store without a section keeps each line's aisle by name, else puts it in that store's Other section. Ids that are not lines are reported, not an error. Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes.",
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
                "line_ids": {
                    "minItems": 1,
                    "maxItems": 200,
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                        "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                    },
                },
                "store_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "section": {
                    "description": "A section of the destination store (the line's own store when store_id is left out), by name or id.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["line_ids"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "moved": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "store_id": {"type": "string"},
                            "store": {"type": "string"},
                            "section_id": {"type": "string"},
                            "section": {"type": "string"},
                        },
                        "required": [
                            "id",
                            "display_name",
                            "store_id",
                            "store",
                            "section_id",
                            "section",
                        ],
                        "additionalProperties": False,
                    },
                },
                "unchanged": {"type": "array", "items": {"type": "string"}},
                "not_found": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["moved", "unchanged", "not_found"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "line_ids": {
                    "minItems": 1,
                    "maxItems": 200,
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                        "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                    },
                },
                "store_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "section": {
                    "description": "A section of the destination store (the line's own store when store_id is left out), by name or id.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["line_ids"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "moved": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "store_id": {"type": "string"},
                            "store": {"type": "string"},
                            "section_id": {"type": "string"},
                            "section": {"type": "string"},
                        },
                        "required": [
                            "id",
                            "display_name",
                            "store_id",
                            "store",
                            "section_id",
                            "section",
                        ],
                        "additionalProperties": False,
                    },
                },
                "unchanged": {"type": "array", "items": {"type": "string"}},
                "not_found": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["moved", "unchanged", "not_found"],
            "additionalProperties": False,
        },
    },
)


PUT_AWAY_GROCERY_LINES_SPEC = tool_spec(
    "put_away_grocery_lines",
    title="Put Away Grocery Lines",
    description="Move grocery lines into the fridge as a purchase. Defaults to each food's last-used location. Optional product_food_ids maps each grocery line id to the product actually bought (defaults to the food's usual product). Optional amounts gives the real quantity for each line (required for to-taste lines that only carry a placeholder on the list). line_ids stays a plain list for backward compatibility. Deletes the lines. Clear checked stays for lines you do not want stocked.",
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
                "line_ids": {
                    "minItems": 1,
                    "type": "array",
                    "items": {"type": "string"},
                },
                "location_id": {"type": "string"},
                "product_food_ids": {
                    "description": "Grocery line id → the product actually bought; defaults to the food's usual product.",
                    "type": "object",
                    "propertyNames": {"type": "string"},
                    "additionalProperties": {"type": ["string", "null"]},
                },
                "amounts": {
                    "description": "Real purchased amount per line; required for to-taste grocery lines.",
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "line_id": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                        },
                        "required": ["line_id", "amount"],
                    },
                },
            },
            "required": ["line_ids"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "put_away": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "line_id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "fridge_item_id": {"type": ["string", "null"]},
                            "product_food_id": {"type": "string"},
                        },
                        "required": [
                            "line_id",
                            "display_name",
                            "fridge_item_id",
                            "product_food_id",
                        ],
                        "additionalProperties": False,
                    },
                },
                "failed": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "line_id": {"type": "string"},
                            "message": {"type": "string"},
                        },
                        "required": ["line_id", "message"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["put_away", "failed"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "line_ids": {
                    "minItems": 1,
                    "type": "array",
                    "items": {"type": "string"},
                },
                "location_id": {"type": "string"},
                "product_food_ids": {
                    "description": "Grocery line id → the product actually bought; defaults to the food's usual product.",
                    "type": "object",
                    "propertyNames": {"type": "string"},
                    "additionalProperties": {"type": ["string", "null"]},
                },
                "amounts": {
                    "description": "Real purchased amount per line; required for to-taste grocery lines.",
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "line_id": {"type": "string"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                        },
                        "required": ["line_id", "amount"],
                    },
                },
            },
            "required": ["line_ids"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "put_away": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "line_id": {"type": "string"},
                            "display_name": {"type": "string"},
                            "fridge_item_id": {"type": ["string", "null"]},
                            "product_food_id": {"type": "string"},
                        },
                        "required": [
                            "line_id",
                            "display_name",
                            "fridge_item_id",
                            "product_food_id",
                        ],
                        "additionalProperties": False,
                    },
                },
                "failed": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "line_id": {"type": "string"},
                            "message": {"type": "string"},
                        },
                        "required": ["line_id", "message"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["put_away", "failed"],
            "additionalProperties": False,
        },
    },
)


REORDER_STORES_SPEC = tool_spec(
    "reorder_stores",
    title="Reorder Stores",
    description="Put the household's stores in a new order. Pass every store id once, in the order they should appear. Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes. Owner or admin only.",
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
                "ordered_ids": {
                    "minItems": 1,
                    "maxItems": 200,
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                        "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                    },
                }
            },
            "required": ["ordered_ids"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "changed": {"type": "boolean"},
                "stores": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "position": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                        },
                        "required": ["id", "name", "position"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["changed", "stores"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "ordered_ids": {
                    "minItems": 1,
                    "maxItems": 200,
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                        "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                    },
                }
            },
            "required": ["ordered_ids"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "changed": {"type": "boolean"},
                "stores": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "position": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                        },
                        "required": ["id", "name", "position"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["changed", "stores"],
            "additionalProperties": False,
        },
    },
)


SET_STORE_SECTIONS_SPEC = tool_spec(
    "set_store_sections",
    title="Set Store Sections",
    description="Change one store's sections in a single call: remove some (their grocery lines move to the store's Other section, which cannot be removed), add new ones (placed before Other), rename, hide or show, and put them in order. Sections are named by their name (any case) or id. Applied in that order, so `order` sees the sections after the other changes; it lists the sections that should come first, in order, and the rest keep their order (Other stays last, hidden sections keep their place). Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes. Owner or admin only.",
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
                "store_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "remove": {
                    "maxItems": 50,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "add": {
                    "maxItems": 50,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 100},
                },
                "rename": {
                    "maxItems": 50,
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "section": {"type": "string", "minLength": 1},
                            "name": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 100,
                            },
                        },
                        "required": ["section", "name"],
                    },
                },
                "hide": {
                    "maxItems": 50,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "show": {
                    "maxItems": 50,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "order": {
                    "maxItems": 100,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
            },
            "required": ["store_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "store_id": {"type": "string"},
                "store": {"type": "string"},
                "changed": {"type": "boolean"},
                "added": {"type": "array", "items": {"type": "string"}},
                "renamed": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "from": {"type": "string"},
                            "to": {"type": "string"},
                        },
                        "required": ["from", "to"],
                        "additionalProperties": False,
                    },
                },
                "hidden": {"type": "array", "items": {"type": "string"}},
                "shown": {"type": "array", "items": {"type": "string"}},
                "removed": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "moved_lines": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                        },
                        "required": ["name", "moved_lines"],
                        "additionalProperties": False,
                    },
                },
                "reordered": {"type": "boolean"},
                "sections": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "position": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                            "hidden": {"type": "boolean"},
                            "is_other": {"type": "boolean"},
                            "line_count": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                        },
                        "required": [
                            "id",
                            "name",
                            "position",
                            "hidden",
                            "is_other",
                            "line_count",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": [
                "store_id",
                "store",
                "changed",
                "added",
                "renamed",
                "hidden",
                "shown",
                "removed",
                "reordered",
                "sections",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "store_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "remove": {
                    "maxItems": 50,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "add": {
                    "maxItems": 50,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 100},
                },
                "rename": {
                    "maxItems": 50,
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "section": {"type": "string", "minLength": 1},
                            "name": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 100,
                            },
                        },
                        "required": ["section", "name"],
                    },
                },
                "hide": {
                    "maxItems": 50,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "show": {
                    "maxItems": 50,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "order": {
                    "maxItems": 100,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
            },
            "required": ["store_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "store_id": {"type": "string"},
                "store": {"type": "string"},
                "changed": {"type": "boolean"},
                "added": {"type": "array", "items": {"type": "string"}},
                "renamed": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "from": {"type": "string"},
                            "to": {"type": "string"},
                        },
                        "required": ["from", "to"],
                        "additionalProperties": False,
                    },
                },
                "hidden": {"type": "array", "items": {"type": "string"}},
                "shown": {"type": "array", "items": {"type": "string"}},
                "removed": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "moved_lines": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                        },
                        "required": ["name", "moved_lines"],
                        "additionalProperties": False,
                    },
                },
                "reordered": {"type": "boolean"},
                "sections": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "position": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                            "hidden": {"type": "boolean"},
                            "is_other": {"type": "boolean"},
                            "line_count": {
                                "type": "integer",
                                "minimum": -9007199254740991,
                                "maximum": 9007199254740991,
                            },
                        },
                        "required": [
                            "id",
                            "name",
                            "position",
                            "hidden",
                            "is_other",
                            "line_count",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": [
                "store_id",
                "store",
                "changed",
                "added",
                "renamed",
                "hidden",
                "shown",
                "removed",
                "reordered",
                "sections",
            ],
            "additionalProperties": False,
        },
    },
)


UPDATE_FRIDGE_ITEM_SPEC = tool_spec(
    "update_fridge_item",
    title="Update Fridge Item",
    description="Change a fridge item's quantity and/or move it to another location.",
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
                "amount": {"type": "number"},
                "unit": {"type": "string"},
                "location_id": {"type": "string"},
            },
            "required": ["id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "id": {"type": "string"},
                "amount": {"type": "number"},
                "unit": {"type": "string"},
                "location_id": {"type": "string"},
            },
            "required": ["id"],
        },
        "outputSchema": None,
    },
)


UPDATE_GROCERY_LINE_SPEC = tool_spec(
    "update_grocery_line",
    title="Update Grocery Line",
    description="Change one grocery line: its amount, unit or note (note null removes it), or the store and/or section it sits in (a section of the destination store, by name or id; moving store without a section keeps the aisle by name, else Other). Overwrites what is there. Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes.",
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
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "amount": {"type": "number"},
                "unit": {"type": "string", "minLength": 1, "maxLength": 40},
                "note": {
                    "anyOf": [{"type": "string", "maxLength": 500}, {"type": "null"}]
                },
                "store_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "section": {"type": "string", "minLength": 1},
            },
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "found": {"type": "boolean"},
                "changed": {"type": "boolean"},
                "line": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "display_name": {"type": "string"},
                                "store_id": {"type": "string"},
                                "store": {"type": "string"},
                                "section_id": {"type": "string"},
                                "section": {"type": "string"},
                                "amount": {"type": "number"},
                                "unit": {"type": "string"},
                                "note": {"type": ["string", "null"]},
                                "checked": {"type": "boolean"},
                            },
                            "required": [
                                "id",
                                "display_name",
                                "store_id",
                                "store",
                                "section_id",
                                "section",
                                "amount",
                                "unit",
                                "note",
                                "checked",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
            },
            "required": ["found", "changed", "line"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "amount": {"type": "number"},
                "unit": {"type": "string", "minLength": 1, "maxLength": 40},
                "note": {
                    "anyOf": [{"type": "string", "maxLength": 500}, {"type": "null"}]
                },
                "store_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "section": {"type": "string", "minLength": 1},
            },
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "found": {"type": "boolean"},
                "changed": {"type": "boolean"},
                "line": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "display_name": {"type": "string"},
                                "store_id": {"type": "string"},
                                "store": {"type": "string"},
                                "section_id": {"type": "string"},
                                "section": {"type": "string"},
                                "amount": {"type": "number"},
                                "unit": {"type": "string"},
                                "note": {"type": ["string", "null"]},
                                "checked": {"type": "boolean"},
                            },
                            "required": [
                                "id",
                                "display_name",
                                "store_id",
                                "store",
                                "section_id",
                                "section",
                                "amount",
                                "unit",
                                "note",
                                "checked",
                            ],
                            "additionalProperties": False,
                        },
                        {"type": "null"},
                    ]
                },
            },
            "required": ["found", "changed", "line"],
            "additionalProperties": False,
        },
    },
)


UPDATE_STORE_SPEC = tool_spec(
    "update_store",
    title="Update Store",
    description="Rename a store and/or change the household's store preferences: make it the default store (is_default true; false only clears it when it is the default now) and whether a food's usual store comes before the list history (use_usual_store, a household-wide setting). Overwrites what the household set. Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes. Owner or admin only.",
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
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "name": {"type": "string", "minLength": 1, "maxLength": 100},
                "is_default": {"type": "boolean"},
                "use_usual_store": {"type": "boolean"},
            },
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "changed": {"type": "boolean"},
                "is_default": {"type": "boolean"},
                "use_usual_store": {"type": "boolean"},
            },
            "required": ["id", "name", "changed", "is_default", "use_usual_store"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "name": {"type": "string", "minLength": 1, "maxLength": 100},
                "is_default": {"type": "boolean"},
                "use_usual_store": {"type": "boolean"},
            },
            "required": ["id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "changed": {"type": "boolean"},
                "is_default": {"type": "boolean"},
                "use_usual_store": {"type": "boolean"},
            },
            "required": ["id", "name", "changed", "is_default", "use_usual_store"],
            "additionalProperties": False,
        },
    },
)


# ---- the REST shapes (``/api/v1/kitchen``)


class FridgeLocationOut(BaseModel):
    """A place things are kept (the fridge, the pantry)."""

    id: str
    name: str
    sort_order: int


class FridgeLocationList(BaseModel):
    locations: list[FridgeLocationOut]
    next_cursor: str | None


class FridgeLocationCreate(BaseModel):
    name: Annotated[str, ZodString(min=1)]


class FridgeItemOut(BaseModel):
    """One fridge item as the ledger left it."""

    id: str
    location_id: str
    kind: ItemKind
    display_name: str
    amount: float
    unit: str
    food_id: str | None
    expires_on: str | None


class NoticeSubjectOut(BaseModel):
    kind: str
    id: str
    recipe_id: str | None


class NoticeRelatedOut(BaseModel):
    kind: str
    id: str
    name: str


class NoticeActionOut(BaseModel):
    label: str


class NoticeDismissOut(BaseModel):
    code: str
    subject_kind: str
    subject_id: str
    related_id: str | None


class NoticeOut(BaseModel):
    """A kitchen notice as the pages show it (``noticeToWire``)."""

    code: str
    severity: str
    subject: NoticeSubjectOut
    related: list[NoticeRelatedOut]
    message: str
    action: NoticeActionOut | None
    title: str
    detail: str | None
    group_key: str
    group_label: str
    dot_tone: str
    detail_tone: str | None
    can_dismiss: bool
    dismiss_label: str
    dismiss: NoticeDismissOut | None


class FridgeItemView(FridgeItemOut):
    """An item as the fridge page lists it: its place's name, the days left before
    it expires and its notices."""

    location: str
    days_left: float | None
    notices: list[NoticeOut]


class FridgeItemList(BaseModel):
    """A page of the fridge, place by place, then oldest expiry first."""

    items: list[FridgeItemView]
    next_cursor: str | None


class FridgeItemCreate(BaseModel):
    """What to put in a place: a catalog ``food_id``, a ``barcode`` or a ``name``
    (``new_food`` makes a new catalog food even when the name is like one)."""

    location_id: UUID
    kind: ItemKind = "food"
    amount: float
    unit: Str | None = None
    name: Str | None = None
    food_id: UUID | None = None
    barcode: Str | None = None
    new_food: bool = False
    # The name the person typed before picking ``food_id`` from "did you mean",
    # kept as another name for that food (the web's "Remember … as" box).
    remember_alias: Str | None = None
    # The four macros for a food that has none; needs ``food.edit`` too.
    macros: MacrosIn | None = None


class FridgeItemUpdate(BaseModel):
    """A new amount (in ``unit``, else the item's own), a new place and/or a new
    expiry (``null`` or blank clears it; left out, it stays)."""

    amount: float | None = None
    unit: Str | None = None
    location_id: UUID | None = None
    expires_on: Str | None = None


class ShortfallOut(BaseModel):
    """How much was asked for beyond what the item held."""

    amount: float
    unit: str


class FridgeItemEat(BaseModel):
    amount: float | None = None
    meal_type: Literal["breakfast", "lunch", "dinner", "snack"] | None = None


class FridgeItemEaten(BaseModel):
    """What is left of the item (``null`` once it is gone) and the meal logged."""

    item: FridgeItemOut | None
    meal_id: str | None
    shortfall: ShortfallOut | None
    # The meal has an item whose nutrition is unknown.
    unknown: bool = False


class FridgeItemFreeze(BaseModel):
    """Move the item to the freezer (a place named Freezer) with this expiry."""

    expires_on: Str


class FridgeItemDiscard(BaseModel):
    amount: float | None = None


class FridgeItemDiscarded(BaseModel):
    item: FridgeItemOut | None
    shortfall: ShortfallOut | None


class GroceryLineOut(BaseModel):
    """One line of the grocery list."""

    id: str
    store_id: str
    section_id: str
    kind: ItemKind
    display_name: str
    amount: float
    unit: str
    food_id: str | None
    checked: bool
    source: str
    source_fridge_item_id: str | None
    note: str | None


class GroceryLineView(BaseModel):
    """A line as the grocery page lists it, with what the fridge already has, the
    usual product and the line's notices."""

    id: str
    store_id: str
    store: str
    section_id: str
    display_name: str
    amount: float
    unit: str
    checked: bool
    source: str
    source_fridge_item_id: str | None
    note: str | None
    already_have: str | None
    product_name: str | None
    usual: bool
    notices: list[NoticeOut]


class GroceryLineList(BaseModel):
    """A page of the list, store by store and section by section."""

    lines: list[GroceryLineView]
    next_cursor: str | None


class GroceryLineCreate(BaseModel):
    """A food (``food_id``, ``barcode`` or ``name``) or a supply; the store,
    section and amount are picked as the tool picks them when left out."""

    kind: ItemKind = "food"
    food_id: UUID | None = None
    barcode: Str | None = None
    name: Str | None = None
    amount: float | None = None
    unit: Str | None = None
    store_id: UUID | None = None
    section_id: UUID | None = None
    new_food: bool = False
    # Ask first when the food may hold a member's allergen: 409 ``conflict`` with
    # ``allergen_notices`` and ``food_name``, nothing written (the web's add sheet;
    # it sends false once the person chose "Add anyway").
    check_allergens: bool = False
    # The name typed before picking ``food_id`` from "did you mean", kept as an alias.
    remember_alias: Str | None = None
    # The four macros for a food that has none; needs ``food.edit`` too.
    macros: MacrosIn | None = None


class GroceryLineUpdate(BaseModel):
    """Tick a line (``checked``), or change what the line sheet shows: its amount,
    unit, note (blank removes it; left out, it stays), store and section (an id or
    a name). A field left out is left as it is."""

    checked: bool | None = None
    amount: float | None = None
    unit: Str | None = None
    note: Str | None = None
    store_id: UUID | None = None
    section: Str | None = None


class GroceryLinesCleared(BaseModel):
    deleted: int


class PutAwayOne(BaseModel):
    """Where to put one line, and the amount bought when it differs."""

    location_id: UUID | None = None
    product_food_id: UUID | None = None
    amount: float | None = None
    unit: Str | None = None


class PutAwayLineChoice(BaseModel):
    """One line's own choices on the put-away sheet: its place, expiry (``null`` or
    blank for none), the product bought and the amount bought (needed for a "to
    taste" line). A field left out falls back to the shared one or the line's own."""

    line_id: UUID
    location_id: UUID | None = None
    expires_on: Str | None = None
    product_food_id: UUID | None = None
    amount: float | None = None
    unit: Str | None = None


class PutAwayMany(BaseModel):
    """Lines to put away together, all or nothing: every line is checked first,
    and one that cannot be put away refuses the batch (422) with nothing written.
    ``lines`` carries a line's own choices; ``location_id`` is the shared place."""

    line_ids: Annotated[list[UUID], Field(min_length=1, max_length=BULK_MAX_IDS)]
    location_id: UUID | None = None
    lines: Annotated[list[PutAwayLineChoice], Field(max_length=BULK_MAX_IDS)] = Field(
        default_factory=list[PutAwayLineChoice]
    )


class PutAwayDone(BaseModel):
    line_id: str
    display_name: str
    fridge_item_id: str | None
    product_food_id: str | None


class PutAwayFailed(BaseModel):
    line_id: str
    message: str


class PutAwayOut(BaseModel):
    put_away: list[PutAwayDone]
    failed: list[PutAwayFailed]


class StoreSectionOut(BaseModel):
    id: str
    name: str
    position: int
    hidden: bool
    is_other: bool
    line_count: int


class StoreOut(BaseModel):
    """A store in the household's order, with its sections and line counts."""

    id: str
    name: str
    position: int
    is_default: bool
    line_count: int
    sections: list[StoreSectionOut]


class StoreList(BaseModel):
    default_store_id: str | None
    use_usual_store: bool
    stores: list[StoreOut]
    next_cursor: str | None


class StoreCreate(BaseModel):
    """A store name; ``sections`` in aisle order (Other is always last), or the
    default aisles when left out."""

    name: Str
    sections: list[Str] | None = None


# ---- the rows the web's Kitchen pages read whole (the views domain composes them)


class FridgeLocationRow(BaseModel):
    id: str
    household_id: str
    name: str
    sort_order: int


class FridgeItemRow(BaseModel):
    """A fridge item as stored: every column the Kitchen pages read."""

    id: str
    household_id: str
    location_id: str
    kind: ItemKind
    display_name: str
    amount: float
    unit: str
    food_id: str | None
    purchased_on: str | None
    opened_on: str | None
    expires_on: str | None


class FridgeRows(BaseModel):
    """The household's day, its places in order and every item, in the fridge's
    stored order (place, then oldest expiry first)."""

    today: str
    locations: list[FridgeLocationRow]
    items: list[FridgeItemRow]


class GroceryLineRow(BaseModel):
    id: str
    household_id: str
    store_id: str
    section_id: str
    kind: ItemKind
    display_name: str
    amount: float
    unit: str
    food_id: str | None
    checked: bool
    source: str
    source_fridge_item_id: str | None
    note: str | None


class GroceryStoreRow(BaseModel):
    id: str
    household_id: str
    name: str
    sort_order: int


class GrocerySectionRow(BaseModel):
    id: str
    household_id: str
    store_id: str
    name: str
    sort_order: int
    hidden: bool
    is_other: bool


class GroceryPreferencesRow(BaseModel):
    default_store_id: str | None
    use_usual_store: bool


class GroceryRows(BaseModel):
    """The stores in order, every store's sections in order, every line and the
    household's grocery preferences: the list as stored."""

    stores: list[GroceryStoreRow]
    sections: list[GrocerySectionRow]
    lines: list[GroceryLineRow]
    preferences: GroceryPreferencesRow


class FridgeItemToGrocery(BaseModel):
    """``added`` is false when an unticked line of the food's family was there."""

    added: bool
    line: GroceryLineOut


class StoreRename(BaseModel):
    name: str


class StorePreferencesUpdate(BaseModel):
    """Only the fields sent change; ``default_store_id: null`` clears the default."""

    default_store_id: str | None = None
    use_usual_store: bool | None = None


class OrderChange(BaseModel):
    """The whole order, or one step (``<id>:up`` / ``<id>:down``) applied to it, or
    to the stored order when ``order`` is left out."""

    order: list[str] | None = Field(default=None, max_length=200)
    move: str | None = None


class StoreSectionCreate(BaseModel):
    name: str


class StoreSectionUpdate(BaseModel):
    """Only the fields sent change."""

    name: str | None = None
    hidden: bool | None = None
