"""The ``foods`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens), kept verbatim; the parity list check holds them to the recording.
"""

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from foodable_api.core.js_text import PostgresText
from foodable_api.core.mcp import tool_spec
from foodable_api.core.product_score import NOT_ENOUGH_DATA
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


# What ``upsert_food`` takes: an estimate is a typed number, and so ``manual``.
NutritionSource = Literal["openfoodfacts", "manual", "recipe"]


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


class ServingRow(BaseModel):
    label: str
    amount: float
    unit: Literal["g", "ml"]


class UsualAmountRow(BaseModel):
    amount: float
    unit: str


class EffectiveFoodRow(BaseModel):
    """What a food's numbers and conversion factors are once read through
    (``effective_food``): its usual product's, else the numbers typed on it, else its
    fallback's, else its own columns, and the factors the same way. A food that is
    only a fallback's never names it: ``product`` is the usual product or ``null``."""

    calories: float | None
    protein_g: float | None
    carbs_g: float | None
    fat_g: float | None
    fiber_g: float | None
    sugar_g: float | None
    saturated_fat_g: float | None
    alcohol_g: float | None
    caffeine_mg: float | None
    nutrition_source: str | None
    nutrition_basis: Literal["100g", "100ml"] | None
    grams_per_each: float | None
    grams_per_ml: float | None
    allergens: list[str]
    usual_store_id: str | None
    usual_amount: UsualAmountRow | None
    product: ProductRef | None


class ConceptRef(BaseModel):
    """An entry of OFF's ingredients taxonomy as a person reads it: its id (``en:egg``)
    and its English name, or the id without its language prefix with hyphens as spaces
    where it has none (and for an entry a newer taxonomy no longer has)."""

    id: str
    name: str


class ConceptList(BaseModel):
    """The entries a search names, the closest first, at most 20."""

    concepts: list[ConceptRef]


class ConceptSet(BaseModel):
    """A person's choice of a plain food's ingredient: an entry's id, or ``null`` for
    none. The key is required: a body without it sets and clears nothing."""

    concept: PostgresText | None = Field(max_length=200)


class FoodRow(BaseModel):
    """A catalog row with every column the web's Kitchen pages read: the stored
    food as the TypeScript catalog type has it, field for field (snake_case)."""

    id: str
    household_id: str
    kind: Literal["food", "supply"]
    name: str
    normalized_name: str
    brand: str | None
    default_unit: str
    grams_per_each: float | None
    grams_per_ml: float | None
    serving: ServingRow | None
    nutrition_basis: Literal["100g", "100ml"] | None
    calories: float | None
    protein_g: float | None
    carbs_g: float | None
    fat_g: float | None
    fiber_g: float | None
    sugar_g: float | None
    saturated_fat_g: float | None
    alcohol_g: float | None
    caffeine_mg: float | None
    nutrition_source: str | None
    off_nutrient_levels: dict[str, str] | None
    allergens: list[str]
    off_source_id: str | None
    generic_food_id: str | None
    usual_product_id: str | None
    usual_store_id: str | None
    usual_amount: UsualAmountRow | None
    restock_schedule: str | None
    restock_every_weeks: int | None
    restock_paused: bool
    restock_when_low: bool
    restock_low_level: float | None
    last_restocked_on: str | None
    usual_added_at: str | None
    off_quality: FoodQualityOut | None
    created_by: str | None
    archived_at: str | None
    created_at: str
    updated_at: str
    # The ingredient the food is matched to (its plain food's: only a plain food has
    # one), with its name. Set by the catalog and the ingredient choice, which read
    # the names in one statement; a row sent any other way leaves it ``null``. Its id
    # is in ``Food.concept``, so a row built from a food starts without it.
    concept: ConceptRef | None = None
    # The agent icon: true for a food an agent made, for a viewer who turned Show AI
    # on. The catalog and the pages set it (``food_row``); a row sent any other way
    # leaves it false.
    ai_icon: bool = False
    # Whether an agent made the food. Never sent: only ``ai_icon`` is, and only for a
    # viewer who asked to see it.
    ai_made: bool = Field(default=False, exclude=True)
    # The badge for the viewer's score settings, set by the catalog (``/food-rows``
    # and the views) and the product page: the score 0 to 100 (null for a food with
    # no quality data or too little of it) and its label (``good``, ``middling``,
    # ``poor`` or ``not_enough_data``). An answer that carries a row without scoring
    # it leaves them at these values.
    score: int | None = None
    score_label: str = NOT_ENOUGH_DATA

    @field_validator("concept", mode="before")
    @classmethod
    def _concept_comes_with_its_name(cls, value: object) -> object:
        """A food carries its ingredient's id only, so a row made from one has none
        until the catalog names it (``ConceptRef`` needs the name)."""
        return None if isinstance(value, str) else value

    # The food's numbers and factors as every reader uses them, beside its own
    # columns above (the Edit food sheet shows those): set by the catalog, ``null``
    # on a row sent any other way. ``needs_macros``: the resolved numbers hold fewer
    # than four of calories, protein, carbs and fat (never a supply), so a form knows
    # to ask for them when the food is picked.
    effective: EffectiveFoodRow | None = None
    needs_macros: bool = False
    # The mark itself (``Food.quick_logged``): the food's own numbers are one serving's,
    # whatever it reads now. The Edit food sheet says so for every marked food.
    quick_logged: bool = False
    # The food is marked and its own numbers are the ones in use, so they are one
    # serving's and only "each" scales them (``effective_food``): false under a usual
    # product with numbers, which reads its own per 100 g, and on a row sent without its
    # numbers while a usual is filed (``effective`` is ``null``).
    per_serving: bool = False
    # What the score reads when the numbers come from a fallback. Never sent: a row
    # does not name the fallback.
    fallback_product_id: str | None = Field(default=None, exclude=True)
    fallback_off: dict[str, Any] | None = Field(default=None, exclude=True)


class FoodCatalog(BaseModel):
    """The household's live catalog by name, each food's aliases and the foods that
    carry a barcode: what the Kitchen pages match, group and score on."""

    foods: list[FoodRow]
    aliases: dict[str, list[str]]
    barcoded_food_ids: list[str]
    # The foods asked for by id (``also``) that are not live: an archived food a
    # grocery line or a fridge item still names, and that food's usual product.
    extra: list[FoodRow]


class ScoreChoiceOut(BaseModel):
    """A stored score choice: a preset, with its weights when it is ``custom``."""

    preset: str
    weights: dict[str, float] | None


class ScoreSettingsOut(BaseModel):
    """The viewer's product-score settings: their own choice (``null`` when they
    follow the household), the household's default, the weights and preset those
    resolve to, and their two switches."""

    member: ScoreChoiceOut | None
    household_default: ScoreChoiceOut | None
    weights: dict[str, float]
    preset: str
    warn_traces: bool
    compare_goals: bool


class ScoreChoiceIn(BaseModel):
    """A score choice to save: a preset, or ``custom`` with a whole-number weight
    from 0 to 100 for every part (at least one above 0)."""

    preset: str
    weights: dict[str, float] | None = None


class ScoreSettingsUpdate(BaseModel):
    """The viewer's settings to change: only the fields sent change. ``choice``
    null means follow the household's default."""

    choice: ScoreChoiceIn | None = None
    warn_traces: bool | None = None
    compare_goals: bool | None = None


class HouseholdScoreDefaultUpdate(BaseModel):
    """The household's default choice; null clears it (Balanced applies)."""

    choice: ScoreChoiceIn | None


class FoodDetailOut(FoodOut):
    """One catalog food as the product page reads it (``get_food``'s payload)."""

    products: list[FoodProductOut]
    effective: EffectiveNutritionOut
    quality: FoodQualityOut | None
    notices: list[dict[str, Any]]
    # The viewer's badge for the food: 0 to 100 or null, and its label.
    score: int | None
    score_label: str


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


class MacrosIn(BaseModel):
    """The four macros for a food a write names that has none, as the sheet posts
    them (text), per 100 g, per 100 ml or per a serving in g or ml. A write that sends
    them saves them on a food that is short, and ignores them on one that is not; it
    needs ``food.edit`` as well as the write's own permission."""

    basis: str
    serving_amount: str | None = None
    serving_unit: str | None = None
    calories: str | None = None
    protein_g: str | None = None
    carbs_g: str | None = None
    fat_g: str | None = None


class UsualProductSet(BaseModel):
    """The product to make the food's usual; ``null`` clears it. An id that is not
    a uuid is refused here (422), never sent to Postgres. The Usuals edit sheet
    sends the usual store, amount and "Add when it runs low" with it, saved in
    the same transaction; a key left out keeps its value, ``null`` clears it."""

    product_id: UUID | None
    usual_store_id: str | None = None
    usual_amount: UsualAmountIn | None = None
    restock_when_low: bool | None = None
    # The sheet's weights on the plain food (recipes read them for cups, spoons
    # and counts); ``null`` clears one.
    grams_per_ml: float | None = None
    grams_per_each: float | None = None
    # The product's four macros when it has none, saved on it before it is made the
    # usual (it needs ``food.edit`` as well).
    macros: MacrosIn | None = None


class RestockScheduleSet(BaseModel):
    """The Restock sheet's whole form: the schedule (blank for none), its weeks,
    paused and the low level (blank for the default), as typed."""

    restock_schedule: str | None = None
    restock_every_weeks: str | None = None
    restock_paused: bool = False
    restock_low_level: str | None = None


class FoodEdit(BaseModel):
    """Settings > Saved's edit: a key left out keeps its value. ``aliases`` replaces
    the food's aliases; ``generic_food_id`` files it under a food (``null`` takes it
    out); ``usual_product_id`` sets its usual (``null`` clears it)."""

    name: str | None = None
    brand: str | None = None
    default_unit: str | None = None
    grams_per_each: float | None = None
    grams_per_ml: float | None = None
    calories: float | None = None
    protein_g: float | None = None
    carbs_g: float | None = None
    fat_g: float | None = None
    fiber_g: float | None = None
    sugar_g: float | None = None
    alcohol_g: float | None = None
    caffeine_mg: float | None = None
    allergens: list[str] | None = Field(default=None, max_length=20)
    aliases: list[str] | None = Field(default=None, max_length=50)
    archived: bool | None = None
    usual_store_id: str | None = None
    usual_amount: UsualAmountIn | None = None
    generic_food_id: str | None = None
    usual_product_id: str | None = None


class FoodMergeCreate(BaseModel):
    """Merge ``drop_id`` into ``keep_id``: its barcodes, aliases, references and
    products move over and it is archived."""

    keep_id: str
    drop_id: str


class ProductNew(BaseModel):
    """A product typed by hand: its name, brand, weights and nutrition per 100 g."""

    name: str
    brand: str | None = None
    grams_per_each: float | None = None
    grams_per_ml: float | None = None
    calories: float | None = None
    protein_g: float | None = None
    carbs_g: float | None = None
    fat_g: float | None = None
    fiber_g: float | None = None
    sugar_g: float | None = None
    alcohol_g: float | None = None
    caffeine_mg: float | None = None
    allergens: list[str] = Field(default_factory=list, max_length=20)


class ProductAdd(BaseModel):
    """One of: a catalog food to file as a product, a barcode (the household's
    product, or Open Food Facts' hit made one), or a product typed by hand."""

    product_id: UUID | None = None
    barcode: str | None = None
    new_product: ProductNew | None = None
    # The picked or scanned product's four macros when it has none.
    macros: MacrosIn | None = None


class ProductAdded(BaseModel):
    product_id: str
    made_usual: bool


class ScanCreate(BaseModel):
    barcode: str
    # The scanned product's four macros when it has none.
    macros: MacrosIn | None = None


class UsualScan(BaseModel):
    """What a scanned code is: ``invalid``; a ``miss`` (``lookup_failed`` when the
    product database could not be read); or ``found``, the product row the
    household has for it now."""

    kind: Literal["invalid", "miss", "found"]
    code: str
    product_id: str | None
    lookup_failed: bool


class UsualFromProduct(BaseModel):
    """A product made a usual: under ``food_id``, or a food named
    ``new_food_name`` (found or made; ``new_food`` says the sheet asked for a new
    one), or the food it is filed under. The store and amount are optional; a key
    left out keeps what the usual has."""

    product_id: UUID
    food_id: UUID | None = None
    new_food_name: str | None = None
    new_food: bool = False
    usual_store_id: str | None = None
    usual_amount: UsualAmountIn | None = None
    # The product's four macros when it has none.
    macros: MacrosIn | None = None


class UsualByHand(BaseModel):
    """A usual typed by hand: the macros as the sheet posts them (text), per 100 g,
    per 100 ml or per a serving in g or ml."""

    name: str
    basis: str
    serving_amount: str | None = None
    serving_unit: str | None = None
    calories: str | None = None
    protein_g: str | None = None
    carbs_g: str | None = None
    fat_g: str | None = None
    barcode: str | None = None
    usual_store_id: str | None = None
    usual_amount: UsualAmountIn | None = None


class UsualAdd(BaseModel):
    """One of the two ways in."""

    from_product: UsualFromProduct | None = None
    by_hand: UsualByHand | None = None


class UsualAdded(BaseModel):
    food_id: str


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


# ---- the web's product page, barcode pages, Possible duplicates, Saved bulk


class ProductPageCheck(MemberCheck):
    """A member's check in the product page's words (``short_reason``: empty when
    there is nothing to say)."""

    short_reason: str


class ProductPageScore(ProductScoreOut):
    checks: list[ProductPageCheck]  # pyright: ignore[reportIncompatibleVariableOverride]


class ProductPageOut(BaseModel):
    """One live food as its product page reads it: the row, the plain food it is
    filed under (for "on your list"), its barcodes, and the score section (null when
    there is too little to score)."""

    food: FoodRow
    plain: FoodRow | None
    barcodes: list[str]
    score: ProductPageScore | None


class BarcodeOpen(BaseModel):
    barcode: str


class BarcodeOpened(BaseModel):
    """``food``: open ``food_id``. ``unknown``: Open Food Facts has no such product.
    ``lookup_failed``: the lookup failed, in ``error``'s words. ``barcode`` is the
    code as its digits."""

    outcome: Literal["food", "unknown", "lookup_failed"]
    barcode: str
    food_id: str | None
    error: str | None


class BarcodeFoodAdd(BaseModel):
    """A barcode Open Food Facts does not know, filed under a food named by hand."""

    barcode: str
    name: str


class BarcodeFoodAdded(BaseModel):
    food_id: str
    barcode: str


class BarcodeResolve(BaseModel):
    """A barcode to log or stock: the household's food for it, else the food its
    Open Food Facts product makes."""

    barcode: str


class BarcodeResolved(BaseModel):
    food_id: str


class DuplicatePairOut(BaseModel):
    subject: FoodRow
    related: FoodRow
    rule: Literal["same_words", "contains_words"]


class PossibleDuplicates(BaseModel):
    """The pairs nobody kept separate, and how many rows use each food."""

    pairs: list[DuplicatePairOut]
    ref_counts: dict[str, int]


class FoodPairMergeCreate(BaseModel):
    """Merge one pair from Possible duplicates: ``picks`` names, for each field the
    two disagree on, the food whose value stays (the kept one's when absent)."""

    keep_id: UUID
    drop_id: UUID
    picks: dict[str, str] = Field(default_factory=dict[str, str])


class SavedBulkArchive(BaseModel):
    """``recipe_ids`` deletes those recipes in the same batch (the recipes half of
    Saved foods & recipes); without it the foods alone are archived."""

    food_ids: list[str] = []
    recipe_ids: list[str] | None = None


class BulkDone(BaseModel):
    """``already``: nothing was left to do, so nothing was written."""

    status: Literal["applied", "already"]
    count: int


# ---- the recorded tool specs


SEARCH_FOOD_SPEC = tool_spec(
    "search_food",
    title="Search Food",
    description="Search the household food catalog first, then Open Food Facts. Household hits include food_id; household products are marked with the plain food they belong to. Prefer passing food_id to fridge, grocery, and recipe add tools. Do not use this to search logged meals — that is search_meals.",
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
                "score": {
                    "type": ["integer", "null"],
                    "minimum": 0,
                    "maximum": 100,
                },
                "score_label": {"type": "string"},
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
                "score",
                "score_label",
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
                "score": {
                    "type": ["integer", "null"],
                    "minimum": 0,
                    "maximum": 100,
                },
                "score_label": {"type": "string"},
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
                "score",
                "score_label",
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
                            "enum": ["openfoodfacts", "manual", "recipe"],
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
                            "enum": ["openfoodfacts", "manual", "recipe"],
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
    description="Set which product the household usually buys for a plain food, or pass product_food_id null to clear it. Optional store_id, amount, and unit are saved on that product (or on the plain food when product_food_id is null). Recipes, grocery lines and meals from today on read the plain food's nutrition and unit factors through its usual product; earlier meals never change. Links the product to the food first if it is standalone. Never pick a brand for the household on your own: ask, then call this.",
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
    description="Look up a packaged product's label nutrition by barcode via Open Food Facts. The figures are label data transcribed by the OFF community: better than estimating, but unverified and possibly wrong, stale or missing. Pass the barcode digits (EAN/UPC, 8\u201314 digits). The user can type them, or you can read the digits printed under the barcode from a photo of the package. Returns the product name, serving, and macros, which you can then pass to log_meal scaled to the amount eaten. When Open Food Facts has computed them, it also returns the Nutri-Score (A\u2013E, a nutritional-quality grade) and NOVA group (1\u20134, how processed the product is) — pass these along if the user asks about the product's quality; they're omitted, not \"n/a\", when OFF hasn't computed one. If no product is found, fall back to web search or estimation. When the product is not in the household catalog yet, add it with upsert_food passing barcode (and generic_food_id to file it under a plain food), with nutrition per 100 g. Two gaps to close yourself before logging: a fiber or sugar figure shown as n/a is missing data rather than a zero, so estimate it and pass it anyway; and Open Food Facts carries no caffeine at all, so for a coffee, tea, cola, energy drink or other caffeinated product get caffeine_mg from the label or a web search.",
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
