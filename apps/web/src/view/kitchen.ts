// The Kitchen's rows as the api answers them (`/api/v1/foods/food-rows`,
// `/api/v1/kitchen/fridge-rows` and `grocery-rows`, `/api/v1/rules`,
// `/api/v1/foods/score-settings/me`), turned into the shapes the page builders
// read. Pure: no database, no api. A field is copied, never derived, so a page
// built from these is the page the TS stores drew.
import type { ApiSchemas } from "@foodable/contract";
import {
    type EffectiveFood,
    type Food,
    type FoodQuality,
    type NutrientLevel,
    type NutritionBasis,
    type NutritionSource,
    type RestockSchedule,
} from "./lib/foods.js";
import type {
    FridgeItem,
    FridgeLocation,
    FridgeSnapshot,
} from "./lib/fridge.js";
import type {
    GroceryAllergenMember,
    GroceryLine,
    GroceryLineSource,
    GrocerySnapshot,
} from "./lib/grocery.js";
import type { AllergenCode, StoreRule } from "./lib/rules.js";
import type {
    GroceryPreferences,
    GrocerySection,
    GroceryStore,
} from "./lib/settings.js";

export type ApiFoodRow = ApiSchemas["FoodRow"];
export type ApiFoodCatalog = ApiSchemas["FoodCatalog"];
export type ApiFridgeRows = ApiSchemas["FridgeRows"];
export type ApiGroceryRows = ApiSchemas["GroceryRows"];
export type ApiHouseholdRules = ApiSchemas["HouseholdRules"];
export type ApiScoreSettings = ApiSchemas["ScoreSettingsOut"];

export type ScorePart =
    "nutrition" | "processing" | "additives" | "environment";
export type ScoreWeights = Record<ScorePart, number>;
export type ScoreChoicePreset =
    "balanced" | "health_first" | "less_processed" | "planet" | "custom";

/** A way of weighting the score: a named preset, or four custom weights. */
export type ScoreChoice = {
    preset: ScoreChoicePreset;
    /** Set only for `custom`; a preset carries its own weights. */
    weights: ScoreWeights | null;
};

export type ViewerScoreSettings = {
    /** The member's own choice; null when they follow the household. */
    member: ScoreChoice | null;
    householdDefault: ScoreChoice | null;
    weights: ScoreWeights;
    /** Which preset the weights come from: the one a viewer would call theirs. */
    preset: ScoreChoicePreset;
    warnTraces: boolean;
    compareGoals: boolean;
};

/** A catalog row as the TS catalog type has it. */
export function foodOf(row: ApiFoodRow): Food {
    const quality = row.off_quality;
    return {
        id: row.id,
        householdId: row.household_id,
        kind: row.kind,
        name: row.name,
        normalizedName: row.normalized_name,
        brand: row.brand ?? null,
        defaultUnit: row.default_unit,
        gramsPerEach: row.grams_per_each ?? null,
        gramsPerMl: row.grams_per_ml ?? null,
        serving: row.serving
            ? {
                  label: row.serving.label,
                  amount: row.serving.amount,
                  unit: row.serving.unit,
              }
            : null,
        nutritionBasis: (row.nutrition_basis ?? null) as NutritionBasis | null,
        calories: row.calories ?? null,
        proteinG: row.protein_g ?? null,
        carbsG: row.carbs_g ?? null,
        fatG: row.fat_g ?? null,
        fiberG: row.fiber_g ?? null,
        sugarG: row.sugar_g ?? null,
        saturatedFatG: row.saturated_fat_g ?? null,
        alcoholG: row.alcohol_g ?? null,
        caffeineMg: row.caffeine_mg ?? null,
        nutritionSource: (row.nutrition_source ??
            null) as NutritionSource | null,
        offNutrientLevels: (row.off_nutrient_levels ?? null) as Record<
            string,
            NutrientLevel
        > | null,
        allergens: [...row.allergens],
        offSourceId: row.off_source_id ?? null,
        genericFoodId: row.generic_food_id ?? null,
        usualProductId: row.usual_product_id ?? null,
        usualStoreId: row.usual_store_id ?? null,
        usualAmount: row.usual_amount
            ? { amount: row.usual_amount.amount, unit: row.usual_amount.unit }
            : null,
        restockSchedule: (row.restock_schedule ??
            null) as RestockSchedule | null,
        restockEveryWeeks: row.restock_every_weeks ?? null,
        restockPaused: row.restock_paused,
        restockWhenLow: row.restock_when_low,
        restockLowLevel: row.restock_low_level ?? null,
        lastRestockedOn: row.last_restocked_on ?? null,
        usualAddedAt: row.usual_added_at ?? null,
        offQuality: quality
            ? ({
                  nutriscoreGrade: quality.nutriscore_grade ?? null,
                  novaGroup: quality.nova_group ?? null,
                  ecoscoreGrade: quality.ecoscore_grade ?? null,
                  additives:
                      quality.additives == null
                          ? null
                          : quality.additives.map((a) => ({
                                tag: a.tag,
                                risk: a.risk ?? null,
                            })),
                  allergensTags: quality.allergens_tags ?? null,
                  tracesTags: quality.traces_tags ?? null,
                  ingredientsAnalysisTags:
                      quality.ingredients_analysis_tags ?? null,
                  labelsTags: quality.labels_tags ?? null,
                  fetchedAt: quality.fetched_at,
              } as FoodQuality)
            : null,
        score: row.score ?? null,
        scoreLabel: row.score_label ?? null,
        ...(row.quick_logged ? { quickLogged: true } : {}),
        ...(row.per_serving ? { perServing: true } : {}),
        createdBy: row.created_by ?? null,
        archivedAt: row.archived_at ?? null,
        createdAt: row.created_at,
        updatedAt: row.updated_at,
    };
}

/** The live catalog by name (`listFoods`), its aliases and barcoded foods. */
export type Catalog = {
    foods: Food[];
    aliases: Map<string, string[]>;
    barcodedFoodIds: Set<string>;
    /** Archived foods a line or an item still names (asked for by id). */
    extra: Food[];
    /** Every food of `foods` and `extra` as the api reads it (`effective`), by id. */
    effective: Map<string, EffectiveFood>;
};

/**
 * A catalog row read through what the api sent as `effective`: the numbers,
 * conversion factors, allergens, usual store and amount, and the usual product
 * a food reads, over the row's identity, serving and quality. This is the one
 * place an `EffectiveFood` is made. A row without `effective` (an api that does
 * not send it yet) reads as its own columns, with no product.
 */
export function effectiveFoodOf(row: ApiFoodRow): EffectiveFood {
    const own = foodOf(row);
    const eff = row.effective;
    if (!eff) return { ...own, product: null };
    return {
        ...own,
        calories: eff.calories ?? null,
        proteinG: eff.protein_g ?? null,
        carbsG: eff.carbs_g ?? null,
        fatG: eff.fat_g ?? null,
        fiberG: eff.fiber_g ?? null,
        sugarG: eff.sugar_g ?? null,
        saturatedFatG: eff.saturated_fat_g ?? null,
        alcoholG: eff.alcohol_g ?? null,
        caffeineMg: eff.caffeine_mg ?? null,
        nutritionSource: (eff.nutrition_source ??
            null) as NutritionSource | null,
        nutritionBasis: (eff.nutrition_basis ?? null) as NutritionBasis | null,
        gramsPerEach: eff.grams_per_each ?? null,
        gramsPerMl: eff.grams_per_ml ?? null,
        allergens: [...eff.allergens],
        usualStoreId: eff.usual_store_id ?? null,
        usualAmount: eff.usual_amount
            ? { amount: eff.usual_amount.amount, unit: eff.usual_amount.unit }
            : null,
        product: eff.product
            ? {
                  id: eff.product.id,
                  name: eff.product.name,
                  brand: eff.product.brand ?? null,
              }
            : null,
    };
}

/**
 * A row as the pages that show a food's numbers read it. A quick-logged food is
 * read through the numbers in use, which the api sends as `effective`: its own,
 * one serving's (`perServing`), or its usual product's per 100 g. Every other
 * food keeps its own columns, as these pages always read it. The Edit food
 * sheet is not one of these pages: it holds `foodOf`, the food's own numbers.
 */
export function shownFoodOf(row: ApiFoodRow): Food {
    return row.quick_logged ? effectiveFoodOf(row) : foodOf(row);
}

/**
 * The catalog's live foods by id, each as the pages that show its numbers read
 * it (`shownFoodOf`): a quick-logged food through the numbers in use, every
 * other food with its own columns.
 */
export function shownFoodsById(catalog: Catalog): Map<string, Food> {
    return new Map(
        catalog.foods.map((row) => [
            row.id,
            row.quickLogged ? (catalog.effective.get(row.id) ?? row) : row,
        ]),
    );
}

export function catalogOf(rows: ApiFoodCatalog): Catalog {
    const effective = new Map<string, EffectiveFood>();
    for (const row of [...rows.foods, ...rows.extra]) {
        effective.set(row.id, effectiveFoodOf(row));
    }
    return {
        foods: rows.foods.map(foodOf),
        aliases: new Map(Object.entries(rows.aliases)),
        barcodedFoodIds: new Set(rows.barcoded_food_ids),
        extra: rows.extra.map(foodOf),
        effective,
    };
}

/** The named foods (live or in `extra`) of the catalog's `effective`, by id. */
export function effectiveFoodsNamed(
    catalog: Catalog,
    ids: Iterable<string | null | undefined>,
): Map<string, EffectiveFood> {
    const out = new Map<string, EffectiveFood>();
    for (const id of ids) {
        if (!id || out.has(id)) continue;
        const food = catalog.effective.get(id);
        if (food) out.set(id, food);
    }
    return out;
}

export function locationOf(
    row: ApiSchemas["FridgeLocationRow"],
): FridgeLocation {
    return {
        id: row.id,
        householdId: row.household_id,
        name: row.name,
        sortOrder: row.sort_order,
    };
}

export function fridgeItemOf(row: ApiSchemas["FridgeItemRow"]): FridgeItem {
    return {
        id: row.id,
        householdId: row.household_id,
        locationId: row.location_id,
        kind: row.kind,
        displayName: row.display_name,
        quantity: { amount: row.amount, unit: row.unit },
        foodId: row.food_id ?? null,
        purchasedOn: row.purchased_on ?? null,
        openedOn: row.opened_on ?? null,
        expiresOn: row.expires_on ?? null,
    };
}

/** The fridge as `listFridge` reads it, and the household's day. */
export function fridgeOf(rows: ApiFridgeRows): FridgeSnapshot & {
    today: string;
} {
    return {
        today: rows.today,
        locations: rows.locations.map(locationOf),
        items: rows.items.map(fridgeItemOf),
    };
}

export function groceryLineOf(row: ApiSchemas["GroceryLineRow"]): GroceryLine {
    return {
        id: row.id,
        householdId: row.household_id,
        storeId: row.store_id,
        sectionId: row.section_id,
        kind: row.kind,
        displayName: row.display_name,
        quantity: { amount: row.amount, unit: row.unit },
        foodId: row.food_id ?? null,
        checked: row.checked,
        source: row.source as GroceryLineSource,
        sourceFridgeItemId: row.source_fridge_item_id ?? null,
        note: row.note ?? null,
    };
}

export function storeOf(row: ApiSchemas["GroceryStoreRow"]): GroceryStore {
    return {
        id: row.id,
        householdId: row.household_id,
        name: row.name,
        sortOrder: row.sort_order,
    };
}

export function sectionOf(
    row: ApiSchemas["GrocerySectionRow"],
): GrocerySection {
    return {
        id: row.id,
        householdId: row.household_id,
        storeId: row.store_id,
        name: row.name,
        sortOrder: row.sort_order,
        hidden: row.hidden,
        isOther: row.is_other,
    };
}

/** The list as `listGrocery` reads it, with the household's preferences. */
export function groceryOf(rows: ApiGroceryRows): GrocerySnapshot & {
    preferences: GroceryPreferences;
} {
    return {
        stores: rows.stores.map(storeOf),
        sections: rows.sections.map(sectionOf),
        lines: rows.lines.map(groceryLineOf),
        preferences: {
            defaultStoreId: rows.preferences.default_store_id ?? null,
            useUsualStore: rows.preferences.use_usual_store,
        },
    };
}

/** One store's rules in their order, as `listStoreRules` reads them. */
export function storeRulesOf(
    rules: ApiHouseholdRules,
    householdId: string,
    storeId: string,
): StoreRule[] {
    return rules.store_rules
        .filter((rule) => rule.store_id === storeId)
        .map((rule, index) => ({
            id: rule.id,
            householdId,
            storeId,
            body: rule.body,
            sortOrder: index,
        }));
}

/** Each member's allergens, in the household's member order. */
export function allergenMembersOf(
    rules: ApiHouseholdRules,
    householdId: string,
): GroceryAllergenMember[] {
    return rules.person.map((person) => ({
        displayName: person.display_name,
        userId: person.user_id,
        allergens: person.allergens.map((row, index) => ({
            id: `${person.user_id}:${index}`,
            householdId,
            userId: person.user_id,
            allergen: row.allergen as AllergenCode,
            otherLabel: row.other_label ?? null,
        })),
    }));
}

function choiceOf(
    choice: ApiSchemas["ScoreChoiceOut"] | null | undefined,
): ScoreChoice | null {
    if (!choice) return null;
    return {
        preset: choice.preset as ScoreChoicePreset,
        weights: (choice.weights ?? null) as ScoreWeights | null,
    };
}

/** The viewer's score settings as `scoreSettingsForViewer` reads them. */
export function scoreSettingsOf(score: ApiScoreSettings): ViewerScoreSettings {
    return {
        member: choiceOf(score.member),
        householdDefault: choiceOf(score.household_default),
        weights: score.weights as ScoreWeights,
        preset: score.preset as ScoreChoicePreset,
        warnTraces: score.warn_traces,
        compareGoals: score.compare_goals,
    };
}
