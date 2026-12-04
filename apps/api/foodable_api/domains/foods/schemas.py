"""The ``foods`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(P2's goldens), kept verbatim; the parity list check holds them to the recording.
"""

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel

from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import PersonArgs, ToolArgs
from foodable_api.core.zod import Boolean, CoerceNumber, ZodString, ZodUuid

# ---- tool arguments


class SearchFoodArgs(ToolArgs):
    query: Annotated[str, ZodString(min=1)]


class GetFoodArgs(ToolArgs):
    food_id: Annotated[str, ZodString()]


# ``z.coerce.number()``: ``"3"``, ``""`` (0) and ``true`` (1) are numbers, as TS reads
# them. With ``| None`` outside it, a nullable field keeps ``null`` as null, as
# ``.nullable()`` does before the coercion.
Coerced = Annotated[float, CoerceNumber()]


class ConvertQuantityArgs(ToolArgs):
    amount: Coerced
    unit: Annotated[str, ZodString()]
    to_unit: Annotated[str, ZodString()]
    food_id: Annotated[str, ZodString()] | None = None


NutritionSource = Literal["openfoodfacts", "manual", "estimate", "recipe"]


class UpsertFoodArgs(ToolArgs):
    """Every field optional; a field left out keeps its value (``model_fields_set``
    tells left out from ``null``)."""

    NULLABLE = frozenset(
        {
            "brand",
            "grams_per_each",
            "grams_per_ml",
            "calories",
            "protein_g",
            "carbs_g",
            "fat_g",
            "fiber_g",
            "sugar_g",
            "alcohol_g",
            "caffeine_mg",
            "nutrition_source",
            "usual_store_id",
            "usual_amount",
            "usual_unit",
        }
    )

    food_id: Annotated[str, ZodString()] | None = None
    generic_food_id: Annotated[str, ZodString()] | None = None
    kind: Literal["food", "supply"] | None = None
    name: Annotated[str, ZodString()] | None = None
    brand: Annotated[str, ZodString()] | None = None
    default_unit: Annotated[str, ZodString()] | None = None
    grams_per_each: Coerced | None = None
    grams_per_ml: Coerced | None = None
    calories: Coerced | None = None
    protein_g: Coerced | None = None
    carbs_g: Coerced | None = None
    fat_g: Coerced | None = None
    fiber_g: Coerced | None = None
    sugar_g: Coerced | None = None
    alcohol_g: Coerced | None = None
    caffeine_mg: Coerced | None = None
    nutrition_source: NutritionSource | None = None
    allergens: list[Annotated[str, ZodString()]] | None = None
    aliases: list[Annotated[str, ZodString()]] | None = None
    archived: Boolean | None = None
    barcode: Annotated[str, ZodString()] | None = None
    usual_store_id: Annotated[str, ZodString()] | None = None
    usual_amount: Coerced | None = None
    usual_unit: Annotated[str, ZodString()] | None = None
    on_similar: Literal["ask", "create"] | None = None
    new_food: Boolean | None = None

    def given(self, key: str) -> bool:
        return key in self.model_fields_set


class MergeFoodsArgs(ToolArgs):
    keep_id: Annotated[str, ZodString()]
    drop_id: Annotated[str, ZodString()]


class LinkProductArgs(ToolArgs):
    NULLABLE = frozenset({"food_id"})

    product_food_id: Annotated[str, ZodString()]
    food_id: Annotated[str, ZodString()] | None


class SetUsualProductArgs(ToolArgs):
    NULLABLE = frozenset({"product_food_id", "store_id", "amount", "unit"})

    food_id: Annotated[str, ZodString()]
    product_food_id: Annotated[str, ZodString()] | None
    store_id: Annotated[str, ZodString()] | None = None
    amount: Coerced | None = None
    unit: Annotated[str, ZodString()] | None = None

    def given(self, key: str) -> bool:
        return key in self.model_fields_set


class LookupBarcodeArgs(PersonArgs):
    barcode: Annotated[str, ZodString()]


class RateProductArgs(PersonArgs):
    food_id: ZodUuid | None = None
    barcode: Annotated[str, ZodString()] | None = None


class ListUsualsArgs(ToolArgs):
    pass


class RemoveUsualArgs(ToolArgs):
    food_id: ZodUuid


def widget_meta(key: str) -> dict[str, Any]:
    """``uiMetaForKey``: the ``_meta`` a person with widgets on is sent."""
    uri = f"ui://widget/v2/{key}.html"
    return {"ui": {"resourceUri": uri}, "openai/outputTemplate": uri}


RESTOCK_NUDGE_META = widget_meta("restock-nudge")
PRODUCT_SCORE_META = widget_meta("product-score")


# ---- REST


class FoodOut(BaseModel):
    """A catalog row as ``/api/v1/foods`` reads it (``get_food``'s ``food``)."""

    id: str
    kind: Literal["food", "supply"]
    name: str
    brand: str | None
    default_unit: str
    grams_per_each: float | None
    grams_per_ml: float | None
    calories: float | None
    protein_g: float | None
    carbs_g: float | None
    fat_g: float | None
    fiber_g: float | None
    sugar_g: float | None
    alcohol_g: float | None
    caffeine_mg: float | None
    nutrition_source: str | None
    allergens: list[str]
    aliases: list[str]
    barcodes: list[str]
    archived: bool
    generic_food_id: str | None
    usual_product_id: str | None
    usual_store_id: str | None
    usual_amount: float | None
    usual_unit: str | None


class FoodProductOut(BaseModel):
    """A live product of the food's family, and whether it is the usual one."""

    id: str
    name: str
    brand: str | None
    usual: bool


class ProductRef(BaseModel):
    id: str
    name: str
    brand: str | None


class EffectiveNutritionOut(BaseModel):
    """What recipes, grocery lines and new meal logs read: the usual product's
    nutrition through the plain food (``product`` names it, else ``null``)."""

    calories: float | None
    protein_g: float | None
    carbs_g: float | None
    fat_g: float | None
    fiber_g: float | None
    sugar_g: float | None
    alcohol_g: float | None
    caffeine_mg: float | None
    nutrition_source: str | None
    grams_per_ml: float | None
    grams_per_each: float | None
    allergens: list[str]
    product: ProductRef | None
    usual_store_id: str | None
    usual_amount: float | None
    usual_unit: str | None


class AdditiveOut(BaseModel):
    tag: str
    risk: str | None


class FoodQualityOut(BaseModel):
    """The Open Food Facts quality columns; a ``null`` list is unknown, ``[]`` none."""

    nutriscore_grade: str | None
    nova_group: int | None
    ecoscore_grade: str | None
    additives: list[AdditiveOut] | None
    allergens_tags: list[str] | None
    traces_tags: list[str] | None
    ingredients_analysis_tags: list[str] | None
    labels_tags: list[str] | None
    fetched_at: str


class FoodDetailOut(FoodOut):
    """One catalog food as the product page reads it (``get_food``'s payload)."""

    products: list[FoodProductOut]
    effective: EffectiveNutritionOut
    quality: FoodQualityOut | None
    notices: list[dict[str, Any]]


class FoodList(BaseModel):
    """A page of the household's live catalog, by name."""

    foods: list[FoodOut]
    next_cursor: str | None


class FoodMatches(BaseModel):
    """``search_food``'s hits: household foods first, then Open Food Facts."""

    foods: list[dict[str, Any]]


class UsualAmountIn(BaseModel):
    """How much is usually bought; both blank clears it."""

    amount: float | None = None
    unit: str | None = None


class UsualProductSet(BaseModel):
    """The product to make the food's usual; ``null`` clears it. An id that is not
    a uuid is refused here (422), never sent to Postgres. The Usuals edit sheet
    sends the usual store, amount and "Add when it runs low" with it, saved in
    the same transaction; a key left out keeps its value, ``null`` clears it."""

    product_id: UUID | None
    usual_store_id: str | None = None
    usual_amount: UsualAmountIn | None = None
    restock_when_low: bool | None = None


class UsualList(BaseModel):
    """Every usual with its products and whether it is due (``list_usuals``)."""

    today: str
    is_restock_day: bool
    usuals: list[dict[str, Any]]


class ScoredProduct(BaseModel):
    food_id: str | None
    barcode: str | None
    name: str
    brand: str | None


class ScoreBreakdownEntry(BaseModel):
    part: Literal["nutrition", "processing", "additives", "environment"]
    value: float | None
    weight: float
    known: bool
    source: str | None
    label: str
    display: str | None
    status: Literal["good", "warn", "over"] | None


class ProductInfoRow(BaseModel):
    kind: Literal["sugars", "saturated-fat"]
    per_100g: float | None
    level: Literal["low", "moderate", "high"] | None
    status: Literal["good", "warn", "over"]


class MemberCheck(BaseModel):
    user_id: str
    name: str
    notices: list[dict[str, Any]]
    verdict: Literal["good", "careful", "avoid"]
    reason: str


class ProductScoreOut(BaseModel):
    """``rate_product``'s payload: the viewer's score and each member's check."""

    found: bool
    product: ScoredProduct
    score: int | None
    label: Literal["good", "middling", "poor", "not_enough_data"]
    preset: str
    preset_label: str
    breakdown: list[ScoreBreakdownEntry]
    parts_used: int
    parts_total: int
    missing: list[Literal["nutrition", "processing", "additives", "environment"]]
    info_rows: list[ProductInfoRow]
    checks: list[MemberCheck]


# ---- the recorded tool specs


SEARCH_FOOD_SPEC = tool_spec(
    "search_food",
    title="Search Food",
    description="Search the household food catalog first, then Open Food Facts. Household hits include food_id; household products are marked with the plain food they belong to. When online lookups are paused, only household foods are returned. Prefer passing food_id to fridge, grocery, and recipe add tools. Do not use this to search logged meals — that is search_meals.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"query": {"type": "string", "minLength": 1}},
            "required": ["query"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "foods": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "name": {"type": "string"},
                            "brand": {"type": ["string", "null"]},
                            "source": {"type": "string"},
                            "barcode": {"type": ["string", "null"]},
                            "calories": {"type": ["number", "null"]},
                            "protein_g": {"type": ["number", "null"]},
                            "carbs_g": {"type": ["number", "null"]},
                            "fat_g": {"type": ["number", "null"]},
                            "fiber_g": {"type": ["number", "null"]},
                            "sugar_g": {"type": ["number", "null"]},
                            "serving": {"type": ["string", "null"]},
                            "default_unit": {"type": ["string", "null"]},
                            "generic_food_id": {"type": ["string", "null"]},
                            "generic_food_name": {"type": ["string", "null"]},
                        },
                        "required": [
                            "food_id",
                            "name",
                            "brand",
                            "source",
                            "barcode",
                            "calories",
                            "protein_g",
                            "carbs_g",
                            "fat_g",
                            "fiber_g",
                            "sugar_g",
                            "serving",
                            "default_unit",
                            "generic_food_id",
                            "generic_food_name",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["foods"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"query": {"type": "string", "minLength": 1}},
            "required": ["query"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "foods": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": ["string", "null"]},
                            "name": {"type": "string"},
                            "brand": {"type": ["string", "null"]},
                            "source": {"type": "string"},
                            "barcode": {"type": ["string", "null"]},
                            "calories": {"type": ["number", "null"]},
                            "protein_g": {"type": ["number", "null"]},
                            "carbs_g": {"type": ["number", "null"]},
                            "fat_g": {"type": ["number", "null"]},
                            "fiber_g": {"type": ["number", "null"]},
                            "sugar_g": {"type": ["number", "null"]},
                            "serving": {"type": ["string", "null"]},
                            "default_unit": {"type": ["string", "null"]},
                            "generic_food_id": {"type": ["string", "null"]},
                            "generic_food_name": {"type": ["string", "null"]},
                        },
                        "required": [
                            "food_id",
                            "name",
                            "brand",
                            "source",
                            "barcode",
                            "calories",
                            "protein_g",
                            "carbs_g",
                            "fat_g",
                            "fiber_g",
                            "sugar_g",
                            "serving",
                            "default_unit",
                            "generic_food_id",
                            "generic_food_name",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["foods"],
            "additionalProperties": False,
        },
    },
)


GET_FOOD_SPEC = tool_spec(
    "get_food",
    title="Get Food",
    description="Read one household catalog food, including aliases, barcodes, stored nutrition per 100 g, default unit, grams per each, grams per millilitre, and allergens. Returns stored usual store and usual amount on the row plus effective usual store/amount (read through the usual product for plain foods). Also lists the food family's products and usual product, with effective nutrition (what recipes and new meal logs read through the usual product). `notices` includes open food.possible_duplicate notices when this food is one side of a suggested duplicate pair.",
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
            "properties": {"food_id": {"type": "string"}},
            "required": ["food_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "name": {"type": "string"},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": "string"},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {"type": ["string", "null"]},
                "allergens": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "barcodes": {"type": "array", "items": {"type": "string"}},
                "archived": {"type": "boolean"},
                "generic_food_id": {"type": ["string", "null"]},
                "usual_product_id": {"type": ["string", "null"]},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
                "products": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "brand": {"type": ["string", "null"]},
                            "usual": {"type": "boolean"},
                        },
                        "required": ["id", "name", "brand", "usual"],
                        "additionalProperties": False,
                    },
                },
                "effective": {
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
                        "nutrition_source": {"type": ["string", "null"]},
                        "grams_per_each": {"type": ["number", "null"]},
                        "grams_per_ml": {"type": ["number", "null"]},
                        "allergens": {"type": "array", "items": {"type": "string"}},
                        "product": {
                            "anyOf": [
                                {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "brand": {"type": ["string", "null"]},
                                    },
                                    "required": ["id", "name", "brand"],
                                    "additionalProperties": False,
                                },
                                {"type": "null"},
                            ]
                        },
                        "usual_store_id": {"type": ["string", "null"]},
                        "usual_amount": {"type": ["number", "null"]},
                        "usual_unit": {"type": ["string", "null"]},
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
                        "nutrition_source",
                        "grams_per_each",
                        "grams_per_ml",
                        "allergens",
                        "product",
                        "usual_store_id",
                        "usual_amount",
                        "usual_unit",
                    ],
                    "additionalProperties": False,
                },
                "quality": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "nutriscore_grade": {
                                    "anyOf": [
                                        {
                                            "type": "string",
                                            "enum": ["a", "b", "c", "d", "e"],
                                        },
                                        {"type": "null"},
                                    ]
                                },
                                "nova_group": {
                                    "anyOf": [
                                        {
                                            "anyOf": [
                                                {"type": "number", "const": 1},
                                                {"type": "number", "const": 2},
                                                {"type": "number", "const": 3},
                                                {"type": "number", "const": 4},
                                            ]
                                        },
                                        {"type": "null"},
                                    ]
                                },
                                "ecoscore_grade": {
                                    "anyOf": [
                                        {
                                            "type": "string",
                                            "enum": [
                                                "a-plus",
                                                "a",
                                                "b",
                                                "c",
                                                "d",
                                                "e",
                                                "f",
                                            ],
                                        },
                                        {"type": "null"},
                                    ]
                                },
                                "additives": {
                                    "anyOf": [
                                        {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "tag": {"type": "string"},
                                                    "risk": {
                                                        "anyOf": [
                                                            {
                                                                "type": "string",
                                                                "enum": [
                                                                    "high",
                                                                    "moderate",
                                                                    "none",
                                                                ],
                                                            },
                                                            {"type": "null"},
                                                        ]
                                                    },
                                                },
                                                "required": ["tag", "risk"],
                                                "additionalProperties": False,
                                            },
                                        },
                                        {"type": "null"},
                                    ]
                                },
                                "allergens_tags": {
                                    "anyOf": [
                                        {"type": "array", "items": {"type": "string"}},
                                        {"type": "null"},
                                    ]
                                },
                                "traces_tags": {
                                    "anyOf": [
                                        {"type": "array", "items": {"type": "string"}},
                                        {"type": "null"},
                                    ]
                                },
                                "ingredients_analysis_tags": {
                                    "anyOf": [
                                        {"type": "array", "items": {"type": "string"}},
                                        {"type": "null"},
                                    ]
                                },
                                "labels_tags": {
                                    "anyOf": [
                                        {"type": "array", "items": {"type": "string"}},
                                        {"type": "null"},
                                    ]
                                },
                                "fetched_at": {"type": "string"},
                            },
                            "required": [
                                "nutriscore_grade",
                                "nova_group",
                                "ecoscore_grade",
                                "additives",
                                "allergens_tags",
                                "traces_tags",
                                "ingredients_analysis_tags",
                                "labels_tags",
                                "fetched_at",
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
                                "enum": ["block", "warn", "info"],
                                "description": "block: "
                                "raise "
                                "with "
                                "the "
                                "person "
                                "before "
                                "acting; "
                                "warn: "
                                "something "
                                "is "
                                "wrong; "
                                "info: "
                                "a "
                                "suggestion",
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
                                "description": "Full "
                                "sentence "
                                "for "
                                "the "
                                "model "
                                "and "
                                "UI, "
                                "from "
                                "the "
                                "notice "
                                "registry.",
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
                "id",
                "kind",
                "name",
                "brand",
                "default_unit",
                "grams_per_each",
                "grams_per_ml",
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "caffeine_mg",
                "nutrition_source",
                "allergens",
                "aliases",
                "barcodes",
                "archived",
                "generic_food_id",
                "usual_product_id",
                "usual_store_id",
                "usual_amount",
                "usual_unit",
                "products",
                "effective",
                "quality",
                "notices",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"food_id": {"type": "string"}},
            "required": ["food_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "name": {"type": "string"},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": "string"},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {"type": ["string", "null"]},
                "allergens": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "barcodes": {"type": "array", "items": {"type": "string"}},
                "archived": {"type": "boolean"},
                "generic_food_id": {"type": ["string", "null"]},
                "usual_product_id": {"type": ["string", "null"]},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
                "products": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "brand": {"type": ["string", "null"]},
                            "usual": {"type": "boolean"},
                        },
                        "required": ["id", "name", "brand", "usual"],
                        "additionalProperties": False,
                    },
                },
                "effective": {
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
                        "nutrition_source": {"type": ["string", "null"]},
                        "grams_per_each": {"type": ["number", "null"]},
                        "grams_per_ml": {"type": ["number", "null"]},
                        "allergens": {"type": "array", "items": {"type": "string"}},
                        "product": {
                            "anyOf": [
                                {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "brand": {"type": ["string", "null"]},
                                    },
                                    "required": ["id", "name", "brand"],
                                    "additionalProperties": False,
                                },
                                {"type": "null"},
                            ]
                        },
                        "usual_store_id": {"type": ["string", "null"]},
                        "usual_amount": {"type": ["number", "null"]},
                        "usual_unit": {"type": ["string", "null"]},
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
                        "nutrition_source",
                        "grams_per_each",
                        "grams_per_ml",
                        "allergens",
                        "product",
                        "usual_store_id",
                        "usual_amount",
                        "usual_unit",
                    ],
                    "additionalProperties": False,
                },
                "quality": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {
                                "nutriscore_grade": {
                                    "anyOf": [
                                        {
                                            "type": "string",
                                            "enum": ["a", "b", "c", "d", "e"],
                                        },
                                        {"type": "null"},
                                    ]
                                },
                                "nova_group": {
                                    "anyOf": [
                                        {
                                            "anyOf": [
                                                {"type": "number", "const": 1},
                                                {"type": "number", "const": 2},
                                                {"type": "number", "const": 3},
                                                {"type": "number", "const": 4},
                                            ]
                                        },
                                        {"type": "null"},
                                    ]
                                },
                                "ecoscore_grade": {
                                    "anyOf": [
                                        {
                                            "type": "string",
                                            "enum": [
                                                "a-plus",
                                                "a",
                                                "b",
                                                "c",
                                                "d",
                                                "e",
                                                "f",
                                            ],
                                        },
                                        {"type": "null"},
                                    ]
                                },
                                "additives": {
                                    "anyOf": [
                                        {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "tag": {"type": "string"},
                                                    "risk": {
                                                        "anyOf": [
                                                            {
                                                                "type": "string",
                                                                "enum": [
                                                                    "high",
                                                                    "moderate",
                                                                    "none",
                                                                ],
                                                            },
                                                            {"type": "null"},
                                                        ]
                                                    },
                                                },
                                                "required": ["tag", "risk"],
                                                "additionalProperties": False,
                                            },
                                        },
                                        {"type": "null"},
                                    ]
                                },
                                "allergens_tags": {
                                    "anyOf": [
                                        {"type": "array", "items": {"type": "string"}},
                                        {"type": "null"},
                                    ]
                                },
                                "traces_tags": {
                                    "anyOf": [
                                        {"type": "array", "items": {"type": "string"}},
                                        {"type": "null"},
                                    ]
                                },
                                "ingredients_analysis_tags": {
                                    "anyOf": [
                                        {"type": "array", "items": {"type": "string"}},
                                        {"type": "null"},
                                    ]
                                },
                                "labels_tags": {
                                    "anyOf": [
                                        {"type": "array", "items": {"type": "string"}},
                                        {"type": "null"},
                                    ]
                                },
                                "fetched_at": {"type": "string"},
                            },
                            "required": [
                                "nutriscore_grade",
                                "nova_group",
                                "ecoscore_grade",
                                "additives",
                                "allergens_tags",
                                "traces_tags",
                                "ingredients_analysis_tags",
                                "labels_tags",
                                "fetched_at",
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
                                "enum": ["block", "warn", "info"],
                                "description": "block: "
                                "raise "
                                "with "
                                "the "
                                "person "
                                "before "
                                "acting; "
                                "warn: "
                                "something "
                                "is "
                                "wrong; "
                                "info: "
                                "a "
                                "suggestion",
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
                                "description": "Full "
                                "sentence "
                                "for "
                                "the "
                                "model "
                                "and "
                                "UI, "
                                "from "
                                "the "
                                "notice "
                                "registry.",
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
                "id",
                "kind",
                "name",
                "brand",
                "default_unit",
                "grams_per_each",
                "grams_per_ml",
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "caffeine_mg",
                "nutrition_source",
                "allergens",
                "aliases",
                "barcodes",
                "archived",
                "generic_food_id",
                "usual_product_id",
                "usual_store_id",
                "usual_amount",
                "usual_unit",
                "products",
                "effective",
                "quality",
                "notices",
            ],
            "additionalProperties": False,
        },
    },
)


CONVERT_QUANTITY_SPEC = tool_spec(
    "convert_quantity",
    title="Convert Quantity",
    description="Convert an amount between units, for a food when the units differ in kind. Within weight (mg, g, kg, oz, lb) or within volume (ml, l, tsp, tbsp, fl oz, cup, pint, quart, gallon) the unit table alone converts and food_id is optional. Between weight, volume and count (each) the food's own grams per ml or grams per item is required: read from the usual product first (its stored value, then its serving line when that line states both a volume and a weight, such as '2 tbsp (30 g)'), then the plain food. Nothing is guessed: with no factor the result is ok false with the factor named, and you should ask the person or set it with upsert_food (grams_per_ml, grams_per_each) rather than assume 1 g = 1 ml. Cup, tbsp and tsp are the US nutrition-label sizes (240, 15, 5 ml); pint, quart and gallon are US customary. Writes (fridge, grocery, recipes, usual amounts) accept the same spellings ('cups', 'pints', 'litres') and store the standard unit.",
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
                "amount": {
                    "type": "number",
                    "description": "The amount to convert, in `unit`.",
                },
                "unit": {"type": "string", "description": "The unit the amount is in."},
                "to_unit": {"type": "string", "description": "The unit to convert to."},
                "food_id": {
                    "description": "Household catalog food "
                    "(plain food or product). "
                    "Required to convert "
                    "between weight, volume and "
                    "count.",
                    "type": "string",
                },
            },
            "required": ["amount", "unit", "to_unit"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": ["string", "null"]},
                "from": {
                    "type": "object",
                    "properties": {
                        "amount": {"type": "number"},
                        "unit": {"type": "string"},
                    },
                    "required": ["amount", "unit"],
                    "additionalProperties": False,
                },
                "food_id": {"type": ["string", "null"]},
                "factors_used": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "factor": {
                                "type": "string",
                                "enum": ["grams_per_ml", "grams_per_each"],
                            },
                            "value": {"type": "number"},
                            "source": {
                                "type": "string",
                                "enum": [
                                    "product",
                                    "product_serving",
                                    "food",
                                    "food_serving",
                                ],
                            },
                            "from_food_id": {"type": "string"},
                            "from_food_name": {"type": "string"},
                            "serving_label": {"type": ["string", "null"]},
                        },
                        "required": [
                            "factor",
                            "value",
                            "source",
                            "from_food_id",
                            "from_food_name",
                            "serving_label",
                        ],
                        "additionalProperties": False,
                    },
                },
                "reason": {
                    "anyOf": [
                        {
                            "type": "string",
                            "enum": [
                                "unknown_unit",
                                "missing_grams_per_ml",
                                "missing_grams_per_each",
                                "needs_food",
                            ],
                        },
                        {"type": "null"},
                    ]
                },
                "message": {"type": "string"},
            },
            "required": [
                "ok",
                "amount",
                "unit",
                "from",
                "food_id",
                "factors_used",
                "reason",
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
                "amount": {
                    "type": "number",
                    "description": "The amount to convert, in `unit`.",
                },
                "unit": {"type": "string", "description": "The unit the amount is in."},
                "to_unit": {"type": "string", "description": "The unit to convert to."},
                "food_id": {
                    "description": "Household catalog food "
                    "(plain food or product). "
                    "Required to convert "
                    "between weight, volume and "
                    "count.",
                    "type": "string",
                },
            },
            "required": ["amount", "unit", "to_unit"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": ["string", "null"]},
                "from": {
                    "type": "object",
                    "properties": {
                        "amount": {"type": "number"},
                        "unit": {"type": "string"},
                    },
                    "required": ["amount", "unit"],
                    "additionalProperties": False,
                },
                "food_id": {"type": ["string", "null"]},
                "factors_used": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "factor": {
                                "type": "string",
                                "enum": ["grams_per_ml", "grams_per_each"],
                            },
                            "value": {"type": "number"},
                            "source": {
                                "type": "string",
                                "enum": [
                                    "product",
                                    "product_serving",
                                    "food",
                                    "food_serving",
                                ],
                            },
                            "from_food_id": {"type": "string"},
                            "from_food_name": {"type": "string"},
                            "serving_label": {"type": ["string", "null"]},
                        },
                        "required": [
                            "factor",
                            "value",
                            "source",
                            "from_food_id",
                            "from_food_name",
                            "serving_label",
                        ],
                        "additionalProperties": False,
                    },
                },
                "reason": {
                    "anyOf": [
                        {
                            "type": "string",
                            "enum": [
                                "unknown_unit",
                                "missing_grams_per_ml",
                                "missing_grams_per_each",
                                "needs_food",
                            ],
                        },
                        {"type": "null"},
                    ]
                },
                "message": {"type": "string"},
            },
            "required": [
                "ok",
                "amount",
                "unit",
                "from",
                "food_id",
                "factors_used",
                "reason",
                "message",
            ],
            "additionalProperties": False,
        },
    },
)


UPSERT_FOOD_SPEC = tool_spec(
    "upsert_food",
    title="Upsert Food",
    description="Create or update a household catalog food. Pass food_id to edit. Pass generic_food_id when creating to add a product (with hand-entered nutrition) under a plain food; optional barcode attaches to the new row. Nutrition is per 100 g. Edit default_unit, grams_per_each, and grams_per_ml so counts and volumes convert. When creating without food_id, an existing food matches only on the same name and brand (punctuation and case aside) and keeps its stored name; pass food_id to rename. Manual foods and supplies use name when creating.",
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
                "food_id": {"type": "string"},
                "generic_food_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "name": {"type": "string"},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": "string"},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {
                    "anyOf": [
                        {
                            "type": "string",
                            "enum": ["openfoodfacts", "manual", "estimate", "recipe"],
                        },
                        {"type": "null"},
                    ]
                },
                "allergens": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "archived": {"type": "boolean"},
                "barcode": {"type": "string"},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
                "on_similar": {
                    "description": "What to do when a new "
                    "name is probably an "
                    'existing food. "ask" '
                    "(default) writes "
                    "nothing and returns "
                    'status "similar_foods" '
                    "with the candidates so "
                    "you can ask the person. "
                    '"create" creates the '
                    "new food anyway; use it "
                    "only in unattended or "
                    "scheduled runs, where "
                    "the pair then shows up "
                    "under Possible "
                    "duplicates.",
                    "type": "string",
                    "enum": ["ask", "create"],
                },
                "new_food": {
                    "description": "true after the person "
                    "confirmed this is a new "
                    "food, not one of the "
                    "similar_foods candidates. "
                    "Creates it without asking "
                    "again.",
                    "type": "boolean",
                },
            },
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
                "kind": {
                    "anyOf": [
                        {"type": "string", "enum": ["food", "supply"]},
                        {"type": "null"},
                    ]
                },
                "name": {"type": ["string", "null"]},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": ["string", "null"]},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {"type": ["string", "null"]},
                "allergens": {
                    "anyOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "null"},
                    ]
                },
                "aliases": {
                    "anyOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "null"},
                    ]
                },
                "barcodes": {
                    "anyOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "null"},
                    ]
                },
                "archived": {"type": ["boolean", "null"]},
                "generic_food_id": {"type": ["string", "null"]},
                "usual_product_id": {"type": ["string", "null"]},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
            },
            "required": [
                "status",
                "similar_foods",
                "id",
                "kind",
                "name",
                "brand",
                "default_unit",
                "grams_per_each",
                "grams_per_ml",
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "caffeine_mg",
                "nutrition_source",
                "allergens",
                "aliases",
                "barcodes",
                "archived",
                "generic_food_id",
                "usual_product_id",
                "usual_store_id",
                "usual_amount",
                "usual_unit",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "food_id": {"type": "string"},
                "generic_food_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "name": {"type": "string"},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": "string"},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {
                    "anyOf": [
                        {
                            "type": "string",
                            "enum": ["openfoodfacts", "manual", "estimate", "recipe"],
                        },
                        {"type": "null"},
                    ]
                },
                "allergens": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "archived": {"type": "boolean"},
                "barcode": {"type": "string"},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
                "on_similar": {
                    "description": "What to do when a new "
                    "name is probably an "
                    'existing food. "ask" '
                    "(default) writes "
                    "nothing and returns "
                    'status "similar_foods" '
                    "with the candidates so "
                    "you can ask the person. "
                    '"create" creates the '
                    "new food anyway; use it "
                    "only in unattended or "
                    "scheduled runs, where "
                    "the pair then shows up "
                    "under Possible "
                    "duplicates.",
                    "type": "string",
                    "enum": ["ask", "create"],
                },
                "new_food": {
                    "description": "true after the person "
                    "confirmed this is a new "
                    "food, not one of the "
                    "similar_foods candidates. "
                    "Creates it without asking "
                    "again.",
                    "type": "boolean",
                },
            },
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
                "kind": {
                    "anyOf": [
                        {"type": "string", "enum": ["food", "supply"]},
                        {"type": "null"},
                    ]
                },
                "name": {"type": ["string", "null"]},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": ["string", "null"]},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {"type": ["string", "null"]},
                "allergens": {
                    "anyOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "null"},
                    ]
                },
                "aliases": {
                    "anyOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "null"},
                    ]
                },
                "barcodes": {
                    "anyOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "null"},
                    ]
                },
                "archived": {"type": ["boolean", "null"]},
                "generic_food_id": {"type": ["string", "null"]},
                "usual_product_id": {"type": ["string", "null"]},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
            },
            "required": [
                "status",
                "similar_foods",
                "id",
                "kind",
                "name",
                "brand",
                "default_unit",
                "grams_per_each",
                "grams_per_ml",
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "caffeine_mg",
                "nutrition_source",
                "allergens",
                "aliases",
                "barcodes",
                "archived",
                "generic_food_id",
                "usual_product_id",
                "usual_store_id",
                "usual_amount",
                "usual_unit",
            ],
            "additionalProperties": False,
        },
    },
)


MERGE_FOODS_SPEC = tool_spec(
    "merge_foods",
    title="Merge Foods",
    description="Merge two household catalog foods. keep_id stays; drop_id is archived and its barcodes, aliases, and item references move to keep_id. Also clears the pair from Settings \u203a Saved foods & recipes \u203a Possible duplicates.",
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
                "keep_id": {"type": "string"},
                "drop_id": {"type": "string"},
            },
            "required": ["keep_id", "drop_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "name": {"type": "string"},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": "string"},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {"type": ["string", "null"]},
                "allergens": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "barcodes": {"type": "array", "items": {"type": "string"}},
                "archived": {"type": "boolean"},
                "generic_food_id": {"type": ["string", "null"]},
                "usual_product_id": {"type": ["string", "null"]},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
            },
            "required": [
                "id",
                "kind",
                "name",
                "brand",
                "default_unit",
                "grams_per_each",
                "grams_per_ml",
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "caffeine_mg",
                "nutrition_source",
                "allergens",
                "aliases",
                "barcodes",
                "archived",
                "generic_food_id",
                "usual_product_id",
                "usual_store_id",
                "usual_amount",
                "usual_unit",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "keep_id": {"type": "string"},
                "drop_id": {"type": "string"},
            },
            "required": ["keep_id", "drop_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "name": {"type": "string"},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": "string"},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {"type": ["string", "null"]},
                "allergens": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "barcodes": {"type": "array", "items": {"type": "string"}},
                "archived": {"type": "boolean"},
                "generic_food_id": {"type": ["string", "null"]},
                "usual_product_id": {"type": ["string", "null"]},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
            },
            "required": [
                "id",
                "kind",
                "name",
                "brand",
                "default_unit",
                "grams_per_each",
                "grams_per_ml",
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "caffeine_mg",
                "nutrition_source",
                "allergens",
                "aliases",
                "barcodes",
                "archived",
                "generic_food_id",
                "usual_product_id",
                "usual_store_id",
                "usual_amount",
                "usual_unit",
            ],
            "additionalProperties": False,
        },
    },
)


LINK_PRODUCT_SPEC = tool_spec(
    "link_product",
    title="Link Product",
    description="Make a household catalog food a product of a plain food (Kirkland Large Eggs → Eggs), or pass food_id null to unlink it. A product's nutrition is what recipes and meals use when it is the plain food's usual product (see set_usual_product). One level deep: a product cannot have products. To link a household food already found by barcode (search_food or lookup_barcode), pass its food_id.",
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
                "product_food_id": {"type": "string"},
                "food_id": {"type": ["string", "null"]},
            },
            "required": ["product_food_id", "food_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "name": {"type": "string"},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": "string"},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {"type": ["string", "null"]},
                "allergens": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "barcodes": {"type": "array", "items": {"type": "string"}},
                "archived": {"type": "boolean"},
                "generic_food_id": {"type": ["string", "null"]},
                "usual_product_id": {"type": ["string", "null"]},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
            },
            "required": [
                "id",
                "kind",
                "name",
                "brand",
                "default_unit",
                "grams_per_each",
                "grams_per_ml",
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "caffeine_mg",
                "nutrition_source",
                "allergens",
                "aliases",
                "barcodes",
                "archived",
                "generic_food_id",
                "usual_product_id",
                "usual_store_id",
                "usual_amount",
                "usual_unit",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "product_food_id": {"type": "string"},
                "food_id": {"type": ["string", "null"]},
            },
            "required": ["product_food_id", "food_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "name": {"type": "string"},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": "string"},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {"type": ["string", "null"]},
                "allergens": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "barcodes": {"type": "array", "items": {"type": "string"}},
                "archived": {"type": "boolean"},
                "generic_food_id": {"type": ["string", "null"]},
                "usual_product_id": {"type": ["string", "null"]},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
            },
            "required": [
                "id",
                "kind",
                "name",
                "brand",
                "default_unit",
                "grams_per_each",
                "grams_per_ml",
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "caffeine_mg",
                "nutrition_source",
                "allergens",
                "aliases",
                "barcodes",
                "archived",
                "generic_food_id",
                "usual_product_id",
                "usual_store_id",
                "usual_amount",
                "usual_unit",
            ],
            "additionalProperties": False,
        },
    },
)


SET_USUAL_PRODUCT_SPEC = tool_spec(
    "set_usual_product",
    title="Set Usual Product",
    description="Set which product the household usually buys for a plain food, or pass product_food_id null to clear it. Optional store_id, amount, and unit are saved on that product (or on the plain food when product_food_id is null). Recipes, grocery lines and new meal logs read the plain food's nutrition and unit factors through its usual product; already-logged meals never change. Links the product to the food first if it is standalone. Never pick a brand for the household on your own: ask, then call this.",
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
                "food_id": {"type": "string"},
                "product_food_id": {"type": ["string", "null"]},
                "store_id": {"type": ["string", "null"]},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": ["string", "null"]},
            },
            "required": ["food_id", "product_food_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "name": {"type": "string"},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": "string"},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {"type": ["string", "null"]},
                "allergens": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "barcodes": {"type": "array", "items": {"type": "string"}},
                "archived": {"type": "boolean"},
                "generic_food_id": {"type": ["string", "null"]},
                "usual_product_id": {"type": ["string", "null"]},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
            },
            "required": [
                "id",
                "kind",
                "name",
                "brand",
                "default_unit",
                "grams_per_each",
                "grams_per_ml",
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "caffeine_mg",
                "nutrition_source",
                "allergens",
                "aliases",
                "barcodes",
                "archived",
                "generic_food_id",
                "usual_product_id",
                "usual_store_id",
                "usual_amount",
                "usual_unit",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "food_id": {"type": "string"},
                "product_food_id": {"type": ["string", "null"]},
                "store_id": {"type": ["string", "null"]},
                "amount": {"type": ["number", "null"]},
                "unit": {"type": ["string", "null"]},
            },
            "required": ["food_id", "product_food_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["food", "supply"]},
                "name": {"type": "string"},
                "brand": {"type": ["string", "null"]},
                "default_unit": {"type": "string"},
                "grams_per_each": {"type": ["number", "null"]},
                "grams_per_ml": {"type": ["number", "null"]},
                "calories": {"type": ["number", "null"]},
                "protein_g": {"type": ["number", "null"]},
                "carbs_g": {"type": ["number", "null"]},
                "fat_g": {"type": ["number", "null"]},
                "fiber_g": {"type": ["number", "null"]},
                "sugar_g": {"type": ["number", "null"]},
                "alcohol_g": {"type": ["number", "null"]},
                "caffeine_mg": {"type": ["number", "null"]},
                "nutrition_source": {"type": ["string", "null"]},
                "allergens": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "barcodes": {"type": "array", "items": {"type": "string"}},
                "archived": {"type": "boolean"},
                "generic_food_id": {"type": ["string", "null"]},
                "usual_product_id": {"type": ["string", "null"]},
                "usual_store_id": {"type": ["string", "null"]},
                "usual_amount": {"type": ["number", "null"]},
                "usual_unit": {"type": ["string", "null"]},
            },
            "required": [
                "id",
                "kind",
                "name",
                "brand",
                "default_unit",
                "grams_per_each",
                "grams_per_ml",
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "alcohol_g",
                "caffeine_mg",
                "nutrition_source",
                "allergens",
                "aliases",
                "barcodes",
                "archived",
                "generic_food_id",
                "usual_product_id",
                "usual_store_id",
                "usual_amount",
                "usual_unit",
            ],
            "additionalProperties": False,
        },
    },
)


LOOKUP_BARCODE_SPEC = tool_spec(
    "lookup_barcode",
    title="Look Up Barcode",
    description="Look up a packaged product's label nutrition by barcode via Open Food Facts. The figures are label data transcribed by the OFF community: better than estimating, but unverified and possibly wrong, stale or missing. Pass the barcode digits (EAN/UPC, 8\u201314 digits). The user can type them, or you can read the digits printed under the barcode from a photo of the package. Returns the product name, serving, and macros, which you can then pass to log_meal scaled to the amount eaten. When Open Food Facts has computed them, it also returns the Nutri-Score (A\u2013E, a nutritional-quality grade) and NOVA group (1\u20134, how processed the product is) — pass these along if the user asks about the product's quality; they're omitted, not \"n/a\", when OFF hasn't computed one. If no product is found, fall back to web search or estimation. When online lookups are paused, saved household foods for that barcode are returned instead. When the product is not in the household catalog yet, add it with upsert_food passing barcode (and generic_food_id to file it under a plain food), with nutrition per 100 g. Two gaps to close yourself before logging: a fiber or sugar figure shown as n/a is missing data rather than a zero, so estimate it and pass it anyway; and Open Food Facts carries no caffeine at all, so for a coffee, tea, cola, energy drink or other caffeinated product get caffeine_mg from the label or a web search.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "barcode": {
                    "type": "string",
                    "description": "Product barcode digits "
                    "(EAN-8/13, UPC-A/E, or "
                    "GTIN-14). Spaces and "
                    "separators are ignored.",
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: "
                    "owner only; reads: any "
                    "member.",
                },
            },
            "required": ["barcode", "user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "barcode": {
                    "type": "string",
                    "description": "Product barcode digits "
                    "(EAN-8/13, UPC-A/E, or "
                    "GTIN-14). Spaces and "
                    "separators are ignored.",
                },
                "user_id": {
                    "description": "Household member to read. "
                    "Writes still require this "
                    "to match the signed-in "
                    "user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["barcode"],
        },
        "outputSchema": None,
    },
)


RATE_PRODUCT_SPEC = tool_spec(
    "rate_product",
    title="Rate Product",
    description="Score a packaged product for quality (Nutri-Score, NOVA, additives, environment) and list per-member allergen, trace, goal and dislike notices. Pass food_id for a household catalog product or barcode for a lookup (read from Open Food Facts, cached; never adds it to the catalog). Optional user_id limits checks to one member.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "food_id": {
                    "description": "Household catalog food id.",
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "barcode": {
                    "description": "Product barcode digits. "
                    "Uses the household food "
                    "when linked, otherwise a "
                    "read-only Open Food Facts "
                    "lookup.",
                    "type": "string",
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: "
                    "owner only; reads: any "
                    "member.",
                },
            },
            "required": ["user_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "found": {"type": "boolean"},
                "product": {
                    "type": "object",
                    "properties": {
                        "food_id": {"type": ["string", "null"]},
                        "barcode": {"type": ["string", "null"]},
                        "name": {"type": "string"},
                        "brand": {"type": ["string", "null"]},
                    },
                    "required": ["food_id", "barcode", "name", "brand"],
                    "additionalProperties": False,
                },
                "score": {"type": ["number", "null"]},
                "label": {
                    "type": "string",
                    "enum": ["good", "middling", "poor", "not_enough_data"],
                },
                "preset": {"type": "string"},
                "preset_label": {"type": "string"},
                "breakdown": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "part": {
                                "type": "string",
                                "enum": [
                                    "nutrition",
                                    "processing",
                                    "additives",
                                    "environment",
                                ],
                            },
                            "value": {"type": ["number", "null"]},
                            "weight": {"type": "number"},
                            "known": {"type": "boolean"},
                            "source": {"type": ["string", "null"]},
                            "label": {"type": "string"},
                            "display": {"type": ["string", "null"]},
                            "status": {
                                "anyOf": [
                                    {
                                        "type": "string",
                                        "enum": ["good", "warn", "over"],
                                    },
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": [
                            "part",
                            "value",
                            "weight",
                            "known",
                            "source",
                            "label",
                            "display",
                            "status",
                        ],
                        "additionalProperties": False,
                    },
                },
                "parts_used": {"type": "number"},
                "parts_total": {"type": "number"},
                "missing": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["nutrition", "processing", "additives", "environment"],
                    },
                },
                "info_rows": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": ["sugars", "saturated-fat"],
                            },
                            "per_100g": {"type": ["number", "null"]},
                            "level": {
                                "anyOf": [
                                    {
                                        "type": "string",
                                        "enum": ["low", "moderate", "high"],
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "status": {
                                "type": "string",
                                "enum": ["good", "warn", "over"],
                            },
                        },
                        "required": ["kind", "per_100g", "level", "status"],
                        "additionalProperties": False,
                    },
                },
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "user_id": {"type": "string"},
                            "name": {"type": "string"},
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
                                            "description": "block: "
                                            "raise "
                                            "with "
                                            "the "
                                            "person "
                                            "before "
                                            "acting; "
                                            "warn: "
                                            "something "
                                            "is "
                                            "wrong; "
                                            "info: "
                                            "a "
                                            "suggestion",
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
                                                    "type": ["string", "null"]
                                                },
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
                                            "description": "Full "
                                            "sentence "
                                            "for "
                                            "the "
                                            "model "
                                            "and "
                                            "UI, "
                                            "from "
                                            "the "
                                            "notice "
                                            "registry.",
                                        },
                                        "action": {
                                            "anyOf": [
                                                {
                                                    "type": "object",
                                                    "properties": {
                                                        "label": {"type": "string"}
                                                    },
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
                                                {
                                                    "type": "string",
                                                    "enum": ["over", "warn", "dim"],
                                                },
                                                {"type": "null"},
                                            ]
                                        },
                                        "detail_tone": {
                                            "anyOf": [
                                                {
                                                    "type": "string",
                                                    "enum": ["over", "warn", "dim"],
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
                                                        "subject_id": {
                                                            "type": "string"
                                                        },
                                                        "related_id": {
                                                            "type": ["string", "null"]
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
                            "verdict": {
                                "type": "string",
                                "enum": ["good", "careful", "avoid"],
                            },
                            "reason": {"type": "string"},
                        },
                        "required": ["user_id", "name", "notices", "verdict", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": [
                "found",
                "product",
                "score",
                "label",
                "preset",
                "preset_label",
                "breakdown",
                "parts_used",
                "parts_total",
                "missing",
                "info_rows",
                "checks",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "food_id": {
                    "description": "Household catalog food id.",
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                },
                "barcode": {
                    "description": "Product barcode digits. "
                    "Uses the household food "
                    "when linked, otherwise a "
                    "read-only Open Food Facts "
                    "lookup.",
                    "type": "string",
                },
                "user_id": {
                    "description": "Household member to read. "
                    "Writes still require this "
                    "to match the signed-in "
                    "user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "found": {"type": "boolean"},
                "product": {
                    "type": "object",
                    "properties": {
                        "food_id": {"type": ["string", "null"]},
                        "barcode": {"type": ["string", "null"]},
                        "name": {"type": "string"},
                        "brand": {"type": ["string", "null"]},
                    },
                    "required": ["food_id", "barcode", "name", "brand"],
                    "additionalProperties": False,
                },
                "score": {"type": ["number", "null"]},
                "label": {
                    "type": "string",
                    "enum": ["good", "middling", "poor", "not_enough_data"],
                },
                "preset": {"type": "string"},
                "preset_label": {"type": "string"},
                "breakdown": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "part": {
                                "type": "string",
                                "enum": [
                                    "nutrition",
                                    "processing",
                                    "additives",
                                    "environment",
                                ],
                            },
                            "value": {"type": ["number", "null"]},
                            "weight": {"type": "number"},
                            "known": {"type": "boolean"},
                            "source": {"type": ["string", "null"]},
                            "label": {"type": "string"},
                            "display": {"type": ["string", "null"]},
                            "status": {
                                "anyOf": [
                                    {
                                        "type": "string",
                                        "enum": ["good", "warn", "over"],
                                    },
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": [
                            "part",
                            "value",
                            "weight",
                            "known",
                            "source",
                            "label",
                            "display",
                            "status",
                        ],
                        "additionalProperties": False,
                    },
                },
                "parts_used": {"type": "number"},
                "parts_total": {"type": "number"},
                "missing": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["nutrition", "processing", "additives", "environment"],
                    },
                },
                "info_rows": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": ["sugars", "saturated-fat"],
                            },
                            "per_100g": {"type": ["number", "null"]},
                            "level": {
                                "anyOf": [
                                    {
                                        "type": "string",
                                        "enum": ["low", "moderate", "high"],
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "status": {
                                "type": "string",
                                "enum": ["good", "warn", "over"],
                            },
                        },
                        "required": ["kind", "per_100g", "level", "status"],
                        "additionalProperties": False,
                    },
                },
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "user_id": {"type": "string"},
                            "name": {"type": "string"},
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
                                            "description": "block: "
                                            "raise "
                                            "with "
                                            "the "
                                            "person "
                                            "before "
                                            "acting; "
                                            "warn: "
                                            "something "
                                            "is "
                                            "wrong; "
                                            "info: "
                                            "a "
                                            "suggestion",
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
                                                    "type": ["string", "null"]
                                                },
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
                                            "description": "Full "
                                            "sentence "
                                            "for "
                                            "the "
                                            "model "
                                            "and "
                                            "UI, "
                                            "from "
                                            "the "
                                            "notice "
                                            "registry.",
                                        },
                                        "action": {
                                            "anyOf": [
                                                {
                                                    "type": "object",
                                                    "properties": {
                                                        "label": {"type": "string"}
                                                    },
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
                                                {
                                                    "type": "string",
                                                    "enum": ["over", "warn", "dim"],
                                                },
                                                {"type": "null"},
                                            ]
                                        },
                                        "detail_tone": {
                                            "anyOf": [
                                                {
                                                    "type": "string",
                                                    "enum": ["over", "warn", "dim"],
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
                                                        "subject_id": {
                                                            "type": "string"
                                                        },
                                                        "related_id": {
                                                            "type": ["string", "null"]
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
                            "verdict": {
                                "type": "string",
                                "enum": ["good", "careful", "avoid"],
                            },
                            "reason": {"type": "string"},
                        },
                        "required": ["user_id", "name", "notices", "verdict", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": [
                "found",
                "product",
                "score",
                "label",
                "preset",
                "preset_label",
                "breakdown",
                "parts_used",
                "parts_total",
                "missing",
                "info_rows",
                "checks",
            ],
            "additionalProperties": False,
        },
    },
)


LIST_USUALS_SPEC = tool_spec(
    "list_usuals",
    title="List Usuals",
    description="List every usual on the Usuals list (plain foods with products filed under them, added by hand, or bought on a schedule or when stock runs low) with all products filed under each and which is the usual, its schedule, low setting and store, and whether it is due today and why. Complete list, not a search: use it to check or clean up usual products. Call it when the user asks what to restock, or at the start of a chat on the household's restock day. Due usuals come first. To restock one, call add_grocery_line with its food_id.",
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
                "restock_weekday": {"type": "integer", "minimum": 0, "maximum": 6},
                "restock_weekday_name": {"type": "string"},
                "today": {"type": "string"},
                "is_restock_day": {"type": "boolean"},
                "restock_enabled": {"type": "boolean"},
                "usuals": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": "string"},
                            "name": {"type": "string"},
                            "kind": {"type": "string", "enum": ["food", "supply"]},
                            "product_name": {"type": ["string", "null"]},
                            "products": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "food_id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "is_usual": {"type": "boolean"},
                                    },
                                    "required": ["food_id", "name", "is_usual"],
                                    "additionalProperties": False,
                                },
                            },
                            "store_id": {"type": ["string", "null"]},
                            "store_name": {"type": ["string", "null"]},
                            "amount": {"type": ["number", "null"]},
                            "unit": {"type": "string"},
                            "schedule": {
                                "anyOf": [
                                    {
                                        "type": "string",
                                        "enum": ["weekly", "every_n_weeks", "monthly"],
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "every_weeks": {
                                "anyOf": [
                                    {
                                        "type": "integer",
                                        "minimum": -9007199254740991,
                                        "maximum": 9007199254740991,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "last_restocked_on": {"type": ["string", "null"]},
                            "restock_when_low": {"type": "boolean"},
                            "low_level": {"type": ["number", "null"]},
                            "paused": {"type": "boolean"},
                            "due": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "reason": {"type": "string"},
                                            "trigger": {
                                                "type": "string",
                                                "enum": ["schedule", "low"],
                                            },
                                        },
                                        "required": ["reason", "trigger"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "on_list": {"type": "boolean"},
                            "dismissed": {"type": "boolean"},
                        },
                        "required": [
                            "food_id",
                            "name",
                            "kind",
                            "product_name",
                            "products",
                            "store_id",
                            "store_name",
                            "amount",
                            "unit",
                            "schedule",
                            "every_weeks",
                            "last_restocked_on",
                            "restock_when_low",
                            "low_level",
                            "paused",
                            "due",
                            "on_list",
                            "dismissed",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": [
                "restock_weekday",
                "restock_weekday_name",
                "today",
                "is_restock_day",
                "restock_enabled",
                "usuals",
            ],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {"type": "object", "properties": {}},
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "restock_weekday": {"type": "integer", "minimum": 0, "maximum": 6},
                "restock_weekday_name": {"type": "string"},
                "today": {"type": "string"},
                "is_restock_day": {"type": "boolean"},
                "restock_enabled": {"type": "boolean"},
                "usuals": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {"type": "string"},
                            "name": {"type": "string"},
                            "kind": {"type": "string", "enum": ["food", "supply"]},
                            "product_name": {"type": ["string", "null"]},
                            "products": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "food_id": {"type": "string"},
                                        "name": {"type": "string"},
                                        "is_usual": {"type": "boolean"},
                                    },
                                    "required": ["food_id", "name", "is_usual"],
                                    "additionalProperties": False,
                                },
                            },
                            "store_id": {"type": ["string", "null"]},
                            "store_name": {"type": ["string", "null"]},
                            "amount": {"type": ["number", "null"]},
                            "unit": {"type": "string"},
                            "schedule": {
                                "anyOf": [
                                    {
                                        "type": "string",
                                        "enum": ["weekly", "every_n_weeks", "monthly"],
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "every_weeks": {
                                "anyOf": [
                                    {
                                        "type": "integer",
                                        "minimum": -9007199254740991,
                                        "maximum": 9007199254740991,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "last_restocked_on": {"type": ["string", "null"]},
                            "restock_when_low": {"type": "boolean"},
                            "low_level": {"type": ["number", "null"]},
                            "paused": {"type": "boolean"},
                            "due": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "reason": {"type": "string"},
                                            "trigger": {
                                                "type": "string",
                                                "enum": ["schedule", "low"],
                                            },
                                        },
                                        "required": ["reason", "trigger"],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                            "on_list": {"type": "boolean"},
                            "dismissed": {"type": "boolean"},
                        },
                        "required": [
                            "food_id",
                            "name",
                            "kind",
                            "product_name",
                            "products",
                            "store_id",
                            "store_name",
                            "amount",
                            "unit",
                            "schedule",
                            "every_weeks",
                            "last_restocked_on",
                            "restock_when_low",
                            "low_level",
                            "paused",
                            "due",
                            "on_list",
                            "dismissed",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": [
                "restock_weekday",
                "restock_weekday_name",
                "today",
                "is_restock_day",
                "restock_enabled",
                "usuals",
            ],
            "additionalProperties": False,
        },
    },
)


REMOVE_USUAL_SPEC = tool_spec(
    "remove_usual",
    title="Remove Usual",
    description="Take a plain food off the Usuals list, as Remove does in the app: its products come off the food (they stay in the catalog as foods of their own), the usual product and the added-by-hand mark clear, and the restock schedule resets. Pass the plain food's id (from list_usuals or search_food), not a product's. Records the change and the household can undo it for 24 hours; refused while the household has turned off destructive agent changes.",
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
                "food_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                }
            },
            "required": ["food_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "food_id": {"type": "string"},
                "name": {"type": "string"},
                "changed": {"type": "boolean"},
                "products_removed": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                        },
                        "required": ["id", "name"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["food_id", "name", "changed", "products_removed"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "food_id": {
                    "type": "string",
                    "format": "uuid",
                    "pattern": "^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
                }
            },
            "required": ["food_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "food_id": {"type": "string"},
                "name": {"type": "string"},
                "changed": {"type": "boolean"},
                "products_removed": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                        },
                        "required": ["id", "name"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["food_id", "name", "changed", "products_removed"],
            "additionalProperties": False,
        },
    },
)
