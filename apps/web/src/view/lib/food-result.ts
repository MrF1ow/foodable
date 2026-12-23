// An Open Food Facts hit as the api's food lookups return it, and the barcode
// rule every form applies. Types and pure checks only: the api looks foods up.

export const SOURCE_OFF = "openfoodfacts" as const;

/** What a `per_100` block (and a food's stored nutrition) is measured per. */
export type NutritionBasis = "100g" | "100ml";

/**
 * Open Food Facts' per-100 values (`*_100g` keys), whatever the top-level
 * fields of the hit are per. Null when OFF has no value. `alcohol_g` is always
 * null here: OFF reports alcohol as % vol, which cannot become grams per 100
 * without a density (see resolveAlcoholGrams).
 */
export interface FoodPer100 {
    calories: number | null;
    protein_g: number | null;
    carbs_g: number | null;
    fat_g: number | null;
    fiber_g: number | null;
    sugar_g: number | null;
    saturated_fat_g: number | null;
    alcohol_g: number | null;
}

export interface FoodResult {
    name: string;
    brand: string | null;
    serving: string | null; // human label for the basis of the macros below
    /** The serving as printed on the pack, even when the macros below are per 100. */
    serving_size?: string | null;
    serving_quantity?: number | null;
    serving_quantity_unit?: string | null;
    calories: number | null;
    protein_g: number | null;
    carbs_g: number | null;
    fat_g: number | null;
    fiber_g: number | null;
    sugar_g: number | null; // TOTAL sugars, incl. naturally occurring
    saturated_fat_g?: number | null;
    /**
     * Per-100 values from a fresh OFF normalization; absent on older cache
     * rows, and null on one OFF no longer returns (see
     * stampLegacyCacheNutrientLevels).
     */
    per_100?: FoodPer100 | null;
    /** Whether `per_100` is per 100 g or per 100 ml (OFF's `nutrition_data_per`). */
    nutrition_basis?: NutritionBasis;
    nutrient_levels?: Record<string, string> | null;
    alcohol_g: number | null; // pure ethanol; often null — see resolveAlcoholGrams
    // Open Food Facts' own quality scores. Both are null when OFF hasn't
    // computed one — a real gap (missing category or nutrition data on OFF's
    // side, e.g. water, coffee, baby food), not a lookup failure — so unlike
    // fiber/sugar we don't advise the caller to estimate a replacement.
    nutriscore_grade: "a" | "b" | "c" | "d" | "e" | null;
    nova_group: 1 | 2 | 3 | 4 | null; // processing classification, 1=least to 4=ultra-processed
    /**
     * The viewer's badge for the hit, as the api scored it: 0 to 100 or null,
     * and its machine label. Absent on a hit the api did not score.
     */
    score?: number | null;
    score_label?: string;
    source: string; // stable id, e.g. "off:737628064502"
    source_name: typeof SOURCE_OFF;
    barcode: string;
    allergens?: string[];
    allergens_tags?: unknown;
}
