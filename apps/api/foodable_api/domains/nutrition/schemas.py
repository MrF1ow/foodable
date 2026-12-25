"""The ``nutrition`` contract: tool arguments, the recorded tool specs, the REST
shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens), kept verbatim; the parity list check holds them to the recording.
"""

from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from foodable_api.core.js_text import PostgresText
from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import NutritionWriteArgs, PersonArgs, ToolArgs
from foodable_api.core.zod import Boolean, CoerceNumber, ZodString, optional_coerce
from foodable_api.domains.foods.schemas import MacrosIn

MealType = Literal["breakfast", "lunch", "dinner", "snack"]
MAX_CALORIES = 20_000
MAX_MACRO_G = 5_000
MAX_ALCOHOL_G = 500
MAX_CAFFEINE_MG = 5_000

type Calories = Annotated[float, CoerceNumber(ge=0, le=MAX_CALORIES)]
type MacroG = Annotated[float, CoerceNumber(ge=0, le=MAX_MACRO_G)]
type AlcoholG = Annotated[float, CoerceNumber(ge=0, le=MAX_ALCOHOL_G)]
type CaffeineMg = Annotated[float, CoerceNumber(ge=0, le=MAX_CAFFEINE_MG)]
type Number = Annotated[float, CoerceNumber()]
type Positive = Annotated[float, CoerceNumber(gt=0)]
type Portions = Annotated[float, CoerceNumber(gt=0, le=999)]
"""A recipe item's portions: positive, and at most 999 (a recipe log's cap)."""


def widget_meta(key: str) -> dict[str, Any]:
    """``uiMetaForKey``: the ``_meta`` a person with widgets on is sent."""
    uri = f"ui://widget/v2/{key}.html"
    return {"ui": {"resourceUri": uri}, "openai/outputTemplate": uri}


# ---- tool arguments


class MealItemArg(ToolArgs):
    food_id: str | None = None
    recipe_id: str | None = None
    name: str | None = None
    amount: Positive | None = None
    unit: str | None = None
    portions: Portions | None = None
    new_food: Boolean | None = None


class NutrientArgs(NutritionWriteArgs):
    """A write whose nutrition fields a JSON ``null`` reads as 0 (``z.coerce``):
    ``null_nutrients`` is which of them came as ``null``, so that a rule that counts a
    field as sent when it is present and not ``null`` can tell a ``null`` from a 0.
    Read as the arguments are validated (a tool's ``model_validate``), so a model
    validator is not what holds it."""

    _null_nutrients: frozenset[str] = frozenset()

    @classmethod
    def model_validate(cls, obj: Any, **kwargs: Any) -> Self:
        args = super().model_validate(obj, **kwargs)
        if isinstance(obj, dict):
            given: dict[str, Any] = obj  # pyright: ignore[reportUnknownVariableType]
            args._null_nutrients = frozenset(  # pyright: ignore[reportPrivateUsage]
                name
                for name, field in cls.model_fields.items()
                if given.get(name, 0) is None and optional_coerce(field.annotation)
            )
        return args

    @property
    def null_nutrients(self) -> frozenset[str]:
        """The nutrition fields sent as ``null`` (each reads as 0 in its field)."""
        return self._null_nutrients


class LogMealArgs(NutrientArgs):
    meal_type: MealType
    description: str
    calories: Calories | None = None
    protein_g: MacroG | None = None
    carbs_g: MacroG | None = None
    fat_g: MacroG | None = None
    fiber_g: MacroG | None = None
    sugar_g: MacroG | None = None
    alcohol_g: AlcoholG | None = None
    caffeine_mg: CaffeineMg | None = None
    logged_at: str | None = None
    through: str | None = None
    notes: str | None = None
    idempotency_key: Annotated[str, ZodString(min=1, max=255)] | None = None
    items: list[MealItemArg] | None = None
    on_similar: Literal["ask", "create"] | None = None


class UpdateMealArgs(NutrientArgs):
    id: str
    description: str | None = None
    meal_type: MealType | None = None
    calories: Calories | None = None
    protein_g: MacroG | None = None
    carbs_g: MacroG | None = None
    fat_g: MacroG | None = None
    fiber_g: MacroG | None = None
    sugar_g: MacroG | None = None
    alcohol_g: AlcoholG | None = None
    caffeine_mg: CaffeineMg | None = None
    logged_at: str | None = None
    notes: str | None = None
    items: list[MealItemArg] | None = None


class DeleteMealArgs(NutritionWriteArgs):
    id: str
    scope: Literal["one", "following"] | None = None


class StartMealImportArgs(PersonArgs):
    pass


class ExportAllDataArgs(PersonArgs):
    pass


class ImportRowArg(ToolArgs):
    source_line: Number
    description: str | None = None
    logged_at: str | None = None
    timezone: str | None = None
    meal_type: str | None = None
    calories: Number | None = None
    protein_g: Number | None = None
    carbs_g: Number | None = None
    fat_g: Number | None = None
    fiber_g: Number | None = None
    sugar_g: Number | None = None
    alcohol_g: Number | None = None
    caffeine_mg: Number | None = None
    notes: str | None = None
    client_row_id: str | None = None
    source_id: str | None = None


class BulkImportMealsArgs(NutritionWriteArgs):
    meals: list[ImportRowArg]
    expected_row_count: Number
    expected_total_kcal: Number | None = None
    dry_run: Boolean = False
    on_error: Literal["continue", "abort"] = "continue"
    rows_skipped: Number = 0
    unmapped_columns: list[str] = Field(default=[])  # pydantic copies it per call
    source_app: str | None = None


class GetMealsArgs(PersonArgs):
    date: str | None = None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None


class SearchMealsArgs(PersonArgs):
    queries: list[Annotated[str, ZodString(min=1)]] = Field(min_length=1, max_length=5)
    days: Annotated[int, CoerceNumber(int=True, ge=1, le=3650)] | None = None
    limit: Annotated[int, CoerceNumber(int=True, ge=1, le=100)] | None = None


class GetNutritionSummaryArgs(PersonArgs):
    start_date: str
    end_date: str


class GetTrendsArgs(PersonArgs):
    days: Annotated[int, CoerceNumber(int=True, ge=2, le=365)] | None = None
    end_date: str | None = None


class GetMealPatternsArgs(PersonArgs):
    days: Annotated[int, CoerceNumber(int=True, ge=7, le=365)] | None = None
    end_date: str | None = None


class GetWeightTrendsArgs(GetTrendsArgs):
    pass


# ---- REST


class MealItemOut(BaseModel):
    id: str
    food_id: str | None
    recipe_id: str | None
    label: str
    amount: float | None
    unit: str | None
    grams: float | None
    portions: float | None
    calories: float | None
    protein_g: float | None
    carbs_g: float | None
    fat_g: float | None
    fiber_g: float | None
    sugar_g: float | None
    alcohol_g: float | None
    caffeine_mg: float | None
    sort_order: int
    typed_totals: bool = Field(
        default=False,
        description=(
            "True when the item's figures were typed by a person (a quick log) "
            "and are not its food's: the item keeps them, and the food's own "
            "numbers are not what it was logged with."
        ),
    )


class MealOut(BaseModel):
    """A logged meal: its totals are the null-aware sum of its items when it has
    any (null is unknown, never zero), else what was logged."""

    id: str
    user_id: str
    logged_at: str
    meal_type: MealType | None
    description: str
    calories: int | None
    protein_g: float | None
    carbs_g: float | None
    fat_g: float | None
    fiber_g: float | None
    sugar_g: float | None
    alcohol_g: float | None
    caffeine_mg: float | None
    servings: float | None
    notes: str | None
    idempotency_key: str | None
    log_batch_id: str | None = Field(
        default=None,
        description=(
            "Set when the meal was written as one day of a range (a log with a "
            "Through day); the range's meals share it. An edit never changes it."
        ),
    )
    later_in_batch: int = Field(
        default=0,
        description=(
            "How many other meals of this person's in the same batch a "
            "scope=following delete takes with this one: those on or after "
            "this meal's local day (0 for a meal with no batch). Filled by the "
            "reads that show a day or a range, 0 elsewhere."
        ),
    )
    items: list[MealItemOut] = Field(default_factory=list[MealItemOut])


class MealList(BaseModel):
    """A person's meals over local days ``start`` to ``end`` (inclusive), oldest
    first."""

    start: str
    end: str
    meals: list[MealOut]


class MealItemIn(BaseModel):
    food_id: PostgresText | None = None
    recipe_id: PostgresText | None = None
    name: PostgresText | None = None
    amount: Annotated[float, CoerceNumber(gt=0)] | None = None
    unit: PostgresText | None = None
    portions: Portions | None = None
    new_food: bool | None = None
    # The four macros for this item's food when it has none; needs ``food.edit`` too.
    macros: MacrosIn | None = None


class MealCreate(BaseModel):
    """A meal to log: free text with its figures, or ``items`` (foods and recipe
    portions) whose snapshot totals replace any figures sent. A meal of items may
    leave out its description: it is then written from the items ("2 each Eggs").
    While ``strict-macros`` is on, totals sent with items are refused
    (``meal_totals_from_items``)."""

    meal_type: MealType
    description: PostgresText | None = Field(default=None, min_length=1)
    calories: Calories | None = None
    protein_g: MacroG | None = None
    carbs_g: MacroG | None = None
    fat_g: MacroG | None = None
    fiber_g: MacroG | None = None
    sugar_g: MacroG | None = None
    alcohol_g: AlcoholG | None = None
    caffeine_mg: CaffeineMg | None = None
    logged_at: PostgresText | None = None
    through: PostgresText | None = Field(
        default=None,
        description=(
            "YYYY-MM-DD: write one copy of the meal on every day from its day "
            "through this day (at most 62 days, both ends included), all sharing "
            "one log_batch_id. With no logged_at the range starts today. A "
            "range stores its key as <idempotency_key>:<day> on each copy."
        ),
    )
    notes: PostgresText | None = None
    idempotency_key: PostgresText | None = Field(
        default=None, min_length=1, max_length=255
    )
    items: list[MealItemIn] | None = None
    recipe_version: Literal["viewer", "base"] = Field(
        default="viewer",
        description=(
            "Whose version of a recipe item to log: the signed-in person's own "
            "(``viewer``, the default) or the household's base recipe (``base``, "
            "what the web's log sheet logs)."
        ),
    )

    @model_validator(mode="after")
    def _described(self) -> MealCreate:
        if self.description is None and not self.items:
            raise ValueError("Give a description, or items to describe the meal.")
        return self


class MealUpdate(BaseModel):
    """The meal's fields to change: a field left out is kept, ``null`` clears one
    that may be unknown (a nutrient, the notes). A meal always keeps a description
    and a meal type, so neither may be ``null``. While ``strict-macros`` is on a
    meal's totals are the sum of its items: a nutrient sent with a value (zero
    included) is refused (``meal_totals_from_items``), whether or not ``items``
    come with it, and ``null`` leaves it as it is. A meal with no items is locked
    (``meal_locked``) and an item meal keeps at least one item
    (``meal_needs_item``)."""

    description: PostgresText | SkipJsonSchema[None] = Field(default=None, min_length=1)
    meal_type: MealType | SkipJsonSchema[None] = None
    calories: Calories | None = None
    protein_g: MacroG | None = None
    carbs_g: MacroG | None = None
    fat_g: MacroG | None = None
    fiber_g: MacroG | None = None
    sugar_g: MacroG | None = None
    alcohol_g: AlcoholG | None = None
    caffeine_mg: CaffeineMg | None = None
    logged_at: PostgresText | None = None
    notes: PostgresText | None = None
    items: list[MealItemIn] | None = None

    @field_validator("description", "meal_type", mode="before")
    @classmethod
    def _kept(cls, value: object) -> object:
        if value is None:
            raise ValueError("may be left out but not null")
        return value


class MealWritten(BaseModel):
    """The meal as saved; ``deduplicated`` when an idempotent retry found it, and
    ``warnings`` for figures that were ignored or are unknown. A range (``through``)
    answers its earliest day's meal as ``meal``, every meal's id in date order as
    ``meal_ids`` and the batch they share as ``log_batch_id`` (null for one day)."""

    meal: MealOut
    deduplicated: bool
    warnings: list[str]
    meal_ids: list[str]
    log_batch_id: str | None


class MealsDeleted(BaseModel):
    """A ``scope=following`` delete: how many meals went, and their ids in date
    order."""

    deleted: int
    meal_ids: list[str]


class DayTotals(BaseModel):
    date: str
    meal_count: int
    calories: float
    protein_g: float
    carbs_g: float
    fat_g: float
    fiber_g: float | None
    sugar_g: float | None
    alcohol_g: float | None
    caffeine_mg: float | None


class NutritionSummary(BaseModel):
    """Per-day totals over local days ``start`` to ``end`` (days with a log only);
    a nutrient no meal of the day recorded is null, not zero."""

    start: str
    end: str
    days: list[DayTotals]


class ExportCounts(BaseModel):
    """Rows in each of the archive's counted files."""

    meals: int
    water: int
    weight: int
    meal_items: int
    goal_days: int


class ExportCreated(BaseModel):
    """Settings > Export: the archive built and its signed link, valid 60 minutes.
    ``download_path`` and ``url`` are null when the person has nothing at all to
    export (no log, no goals, no profile row): the web says "Nothing to export yet."
    and no archive is written."""

    counts: ExportCounts
    goals: bool
    profile: bool
    download_path: str | None
    url: str | None


# ---- the recorded tool specs


LOG_MEAL_SPEC = tool_spec(
    "log_meal",
    title="Log Meal",
    description="Log a meal entry with nutritional information. If the user doesn't specify the quantity or portion size, ask how much they ate before estimating calories and macros. When the user gives a barcode (typed, or read from a package photo), call lookup_barcode first, then scale its label data to the amount eaten. Fall back to web search or estimation only when no product is found, and use web search for branded products without a barcode. When logging from a photo of a plated or prepared meal (no package/barcode): first identify each dish, then establish whether it is a restaurant/takeout meal or homemade before anything else. If it is from a restaurant, ask which restaurant and where, then search the web for its menu — chains publish per-item nutrition, independent places list ingredients that reveal the butter, cream and oil the photo hides; if you cannot find the menu or tell which dish it is, say so and ask rather than guess. Either way, estimate portions in household measures the user can eyeball (a glass of, a handful of, a tablespoon of — NOT grams; for restaurant servings ask how much of it they actually ate), call search_meals to see how similar meals were logged and surface ingredients invisible in the photo, then interview the user across multiple turns — one question per message, covering which variation each dish is, how much they ate, and photo-invisible ingredients (oil, sugar, sauce, what a drink was made with) — until nothing is left open. Do NOT call this tool after a single question-and-answer round: only once every open question is resolved and the user has approved a full summary of the meal (or said to stop asking and just log it). Write the confirmed household-measure portions into the description itself (e.g. 'Oatmeal (1 glass raw oats, 2 glasses milk) with banana') so future searches are self-describing, and for a restaurant meal name the venue and city too (e.g. 'Pad thai with chicken (1 plate, finished) at Thai Basil, Podil, Kyiv').\n\nWith items the foods supply the numbers: send no totals. On a meal without items, fiber, sugar and caffeine are only worth tracking if they are actually filled in.\n- fiber_g and sugar_g: send them on EVERY such meal, as you send protein, carbs and fat. Work in this order: a nutrition label, a barcode lookup, or a chain's published per-item nutrition; then a web search for that product or dish; then your own estimate from the ingredients and the portion. A 0 is the right answer wherever 0 is true (a steak, eggs, oil, black coffee) — what is wrong is omitting the field, because a missing value is not a zero: it records \"nobody measured this\" and drops the whole day out of the user's fiber and sugar averages, goal lines and charts.\n- caffeine_mg: decide it deliberately on every such entry instead of defaulting to silence, but only send a number when the item really is a caffeine source — coffee of any kind (decaf included, about 2-5 mg), tea, matcha, yerba mate, cola and many other soft drinks, energy drinks, pre-workout, chocolate and cocoa, coffee ice cream, caffeine tablets. If it is one, get the figure from the label or the chain's nutrition, or search the web for the branded drink, or fall back to the typical amounts in the field description. If the item is plainly not a caffeine source, OMIT the field rather than sending 0 — an explicit 0 means \"measured, and it was none\", which turns on a caffeine row for a user who never consumes any.\nWithout items, putting '180 mg caffeine' or '6 g fiber' in notes or in the description instead of in the field leaves it out of every total, goal and chart.\nFor items from the household catalog, pass the plain food (\"eggs\", or its food_id) rather than a brand, so the household's usual product supplies the nutrition.",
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
                "description": {"type": "string", "description": "What was eaten"},
                "meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                    "description": "Type of meal (breakfast, lunch, dinner, or snack). Always ask the user if not provided.",
                },
                "calories": {
                    "description": "Total calories",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 20000,
                },
                "protein_g": {
                    "description": "Protein in grams",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "carbs_g": {
                    "description": "Carbohydrates in grams",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "fat_g": {
                    "description": "Fat in grams",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "fiber_g": {
                    "description": "Dietary fiber in grams, for a meal logged without items (with items the foods supply it: send no totals). Send it on every such meal, estimating rather than omitting it: a missing value is not a zero. Prefer a label or a barcode lookup, then a web search, then these anchors per 100 g: cooked lentils or beans 5-8 g, dry rolled oats 10 g, wholemeal bread 7 g, white bread 2.7 g, cooked wholewheat pasta 4 g (white 2 g), cooked brown rice 1.8 g (white 0.4 g), potato with skin 2 g, most vegetables 2-3 g, apple or pear with skin 2.4-3 g, banana 2.6 g, berries 5-7 g, almonds 12 g, chia 34 g. Meat, fish, eggs, dairy, oil and sugar contain none: send 0 there, do not omit the field.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "sugar_g": {
                    "description": "TOTAL sugars in grams — including sugar naturally present in fruit, milk and juice, not just added sugar. Report the whole figure a nutrition label or database gives for 'Sugars'; do not try to separate out added sugar. On a meal logged without items (with items the foods supply it: send no totals), send this on every such meal, estimating rather than omitting it: a missing value is not a zero and drops the whole day out of the sugar average and limit. Anchors per 100 g when you have nothing better: milk 5 g, plain yogurt 4.7 g, fruit yogurt 12 g, apple 10 g, banana 12 g, orange 9 g, berries 5-10 g, dried dates 63 g, cola 10.6 g, orange juice 8.4 g, ketchup 22 g, milk chocolate 52 g, bread 3-5 g. Meat, fish, eggs, cheese, oil, rice, pasta and most vegetables are ~0: send 0 there, do not omit the field.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "alcohol_g": {
                    "description": "Grams of pure ethanol — NOT the volume of the drink and NOT its ABV. Do not estimate this: compute it from the volume and strength, which the user can read off the bottle or the menu. grams = millilitres x (ABV% / 100) x 0.789. Worked examples: a 330 ml 5% beer = 330 x 0.05 x 0.789 = 13 g; a 150 ml glass of 13% wine = 15.4 g; a 44 ml (1.5 oz) shot of 40% spirit = 13.9 g. For US measures, 1 fl oz = 29.6 ml. Ask for the pour size and the ABV rather than guessing, and omit the field entirely for a non-alcoholic meal.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 500,
                },
                "caffeine_mg": {
                    "description": "Caffeine in MILLIGRAMS (mg) — this field is the one that is not in grams, and a value under 1 almost certainly means grams were sent by mistake. Typical amounts: a 240 ml brewed coffee 95 mg, a single espresso 63 mg, instant coffee 62 mg, black tea 47 mg, green tea 28 mg, a 355 ml cola 34 mg, a 250 ml energy drink 80 mg, decaf 2 mg. Scale them to what was actually drunk (a double espresso is 126 mg), and for a branded drink prefer the figure on the label or the chain's published nutrition. Caffeine adds no calories, so it never changes the kcal figure. Unlike fiber_g and sugar_g, this field is conditional, so on a meal logged without items (with items the foods supply it: send no totals) decide it on every entry rather than skipping it by default: if the item is a caffeine source at all — coffee including decaf, tea, matcha, yerba mate, cola and other soft drinks, energy drinks, pre-workout, chocolate and cocoa, coffee ice cream, caffeine tablets — send a figure, searching the web for a branded drink whose label you do not know and falling back to the amounts above. Omit the field for anything that is not a caffeine source rather than sending 0 — a 0 records 'measured, and it was none', and one on a sandwich puts a caffeine row on the dashboard of a user who never drinks any.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "logged_at": {
                    "description": 'When this actually happened (defaults to now). Accepts a full ISO 8601 timestamp with an offset or Z ("2026-01-05T08:30:00+02:00"), an offset-less local time ("2026-01-05T08:30"), or a bare date ("2026-01-05", anchored at local noon). Offset-less values are resolved in the user\'s saved timezone, so pass the local time exactly as the user gives it and do NOT convert it to UTC yourself. Do NOT ask the user what time it is. If you don\'t know the current date or time, omit this field entirely and the server stamps the entry with the current time. Only supply it for an entry that happened at some other moment, and call get_current_time if you need the user\'s local clock to work that moment out. A meal may be logged on any past day and on any day up to a year ahead (to pre-log it).',
                    "type": "string",
                },
                "through": {
                    "description": 'Log the same meal on every day from the logged_at day through this day (YYYY-MM-DD, both ends included, at most 62 days): one meal per day at the same local time, all sharing one batch that "Delete this and later" removes together. Use it to pre-log a meal for several days, such as the same breakfast every morning for a month. Omit it for a single meal. With no logged_at the range starts today.',
                    "type": "string",
                },
                "notes": {"description": "Additional notes", "type": "string"},
                "idempotency_key": {
                    "description": "Optional stable key for safe retries. You normally don't need to set this: when omitted, the server derives a stable key from the meal content (including logged_at), so replaying the identical call returns the original meal instead of duplicating it. Pass a UUID only to force-override that behavior. Do NOT reuse a key for genuinely different meals.",
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 255,
                },
                "items": {
                    "description": "Foods and recipe portions that make up this meal. Calories and macros come from catalog snapshots; totals sent with items are ignored with a warning, or refused if macros are required. To log typed totals, omit items and send calories, protein_g, carbs_g and fat_g: one serving of a food of that name is logged, made if new. With fewer it logs only the totals, or is refused if macros are required.",
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {
                                "description": "Household catalog food id. Preferred when known.",
                                "type": "string",
                            },
                            "recipe_id": {
                                "description": "Recipe to log as a portion of this meal.",
                                "type": "string",
                            },
                            "name": {
                                "description": "Food name when you do not have a food_id. Resolved through the household catalog (find-or-create).",
                                "type": "string",
                            },
                            "amount": {
                                "description": "Amount eaten.",
                                "type": "number",
                                "exclusiveMinimum": 0,
                            },
                            "unit": {
                                "description": "Unit for amount (g, each, cup, ml, …).",
                                "type": "string",
                            },
                            "portions": {
                                "description": "Recipe portions. Used when recipe_id is set.",
                                "type": "number",
                                "exclusiveMinimum": 0,
                            },
                            "new_food": {
                                "description": "true after the person confirmed this is a new food, not one of the similar_foods candidates. Creates it without asking again.",
                                "type": "boolean",
                            },
                        },
                    },
                },
                "on_similar": {
                    "description": 'What to do when a new name is probably an existing food. "ask" (default) writes nothing and returns status "similar_foods" with the candidates so you can ask the person. "create" creates the new food anyway; use it only in unattended or scheduled runs, where the pair then shows up under Possible duplicates.',
                    "type": "string",
                    "enum": ["ask", "create"],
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
            "required": ["description", "meal_type", "user_id"],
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
                "description": {"type": "string", "description": "What was eaten"},
                "meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                    "description": "Type of meal (breakfast, lunch, dinner, or snack). Always ask the user if not provided.",
                },
                "calories": {
                    "description": "Total calories",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 20000,
                },
                "protein_g": {
                    "description": "Protein in grams",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "carbs_g": {
                    "description": "Carbohydrates in grams",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "fat_g": {
                    "description": "Fat in grams",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "fiber_g": {
                    "description": "Dietary fiber in grams, for a meal logged without items (with items the foods supply it: send no totals). Send it on every such meal, estimating rather than omitting it: a missing value is not a zero. Prefer a label or a barcode lookup, then a web search, then these anchors per 100 g: cooked lentils or beans 5-8 g, dry rolled oats 10 g, wholemeal bread 7 g, white bread 2.7 g, cooked wholewheat pasta 4 g (white 2 g), cooked brown rice 1.8 g (white 0.4 g), potato with skin 2 g, most vegetables 2-3 g, apple or pear with skin 2.4-3 g, banana 2.6 g, berries 5-7 g, almonds 12 g, chia 34 g. Meat, fish, eggs, dairy, oil and sugar contain none: send 0 there, do not omit the field.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "sugar_g": {
                    "description": "TOTAL sugars in grams — including sugar naturally present in fruit, milk and juice, not just added sugar. Report the whole figure a nutrition label or database gives for 'Sugars'; do not try to separate out added sugar. On a meal logged without items (with items the foods supply it: send no totals), send this on every such meal, estimating rather than omitting it: a missing value is not a zero and drops the whole day out of the sugar average and limit. Anchors per 100 g when you have nothing better: milk 5 g, plain yogurt 4.7 g, fruit yogurt 12 g, apple 10 g, banana 12 g, orange 9 g, berries 5-10 g, dried dates 63 g, cola 10.6 g, orange juice 8.4 g, ketchup 22 g, milk chocolate 52 g, bread 3-5 g. Meat, fish, eggs, cheese, oil, rice, pasta and most vegetables are ~0: send 0 there, do not omit the field.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "alcohol_g": {
                    "description": "Grams of pure ethanol — NOT the volume of the drink and NOT its ABV. Do not estimate this: compute it from the volume and strength, which the user can read off the bottle or the menu. grams = millilitres x (ABV% / 100) x 0.789. Worked examples: a 330 ml 5% beer = 330 x 0.05 x 0.789 = 13 g; a 150 ml glass of 13% wine = 15.4 g; a 44 ml (1.5 oz) shot of 40% spirit = 13.9 g. For US measures, 1 fl oz = 29.6 ml. Ask for the pour size and the ABV rather than guessing, and omit the field entirely for a non-alcoholic meal.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 500,
                },
                "caffeine_mg": {
                    "description": "Caffeine in MILLIGRAMS (mg) — this field is the one that is not in grams, and a value under 1 almost certainly means grams were sent by mistake. Typical amounts: a 240 ml brewed coffee 95 mg, a single espresso 63 mg, instant coffee 62 mg, black tea 47 mg, green tea 28 mg, a 355 ml cola 34 mg, a 250 ml energy drink 80 mg, decaf 2 mg. Scale them to what was actually drunk (a double espresso is 126 mg), and for a branded drink prefer the figure on the label or the chain's published nutrition. Caffeine adds no calories, so it never changes the kcal figure. Unlike fiber_g and sugar_g, this field is conditional, so on a meal logged without items (with items the foods supply it: send no totals) decide it on every entry rather than skipping it by default: if the item is a caffeine source at all — coffee including decaf, tea, matcha, yerba mate, cola and other soft drinks, energy drinks, pre-workout, chocolate and cocoa, coffee ice cream, caffeine tablets — send a figure, searching the web for a branded drink whose label you do not know and falling back to the amounts above. Omit the field for anything that is not a caffeine source rather than sending 0 — a 0 records 'measured, and it was none', and one on a sandwich puts a caffeine row on the dashboard of a user who never drinks any.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "logged_at": {
                    "description": 'When this actually happened (defaults to now). Accepts a full ISO 8601 timestamp with an offset or Z ("2026-01-05T08:30:00+02:00"), an offset-less local time ("2026-01-05T08:30"), or a bare date ("2026-01-05", anchored at local noon). Offset-less values are resolved in the user\'s saved timezone, so pass the local time exactly as the user gives it and do NOT convert it to UTC yourself. Do NOT ask the user what time it is. If you don\'t know the current date or time, omit this field entirely and the server stamps the entry with the current time. Only supply it for an entry that happened at some other moment, and call get_current_time if you need the user\'s local clock to work that moment out. A meal may be logged on any past day and on any day up to a year ahead (to pre-log it).',
                    "type": "string",
                },
                "through": {
                    "description": 'Log the same meal on every day from the logged_at day through this day (YYYY-MM-DD, both ends included, at most 62 days): one meal per day at the same local time, all sharing one batch that "Delete this and later" removes together. Use it to pre-log a meal for several days, such as the same breakfast every morning for a month. Omit it for a single meal. With no logged_at the range starts today.',
                    "type": "string",
                },
                "notes": {"description": "Additional notes", "type": "string"},
                "idempotency_key": {
                    "description": "Optional stable key for safe retries. You normally don't need to set this: when omitted, the server derives a stable key from the meal content (including logged_at), so replaying the identical call returns the original meal instead of duplicating it. Pass a UUID only to force-override that behavior. Do NOT reuse a key for genuinely different meals.",
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 255,
                },
                "items": {
                    "description": "Foods and recipe portions that make up this meal. Calories and macros come from catalog snapshots; totals sent with items are ignored with a warning, or refused if macros are required. To log typed totals, omit items and send calories, protein_g, carbs_g and fat_g: one serving of a food of that name is logged, made if new. With fewer it logs only the totals, or is refused if macros are required.",
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {
                                "description": "Household catalog food id. Preferred when known.",
                                "type": "string",
                            },
                            "recipe_id": {
                                "description": "Recipe to log as a portion of this meal.",
                                "type": "string",
                            },
                            "name": {
                                "description": "Food name when you do not have a food_id. Resolved through the household catalog (find-or-create).",
                                "type": "string",
                            },
                            "amount": {
                                "description": "Amount eaten.",
                                "type": "number",
                                "exclusiveMinimum": 0,
                            },
                            "unit": {
                                "description": "Unit for amount (g, each, cup, ml, …).",
                                "type": "string",
                            },
                            "portions": {
                                "description": "Recipe portions. Used when recipe_id is set.",
                                "type": "number",
                                "exclusiveMinimum": 0,
                            },
                            "new_food": {
                                "description": "true after the person confirmed this is a new food, not one of the similar_foods candidates. Creates it without asking again.",
                                "type": "boolean",
                            },
                        },
                    },
                },
                "on_similar": {
                    "description": 'What to do when a new name is probably an existing food. "ask" (default) writes nothing and returns status "similar_foods" with the candidates so you can ask the person. "create" creates the new food anyway; use it only in unattended or scheduled runs, where the pair then shows up under Possible duplicates.',
                    "type": "string",
                    "enum": ["ask", "create"],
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
            "required": ["description", "meal_type"],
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


START_MEAL_IMPORT_SPEC = tool_spec(
    "start_meal_import",
    title="Import Meals from a File",
    description="Open an importer the user can drive themselves to load a meal-history export (MyFitnessPal, Cronometer, Lose It!, MacroFactor). Prefer this over bulk_import_meals whenever the user has an actual file: the importer reads and maps it in the browser, so the rows never pass through you and cannot be mistranscribed, and it handles column mapping, batching and retries. Call it when the user says they want to import, upload, or bring in their history from another app. Fall back to bulk_import_meals if the user cannot use the importer, if they have already pasted the data into the conversation, or if the importer reports that this client will not let it save. If the user has alcohol tracking off but wants alcohol from the file, turn it on with set_alcohol_tracking BEFORE importing: the importer skips the alcohol column while tracking is off, and re-importing afterwards will not backfill it.",
    annotations={
        "title": "Import Meals from a File",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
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
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "tz": {"type": "string"},
                "tz_configured": {"type": "boolean"},
                "today": {"type": "string"},
                "max_rows_per_call": {"type": "number"},
                "import_tool_name": {"type": "string"},
                "known_source_apps": {"type": "array", "items": {"type": "string"}},
                "widgets_enabled": {"type": "boolean"},
                "drink_unit": {
                    "anyOf": [
                        {"type": "string", "enum": ["us", "uk"]},
                        {"type": "null"},
                    ]
                },
                "user_id": {"type": "string"},
            },
            "required": [
                "tz",
                "tz_configured",
                "today",
                "max_rows_per_call",
                "import_tool_name",
                "known_source_apps",
                "widgets_enabled",
                "drink_unit",
                "user_id",
            ],
            "additionalProperties": False,
        },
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
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "tz": {"type": "string"},
                "tz_configured": {"type": "boolean"},
                "today": {"type": "string"},
                "max_rows_per_call": {"type": "number"},
                "import_tool_name": {"type": "string"},
                "known_source_apps": {"type": "array", "items": {"type": "string"}},
                "widgets_enabled": {"type": "boolean"},
                "drink_unit": {
                    "anyOf": [
                        {"type": "string", "enum": ["us", "uk"]},
                        {"type": "null"},
                    ]
                },
                "user_id": {"type": "string"},
            },
            "required": [
                "tz",
                "tz_configured",
                "today",
                "max_rows_per_call",
                "import_tool_name",
                "known_source_apps",
                "widgets_enabled",
                "drink_unit",
                "user_id",
            ],
            "additionalProperties": False,
        },
    },
)


BULK_IMPORT_MEALS_SPEC = tool_spec(
    "bulk_import_meals",
    title="Bulk Import Meals",
    description="Import many past meals in one call, for backfilling history from a file the user exported from another app (MyFitnessPal, Cronometer, Lose It!, MacroFactor) or from a list they pasted. Parse the source yourself and map it to the row schema; the server validates every row and reports per-row results, so you can fix and re-send only the rows that failed. Prefer this over calling log_meal in a loop — log_meal is rate-limited per call, so a week of meals would exhaust the budget. Two rules matter for correctness. (1) Compute expected_row_count, and expected_total_kcal when every row has calories, FROM THE SOURCE FILE using deterministic tooling (a script, or counting the actual lines) — never by re-reading the JSON you just wrote, which would only compare your output against itself and catch nothing. (2) Call once with dry_run: true first whenever the rows came from parsing a CSV, a screenshot, or free text; check the resolved logged_at and meal_type echoed back for every row, show the user what will be imported, and only then call again with dry_run: false. Pass local times exactly as the file gives them and let the server apply the user's timezone; do not compute UTC offsets yourself, and do not guess a value you cannot find — omit the field and list the column in unmapped_columns instead. (3) Because those local times are placed using the user's saved timezone, check with get_timezone before a large import: if it is unset the server falls back to UTC, and correcting it afterwards moves every imported meal — including onto adjacent days for anything logged near midnight. Offer set_timezone first. Maximum 50 rows per call: split larger files by date range, keeping all rows for one calendar date in the same call. If a single calendar date alone has more than 50 rows, that date has to be split across more than one call — the row cap is a hard server-side limit and wins over the same-call grouping. Doing so loosens deduplication for that date only: two rows in it that are byte-identical (same description, meal_type, calories, protein_g, carbs_g, fat_g, notes and logged_at) may collapse into one if they land in different calls, so prefer keeping duplicate-looking rows together in one call when you have to split. If the file is an export from THIS server (its header starts with an id column), map that column to source_id on every row, and map its timezone column to timezone on every row too — source_id is what makes restoring a backup a no-op instead of doubling the user's history, and timezone is what makes a restored row resolve at the local time it was actually recorded rather than the account's current timezone.",
    annotations={
        "title": "Bulk Import Meals",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
    },
    household={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "meals": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "source_line": {
                                "type": "number",
                                "description": "1-based line number of this row in the source file. Required: the server checks that line numbers are unique and increasing to detect dropped or duplicated rows.",
                            },
                            "description": {
                                "description": "What was eaten. Include the portion in the text, e.g. 'Oatmeal (1 cup dry) with banana'. Omit only when the source has no food name at all.",
                                "type": "string",
                            },
                            "logged_at": {
                                "description": "When it was eaten. Accepts 'YYYY-MM-DD' (logged at local noon), 'YYYY-MM-DDTHH:mm' as LOCAL time in the user's timezone, or full ISO 8601 with an offset. Prefer local time straight from the file: do NOT compute UTC offsets yourself.",
                                "type": "string",
                            },
                            "timezone": {
                                "description": "IANA timezone (e.g. 'Europe/Kyiv') this row's logged_at should be read in, when logged_at carries no offset. Map it from a 'timezone' column when the file is an export from THIS server (the meals.csv in an export_all_data archive carries one) — that column names the zone the meal was actually recorded in, which may no longer match the account's current timezone. Omit for files with no such column; the row then falls back to the account's configured timezone.",
                                "type": "string",
                            },
                            "meal_type": {
                                "description": "breakfast, lunch, dinner or snack. Case-insensitive; unrecognized values become snack. Omit when the source has no meal column and it will be inferred from the time.",
                                "type": "string",
                            },
                            "calories": {"type": "number"},
                            "protein_g": {"type": "number"},
                            "carbs_g": {"type": "number"},
                            "fat_g": {"type": "number"},
                            "fiber_g": {
                                "description": "Dietary fiber in grams.",
                                "type": "number",
                            },
                            "sugar_g": {
                                "description": "TOTAL sugars in grams, including sugar naturally present in fruit and milk — not added sugar. Map the export's 'Sugars' column straight across; do not try to subtract naturally occurring sugar.",
                                "type": "number",
                            },
                            "alcohol_g": {
                                "description": "Grams of pure ethanol (NOT the volume of the drink and NOT its ABV). If the export gives a drink volume and strength instead, compute it: grams = millilitres x (ABV% / 100) x 0.789. Omit when the source has no alcohol column.",
                                "type": "number",
                            },
                            "caffeine_mg": {
                                "description": "Caffeine in MILLIGRAMS, not grams. Every export, label and guideline states caffeine in mg (a brewed coffee is about 95 mg, i.e. 0.095 g), so map an mg column straight across — and multiply by 1000 first if the source header says grams, or the whole history imports a thousand times too small. Omit when the source has no caffeine column.",
                                "type": "number",
                            },
                            "notes": {
                                "description": "Anything from the source worth keeping that has no column here (micronutrients, the original row text).",
                                "type": "string",
                            },
                            "client_row_id": {
                                "description": "Optional label echoed back in the result so you can match errors to your own rows.",
                                "type": "string",
                            },
                            "source_id": {
                                "description": "The value of the 'id' column when the file is an export from THIS server (the meals.csv in an export_all_data archive carries it). Always pass it through: it is how a re-imported backup is recognized as the user's existing meals instead of being duplicated. Ignored for files from other apps.",
                                "type": "string",
                            },
                        },
                        "required": ["source_line"],
                    },
                    "description": "The rows to import, in source-file order. 1 to 50 per call.",
                },
                "expected_row_count": {
                    "type": "number",
                    "description": "How many rows THIS call carries, counted from the source file. The server rejects the batch if it disagrees, which is how a dropped or truncated row gets caught.",
                },
                "expected_total_kcal": {
                    "description": "Sum of calories across this call's rows, from the source file. Supply it whenever every row has calories; the server reconciles it within 0.5%.",
                    "type": "number",
                },
                "dry_run": {
                    "default": False,
                    "description": "Validate and report what would happen without writing anything.",
                    "type": "boolean",
                },
                "on_error": {
                    "default": "continue",
                    "description": "continue: import the valid rows and report the rest. abort: if ANY row fails validation, write nothing. Note writes are not transactional — once writing starts, a database error leaves earlier rows saved.",
                    "type": "string",
                    "enum": ["continue", "abort"],
                },
                "rows_skipped": {
                    "default": 0,
                    "description": "How many source rows you deliberately did not send (deleted entries, totals rows, unparseable lines). Explains gaps in source_line so they are not reported as dropped rows.",
                    "type": "number",
                },
                "unmapped_columns": {
                    "default": [],
                    "description": "Source columns you could not map to any field. Report them here rather than inventing a place for them.",
                    "type": "array",
                    "items": {"type": "string"},
                },
                "source_app": {
                    "description": "Which app the file came from, e.g. myfitnesspal. Used to label rows that have no food name of their own.",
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
            "required": ["meals", "expected_row_count", "user_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["success", "partial_success", "failed"],
                },
                "dry_run": {"type": "boolean"},
                "summary": {
                    "type": "object",
                    "properties": {
                        "total": {"type": "number"},
                        "created": {"type": "number"},
                        "deduplicated": {"type": "number"},
                        "would_create": {"type": "number"},
                        "failed": {"type": "number"},
                        "not_attempted": {"type": "number"},
                        "duplicate_rows_in_file": {"type": "number"},
                        "rows_without_calories": {"type": "number"},
                        "skipped_by_caller": {"type": "number"},
                    },
                    "required": [
                        "total",
                        "created",
                        "deduplicated",
                        "would_create",
                        "failed",
                        "not_attempted",
                        "duplicate_rows_in_file",
                        "rows_without_calories",
                        "skipped_by_caller",
                    ],
                    "additionalProperties": False,
                },
                "warnings": {"type": "array", "items": {"type": "string"}},
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "number"},
                            "source_line": {"type": "number"},
                            "client_row_id": {"type": ["string", "null"]},
                            "status": {
                                "type": "string",
                                "enum": [
                                    "created",
                                    "deduplicated",
                                    "failed",
                                    "would_create",
                                    "would_deduplicate",
                                    "not_attempted",
                                ],
                            },
                            "meal_id": {"type": ["string", "null"]},
                            "description": {"type": ["string", "null"]},
                            "logged_at": {"type": ["string", "null"]},
                            "meal_type": {"type": ["string", "null"]},
                            "meal_type_inferred": {"type": "boolean"},
                            "description_synthesized": {"type": "boolean"},
                            "logged_at_from_bare_date": {"type": "boolean"},
                            "error": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "code": {"type": "string"},
                                            "field": {"type": ["string", "null"]},
                                            "message": {"type": "string"},
                                            "suggested_fix": {
                                                "type": ["string", "null"]
                                            },
                                            "retryable": {"type": "boolean"},
                                        },
                                        "required": [
                                            "code",
                                            "field",
                                            "message",
                                            "suggested_fix",
                                            "retryable",
                                        ],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": [
                            "index",
                            "source_line",
                            "client_row_id",
                            "status",
                            "meal_id",
                            "description",
                            "logged_at",
                            "meal_type",
                            "meal_type_inferred",
                            "description_synthesized",
                            "logged_at_from_bare_date",
                            "error",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["status", "dry_run", "summary", "warnings", "results"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "meals": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "source_line": {
                                "type": "number",
                                "description": "1-based line number of this row in the source file. Required: the server checks that line numbers are unique and increasing to detect dropped or duplicated rows.",
                            },
                            "description": {
                                "description": "What was eaten. Include the portion in the text, e.g. 'Oatmeal (1 cup dry) with banana'. Omit only when the source has no food name at all.",
                                "type": "string",
                            },
                            "logged_at": {
                                "description": "When it was eaten. Accepts 'YYYY-MM-DD' (logged at local noon), 'YYYY-MM-DDTHH:mm' as LOCAL time in the user's timezone, or full ISO 8601 with an offset. Prefer local time straight from the file: do NOT compute UTC offsets yourself.",
                                "type": "string",
                            },
                            "timezone": {
                                "description": "IANA timezone (e.g. 'Europe/Kyiv') this row's logged_at should be read in, when logged_at carries no offset. Map it from a 'timezone' column when the file is an export from THIS server (the meals.csv in an export_all_data archive carries one) — that column names the zone the meal was actually recorded in, which may no longer match the account's current timezone. Omit for files with no such column; the row then falls back to the account's configured timezone.",
                                "type": "string",
                            },
                            "meal_type": {
                                "description": "breakfast, lunch, dinner or snack. Case-insensitive; unrecognized values become snack. Omit when the source has no meal column and it will be inferred from the time.",
                                "type": "string",
                            },
                            "calories": {"type": "number"},
                            "protein_g": {"type": "number"},
                            "carbs_g": {"type": "number"},
                            "fat_g": {"type": "number"},
                            "fiber_g": {
                                "description": "Dietary fiber in grams.",
                                "type": "number",
                            },
                            "sugar_g": {
                                "description": "TOTAL sugars in grams, including sugar naturally present in fruit and milk — not added sugar. Map the export's 'Sugars' column straight across; do not try to subtract naturally occurring sugar.",
                                "type": "number",
                            },
                            "alcohol_g": {
                                "description": "Grams of pure ethanol (NOT the volume of the drink and NOT its ABV). If the export gives a drink volume and strength instead, compute it: grams = millilitres x (ABV% / 100) x 0.789. Omit when the source has no alcohol column.",
                                "type": "number",
                            },
                            "caffeine_mg": {
                                "description": "Caffeine in MILLIGRAMS, not grams. Every export, label and guideline states caffeine in mg (a brewed coffee is about 95 mg, i.e. 0.095 g), so map an mg column straight across — and multiply by 1000 first if the source header says grams, or the whole history imports a thousand times too small. Omit when the source has no caffeine column.",
                                "type": "number",
                            },
                            "notes": {
                                "description": "Anything from the source worth keeping that has no column here (micronutrients, the original row text).",
                                "type": "string",
                            },
                            "client_row_id": {
                                "description": "Optional label echoed back in the result so you can match errors to your own rows.",
                                "type": "string",
                            },
                            "source_id": {
                                "description": "The value of the 'id' column when the file is an export from THIS server (the meals.csv in an export_all_data archive carries it). Always pass it through: it is how a re-imported backup is recognized as the user's existing meals instead of being duplicated. Ignored for files from other apps.",
                                "type": "string",
                            },
                        },
                        "required": ["source_line"],
                    },
                    "description": "The rows to import, in source-file order. 1 to 50 per call.",
                },
                "expected_row_count": {
                    "type": "number",
                    "description": "How many rows THIS call carries, counted from the source file. The server rejects the batch if it disagrees, which is how a dropped or truncated row gets caught.",
                },
                "expected_total_kcal": {
                    "description": "Sum of calories across this call's rows, from the source file. Supply it whenever every row has calories; the server reconciles it within 0.5%.",
                    "type": "number",
                },
                "dry_run": {
                    "default": False,
                    "description": "Validate and report what would happen without writing anything.",
                    "type": "boolean",
                },
                "on_error": {
                    "default": "continue",
                    "description": "continue: import the valid rows and report the rest. abort: if ANY row fails validation, write nothing. Note writes are not transactional — once writing starts, a database error leaves earlier rows saved.",
                    "type": "string",
                    "enum": ["continue", "abort"],
                },
                "rows_skipped": {
                    "default": 0,
                    "description": "How many source rows you deliberately did not send (deleted entries, totals rows, unparseable lines). Explains gaps in source_line so they are not reported as dropped rows.",
                    "type": "number",
                },
                "unmapped_columns": {
                    "default": [],
                    "description": "Source columns you could not map to any field. Report them here rather than inventing a place for them.",
                    "type": "array",
                    "items": {"type": "string"},
                },
                "source_app": {
                    "description": "Which app the file came from, e.g. myfitnesspal. Used to label rows that have no food name of their own.",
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
            "required": ["meals", "expected_row_count"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["success", "partial_success", "failed"],
                },
                "dry_run": {"type": "boolean"},
                "summary": {
                    "type": "object",
                    "properties": {
                        "total": {"type": "number"},
                        "created": {"type": "number"},
                        "deduplicated": {"type": "number"},
                        "would_create": {"type": "number"},
                        "failed": {"type": "number"},
                        "not_attempted": {"type": "number"},
                        "duplicate_rows_in_file": {"type": "number"},
                        "rows_without_calories": {"type": "number"},
                        "skipped_by_caller": {"type": "number"},
                    },
                    "required": [
                        "total",
                        "created",
                        "deduplicated",
                        "would_create",
                        "failed",
                        "not_attempted",
                        "duplicate_rows_in_file",
                        "rows_without_calories",
                        "skipped_by_caller",
                    ],
                    "additionalProperties": False,
                },
                "warnings": {"type": "array", "items": {"type": "string"}},
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "number"},
                            "source_line": {"type": "number"},
                            "client_row_id": {"type": ["string", "null"]},
                            "status": {
                                "type": "string",
                                "enum": [
                                    "created",
                                    "deduplicated",
                                    "failed",
                                    "would_create",
                                    "would_deduplicate",
                                    "not_attempted",
                                ],
                            },
                            "meal_id": {"type": ["string", "null"]},
                            "description": {"type": ["string", "null"]},
                            "logged_at": {"type": ["string", "null"]},
                            "meal_type": {"type": ["string", "null"]},
                            "meal_type_inferred": {"type": "boolean"},
                            "description_synthesized": {"type": "boolean"},
                            "logged_at_from_bare_date": {"type": "boolean"},
                            "error": {
                                "anyOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "code": {"type": "string"},
                                            "field": {"type": ["string", "null"]},
                                            "message": {"type": "string"},
                                            "suggested_fix": {
                                                "type": ["string", "null"]
                                            },
                                            "retryable": {"type": "boolean"},
                                        },
                                        "required": [
                                            "code",
                                            "field",
                                            "message",
                                            "suggested_fix",
                                            "retryable",
                                        ],
                                        "additionalProperties": False,
                                    },
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": [
                            "index",
                            "source_line",
                            "client_row_id",
                            "status",
                            "meal_id",
                            "description",
                            "logged_at",
                            "meal_type",
                            "meal_type_inferred",
                            "description_synthesized",
                            "logged_at_from_bare_date",
                            "error",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["status", "dry_run", "summary", "warnings", "results"],
            "additionalProperties": False,
        },
    },
    meta={"openai/widgetAccessible": True},
)


GET_MEALS_SPEC = tool_spec(
    "get_meals",
    title="Get Meals",
    description="Get logged meals. Omit date/from/to for today; pass date for one local day; pass from and to (inclusive, YYYY-MM-DD) for a range. Do not mix date with from/to.",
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


SEARCH_MEALS_SPEC = tool_spec(
    "search_meals",
    title="Search Past Meals",
    description="Search the user's past logged meals by keyword (case-insensitive match on description and notes), newest first, grouped into recurring variations with counts, last-logged date, and typical macros. Use this BEFORE logging a meal from a photo: past variations reveal ingredients that aren't visible in the picture (raisins vs banana, milk vs water, added honey or oil) — turn each difference between variations into a question for the user rather than picking one silently, asked one at a time across several turns. Also use it for 'log my usual breakfast': search, interview the user to pin down variation and amount, then log_meal. For a restaurant meal, search the restaurant name as well as the dish — a past visit there is stronger evidence than anything on the web. Pass short food keywords, not full sentences, and include the food name in every language the user may have logged in — always add an English alternative alongside the conversation language, e.g. [\"вівсянка\", \"oatmeal\"].",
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
                "queries": {
                    "minItems": 1,
                    "maxItems": 5,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "Keyword alternatives, each a short food name like 'oatmeal' or 'chicken salad' (all words of one alternative must match; alternatives are OR'd). Include the food name in every language the user may have logged in — typically the conversation language plus English.",
                },
                "days": {
                    "description": "How far back to search, in days (default 365).",
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3650,
                },
                "limit": {
                    "description": "Max matching entries to analyze (default 50).",
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                },
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                },
            },
            "required": ["queries", "user_id"],
        },
        "outputSchema": None,
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "queries": {
                    "minItems": 1,
                    "maxItems": 5,
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "Keyword alternatives, each a short food name like 'oatmeal' or 'chicken salad' (all words of one alternative must match; alternatives are OR'd). Include the food name in every language the user may have logged in — typically the conversation language plus English.",
                },
                "days": {
                    "description": "How far back to search, in days (default 365).",
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3650,
                },
                "limit": {
                    "description": "Max matching entries to analyze (default 50).",
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                },
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["queries"],
        },
        "outputSchema": None,
    },
)


GET_NUTRITION_SUMMARY_SPEC = tool_spec(
    "get_nutrition_summary",
    title="Get Nutrition Summary",
    description="Get daily nutrition totals for a date range. Renders an interactive dashboard (macro tiles vs. goals and a per-day breakdown) in clients that support MCP Apps UI, and returns the same data as text elsewhere. Figures are estimates, not medical or dietary advice.",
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
                "start_date": {
                    "type": "string",
                    "description": "Start date (YYYY-MM-DD)",
                },
                "end_date": {"type": "string", "description": "End date (YYYY-MM-DD)"},
                "user_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Member to act as. Writes: owner only; reads: any member.",
                },
            },
            "required": ["start_date", "end_date", "user_id"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "logged_days": {"type": "number"},
                "days_in_range": {"type": "number"},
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
                "averages": {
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
                "recorded_days": {
                    "type": "object",
                    "properties": {
                        "fiber_g": {"type": "number"},
                        "sugar_g": {"type": "number"},
                        "alcohol_g": {"type": ["number", "null"]},
                        "caffeine_mg": {"type": "number"},
                    },
                    "required": ["fiber_g", "sugar_g", "alcohol_g", "caffeine_mg"],
                    "additionalProperties": False,
                },
                "days": {
                    "type": "array",
                    "items": {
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
                            "date": {"type": "string"},
                            "meal_count": {"type": "number"},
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
                            "date",
                            "meal_count",
                        ],
                        "additionalProperties": False,
                    },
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
                "start_date",
                "end_date",
                "logged_days",
                "days_in_range",
                "drink_unit",
                "goals",
                "averages",
                "recorded_days",
                "days",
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
                "start_date": {
                    "type": "string",
                    "description": "Start date (YYYY-MM-DD)",
                },
                "end_date": {"type": "string", "description": "End date (YYYY-MM-DD)"},
                "user_id": {
                    "description": "Household member to read. Writes still require this to match the signed-in user.",
                    "type": "string",
                    "minLength": 1,
                },
            },
            "required": ["start_date", "end_date"],
        },
        "outputSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "logged_days": {"type": "number"},
                "days_in_range": {"type": "number"},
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
                "averages": {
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
                "recorded_days": {
                    "type": "object",
                    "properties": {
                        "fiber_g": {"type": "number"},
                        "sugar_g": {"type": "number"},
                        "alcohol_g": {"type": ["number", "null"]},
                        "caffeine_mg": {"type": "number"},
                    },
                    "required": ["fiber_g", "sugar_g", "alcohol_g", "caffeine_mg"],
                    "additionalProperties": False,
                },
                "days": {
                    "type": "array",
                    "items": {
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
                            "date": {"type": "string"},
                            "meal_count": {"type": "number"},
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
                            "date",
                            "meal_count",
                        ],
                        "additionalProperties": False,
                    },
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
                "start_date",
                "end_date",
                "logged_days",
                "days_in_range",
                "drink_unit",
                "goals",
                "averages",
                "recorded_days",
                "days",
                "meals",
            ],
            "additionalProperties": False,
        },
    },
)


DELETE_MEAL_SPEC = tool_spec(
    "delete_meal",
    title="Delete Meal",
    description="Delete a meal entry by ID. With scope following it also deletes the later meals of the same range (the batch a log with through wrote), from that meal's day on.",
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
                "id": {"type": "string", "description": "UUID of the meal to delete"},
                "scope": {
                    "description": "one (the default) deletes just this meal. following also deletes this person's later meals of the same range (the batch a log with \"through\" wrote), from this meal's day on, edited ones included.",
                    "type": "string",
                    "enum": ["one", "following"],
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
                "id": {"type": "string", "description": "UUID of the meal to delete"},
                "scope": {
                    "description": "one (the default) deletes just this meal. following also deletes this person's later meals of the same range (the batch a log with \"through\" wrote), from this meal's day on, edited ones included.",
                    "type": "string",
                    "enum": ["one", "following"],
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


UPDATE_MEAL_SPEC = tool_spec(
    "update_meal",
    title="Update Meal",
    description=(
        "Update fields of an existing meal entry. Only the fields you pass are changed. "
        "The nutrition fields may be refused: when macros are required a meal's totals are its items' sum, so change items instead, and a meal with no items changes only its time, type, description and notes. "
        'Where they are accepted, this also backfills nutrition a meal was logged without: pass just the missing fiber_g, sugar_g or (where it applies) caffeine_mg rather than telling the user the figure in prose. Meal ids come from get_meals or search_meals.\n\nFiber, sugar and caffeine are only worth tracking if they are actually filled in.\n- fiber_g and sugar_g: send them on EVERY meal, as you send protein, carbs and fat. Work in this order: a nutrition label, a barcode lookup, or a chain\'s published per-item nutrition; then a web search for that product or dish; then your own estimate from the ingredients and the portion. A 0 is the right answer wherever 0 is true (a steak, eggs, oil, black coffee) — what is wrong is omitting the field, because a missing value is not a zero: it records "nobody measured this" and drops the whole day out of the user\'s fiber and sugar averages, goal lines and charts.\n- caffeine_mg: decide it deliberately on every entry instead of defaulting to silence, but only send a number when the item really is a caffeine source — coffee of any kind (decaf included, about 2-5 mg), tea, matcha, yerba mate, cola and many other soft drinks, energy drinks, pre-workout, chocolate and cocoa, coffee ice cream, caffeine tablets. If it is one, get the figure from the label or the chain\'s nutrition, or search the web for the branded drink, or fall back to the typical amounts in the field description. If the item is plainly not a caffeine source, OMIT the field rather than sending 0 — an explicit 0 means "measured, and it was none", which turns on a caffeine row for a user who never consumes any.'
    ),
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
                "id": {"type": "string", "description": "UUID of the meal to update"},
                "description": {"type": "string"},
                "meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
                "calories": {"type": "number", "minimum": 0, "maximum": 20000},
                "protein_g": {"type": "number", "minimum": 0, "maximum": 5000},
                "carbs_g": {"type": "number", "minimum": 0, "maximum": 5000},
                "fat_g": {"type": "number", "minimum": 0, "maximum": 5000},
                "fiber_g": {
                    "description": "Dietary fiber in grams. Every meal should carry one: estimate from the ingredients if no label figure exists, and 0 for a food that genuinely has none (meat, fish, eggs, dairy, oil).",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "sugar_g": {
                    "description": "TOTAL sugars in grams, including sugar naturally present in fruit and milk — not only added sugar. Every meal should carry one: estimate if there is no label figure, and 0 for a food that genuinely has none.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "alcohol_g": {
                    "description": "Grams of pure ethanol — NOT the drink's volume and NOT its ABV. Compute it rather than estimating: grams = millilitres x (ABV% / 100) x 0.789 (a 330 ml 5% beer = 13 g).",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 500,
                },
                "caffeine_mg": {
                    "description": "Caffeine in MILLIGRAMS, not grams (a 240 ml brewed coffee is 95 mg, a single espresso 63 mg, black tea 47 mg, a 250 ml energy drink 80 mg). Adds no calories. Pass it only for a meal that is genuinely a caffeine source; a 0 here records 'measured, and it was none' and starts showing the user a caffeine row.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "logged_at": {
                    "description": 'When the meal was eaten. Accepts a full ISO 8601 timestamp with an offset or Z ("2026-01-05T08:30:00+02:00"), an offset-less local time ("2026-01-05T08:30"), or a bare date ("2026-01-05", anchored at local noon). Offset-less values are resolved in the user\'s saved timezone, so pass the local time exactly as the user gives it and do NOT convert it to UTC yourself. A meal may be logged on any past day and on any day up to a year ahead (to pre-log it).',
                    "type": "string",
                },
                "notes": {"type": "string"},
                "items": {
                    "description": "Replace this meal's foods and recipe portions. When present, totals are recomputed from snapshots; totals sent with items are ignored with a warning, or refused if macros are required.",
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {
                                "description": "Household catalog food id. Preferred when known.",
                                "type": "string",
                            },
                            "recipe_id": {
                                "description": "Recipe to log as a portion of this meal.",
                                "type": "string",
                            },
                            "name": {
                                "description": "Food name when you do not have a food_id. Resolved through the household catalog (find-or-create).",
                                "type": "string",
                            },
                            "amount": {
                                "description": "Amount eaten.",
                                "type": "number",
                                "exclusiveMinimum": 0,
                            },
                            "unit": {
                                "description": "Unit for amount (g, each, cup, ml, …).",
                                "type": "string",
                            },
                            "portions": {
                                "description": "Recipe portions. Used when recipe_id is set.",
                                "type": "number",
                                "exclusiveMinimum": 0,
                            },
                            "new_food": {
                                "description": "true after the person confirmed this is a new food, not one of the similar_foods candidates. Creates it without asking again.",
                                "type": "boolean",
                            },
                        },
                    },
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
                "id": {"type": "string", "description": "UUID of the meal to update"},
                "description": {"type": "string"},
                "meal_type": {
                    "type": "string",
                    "enum": ["breakfast", "lunch", "dinner", "snack"],
                },
                "calories": {"type": "number", "minimum": 0, "maximum": 20000},
                "protein_g": {"type": "number", "minimum": 0, "maximum": 5000},
                "carbs_g": {"type": "number", "minimum": 0, "maximum": 5000},
                "fat_g": {"type": "number", "minimum": 0, "maximum": 5000},
                "fiber_g": {
                    "description": "Dietary fiber in grams. Every meal should carry one: estimate from the ingredients if no label figure exists, and 0 for a food that genuinely has none (meat, fish, eggs, dairy, oil).",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "sugar_g": {
                    "description": "TOTAL sugars in grams, including sugar naturally present in fruit and milk — not only added sugar. Every meal should carry one: estimate if there is no label figure, and 0 for a food that genuinely has none.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "alcohol_g": {
                    "description": "Grams of pure ethanol — NOT the drink's volume and NOT its ABV. Compute it rather than estimating: grams = millilitres x (ABV% / 100) x 0.789 (a 330 ml 5% beer = 13 g).",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 500,
                },
                "caffeine_mg": {
                    "description": "Caffeine in MILLIGRAMS, not grams (a 240 ml brewed coffee is 95 mg, a single espresso 63 mg, black tea 47 mg, a 250 ml energy drink 80 mg). Adds no calories. Pass it only for a meal that is genuinely a caffeine source; a 0 here records 'measured, and it was none' and starts showing the user a caffeine row.",
                    "type": "number",
                    "minimum": 0,
                    "maximum": 5000,
                },
                "logged_at": {
                    "description": 'When the meal was eaten. Accepts a full ISO 8601 timestamp with an offset or Z ("2026-01-05T08:30:00+02:00"), an offset-less local time ("2026-01-05T08:30"), or a bare date ("2026-01-05", anchored at local noon). Offset-less values are resolved in the user\'s saved timezone, so pass the local time exactly as the user gives it and do NOT convert it to UTC yourself. A meal may be logged on any past day and on any day up to a year ahead (to pre-log it).',
                    "type": "string",
                },
                "notes": {"type": "string"},
                "items": {
                    "description": "Replace this meal's foods and recipe portions. When present, totals are recomputed from snapshots; totals sent with items are ignored with a warning, or refused if macros are required.",
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "food_id": {
                                "description": "Household catalog food id. Preferred when known.",
                                "type": "string",
                            },
                            "recipe_id": {
                                "description": "Recipe to log as a portion of this meal.",
                                "type": "string",
                            },
                            "name": {
                                "description": "Food name when you do not have a food_id. Resolved through the household catalog (find-or-create).",
                                "type": "string",
                            },
                            "amount": {
                                "description": "Amount eaten.",
                                "type": "number",
                                "exclusiveMinimum": 0,
                            },
                            "unit": {
                                "description": "Unit for amount (g, each, cup, ml, …).",
                                "type": "string",
                            },
                            "portions": {
                                "description": "Recipe portions. Used when recipe_id is set.",
                                "type": "number",
                                "exclusiveMinimum": 0,
                            },
                            "new_food": {
                                "description": "true after the person confirmed this is a new food, not one of the similar_foods candidates. Creates it without asking again.",
                                "type": "boolean",
                            },
                        },
                    },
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


GET_TRENDS_SPEC = tool_spec(
    "get_trends",
    title="Get Trends",
    description="Rolling 7/14/30-day averages, standard deviation, coefficient of variation, logging streaks, day-of-week breakdowns, and best/worst day for calories and each macro. Pre-aggregated so you can narrate findings to the user without doing arithmetic. Defaults to the last 30 days ending today. Figures are estimates, not medical or dietary advice.",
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
                "days": {
                    "description": "Window size in days (default 30, max 365).",
                    "type": "integer",
                    "minimum": 2,
                    "maximum": 365,
                },
                "end_date": {
                    "description": "Window end date YYYY-MM-DD (default today).",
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
                "end_date": {"type": "string"},
                "default_range": {"type": "number"},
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
                "days": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "calories": {"type": "number"},
                            "protein_g": {"type": "number"},
                            "carbs_g": {"type": "number"},
                            "fat_g": {"type": "number"},
                            "fiber_g": {"type": ["number", "null"]},
                            "sugar_g": {"type": ["number", "null"]},
                            "alcohol_g": {"type": ["number", "null"]},
                            "caffeine_mg": {"type": ["number", "null"]},
                            "water_ml": {"type": "number"},
                            "date": {"type": "string"},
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
                            "date",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["end_date", "default_range", "drink_unit", "goals", "days"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "days": {
                    "description": "Window size in days (default 30, max 365).",
                    "type": "integer",
                    "minimum": 2,
                    "maximum": 365,
                },
                "end_date": {
                    "description": "Window end date YYYY-MM-DD (default today).",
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
                "end_date": {"type": "string"},
                "default_range": {"type": "number"},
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
                "days": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "calories": {"type": "number"},
                            "protein_g": {"type": "number"},
                            "carbs_g": {"type": "number"},
                            "fat_g": {"type": "number"},
                            "fiber_g": {"type": ["number", "null"]},
                            "sugar_g": {"type": ["number", "null"]},
                            "alcohol_g": {"type": ["number", "null"]},
                            "caffeine_mg": {"type": ["number", "null"]},
                            "water_ml": {"type": "number"},
                            "date": {"type": "string"},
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
                            "date",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["end_date", "default_range", "drink_unit", "goals", "days"],
            "additionalProperties": False,
        },
    },
)


GET_MEAL_PATTERNS_SPEC = tool_spec(
    "get_meal_patterns",
    title="Get Meal Patterns",
    description="Pre-aggregated behavioural patterns across the logged window: meal-type presence rates, breakfast effect (days with vs without), high-calorie-lunch effect, late-dinner effect, weekday vs weekend, and outlier days. Narrate findings conversationally to the user. Defaults to the last 30 days. Patterns are descriptive estimates, not medical or dietary advice.",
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
                "days": {
                    "description": "Window size in days (default 30, min 7, max 365).",
                    "type": "integer",
                    "minimum": 7,
                    "maximum": 365,
                },
                "end_date": {
                    "description": "Window end date YYYY-MM-DD (default today).",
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
                "days": {
                    "description": "Window size in days (default 30, min 7, max 365).",
                    "type": "integer",
                    "minimum": 7,
                    "maximum": 365,
                },
                "end_date": {
                    "description": "Window end date YYYY-MM-DD (default today).",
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


GET_WEIGHT_TRENDS_SPEC = tool_spec(
    "get_weight_trends",
    title="Get Weight Trends",
    description="Weight trend over a window: latest reading, overall change, 7/14/30-day moving averages (to smooth day-to-day noise), min/max, and progress toward the target weight if one is set. Aggregates multiple weigh-ins per day by averaging. Defaults to the last 30 days ending today.",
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
                "days": {
                    "description": "Window size in days (default 30, max 365).",
                    "type": "integer",
                    "minimum": 2,
                    "maximum": 365,
                },
                "end_date": {
                    "description": "Window end date YYYY-MM-DD (default today).",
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
                "end_date": {"type": "string"},
                "unit": {"type": "string"},
                "target": {"type": ["number", "null"]},
                "default_range": {"type": "number"},
                "days": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "date": {"type": "string"},
                            "weight": {"type": "number"},
                        },
                        "required": ["date", "weight"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["end_date", "unit", "target", "default_range", "days"],
            "additionalProperties": False,
        },
    },
    user={
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {
                "days": {
                    "description": "Window size in days (default 30, max 365).",
                    "type": "integer",
                    "minimum": 2,
                    "maximum": 365,
                },
                "end_date": {
                    "description": "Window end date YYYY-MM-DD (default today).",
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
                "end_date": {"type": "string"},
                "unit": {"type": "string"},
                "target": {"type": ["number", "null"]},
                "default_range": {"type": "number"},
                "days": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "date": {"type": "string"},
                            "weight": {"type": "number"},
                        },
                        "required": ["date", "weight"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["end_date", "unit", "target", "default_range", "days"],
            "additionalProperties": False,
        },
    },
)


_EXPORT_ALL_DATA_HOUSEHOLD_SCHEMAS: dict[str, Any] = {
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
}
_EXPORT_ALL_DATA_USER_SCHEMAS: dict[str, Any] = {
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
}
EXPORT_ALL_DATA_SPEC = tool_spec(
    "export_all_data",
    title="Export All Data",
    description="Export EVERY table this server tracks for the user — meals, meal items, water, weight, nutrition goals and profile settings — as a single ZIP archive (meals.csv, meal_items.csv, water.csv, weight.csv, goals.csv, goal_days.csv, profile.csv, plus a README.txt describing the columns and the units they are in) and return a private, time-limited download link (valid 60 minutes). Timestamps use the user's timezone if set, otherwise UTC. Only meals.csv can be read back in; water, weight, goals, goal_days, profile and meal_items are export-only. This is the server's only export path — use it for a full backup, an account takeout, or a request for the meal history alone, in which case tell the user their meals are meals.csv inside the archive. Share the link with the user so they can download their data.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    household=_EXPORT_ALL_DATA_HOUSEHOLD_SCHEMAS,
    user=_EXPORT_ALL_DATA_USER_SCHEMAS,
)


# ---- The Today page's meal writes


class MealAgain(BaseModel):
    """Again on the Today page: ``date`` is the page's day (as its ``?date``
    reads), ``submit_key`` names the rendered form so a second tap logs nothing. A
    meal with no items is refused (``meal_locked``) while ``strict-macros`` is on."""

    date: PostgresText | None = None
    submit_key: PostgresText | None = None


type FormNumber = PostgresText | float | None


class MealSheetEdit(BaseModel):
    """The Today edit sheet as typed: the slot, the time on the meal's own day, and
    the amounts. It has no day: a meal moves to another day through ``PATCH
    /meals/{id}``. Numbers may come as the form's text: a blank
    or missing one reads 0 and junk NaN (``Number``), which the sheet refuses in its
    own words. While ``strict-macros`` is on, a meal with no items keeps its servings
    (``meal_locked``)."""

    meal_type: PostgresText = ""
    logged_time: PostgresText = ""
    item_amounts: dict[str, FormNumber] = Field(default_factory=dict[str, FormNumber])
    servings: FormNumber = None
