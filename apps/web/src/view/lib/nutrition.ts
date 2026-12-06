// The nutrition rows the web renders, as the api's views send them (the
// `meals`, `meal_items`, `nutrition_goals`, `water_entries` and
// `weight_entries` columns). Types and limits only: the api writes them.

export interface Meal {
    id: string;
    user_id: string;
    logged_at: string;
    meal_type: string | null;
    description: string;
    calories: number | null;
    protein_g: number | null;
    carbs_g: number | null;
    fat_g: number | null;
    // Total sugars (not added sugar); alcohol is pure ethanol in grams.
    fiber_g: number | null;
    sugar_g: number | null;
    alcohol_g: number | null;
    // MILLIGRAMS, unlike every other nutrient here — labels and guidelines are
    // all stated in mg, so the unit rides in the name at every layer.
    // Contributes no energy: never feed this into a kcal derivation.
    caffeine_mg: number | null;
    // What a quick or free-text meal was last saved at in the edit sheet. The
    // totals above already include it, so one serving is totals / servings.
    // Null reads as 1. Optional in the type so hand-built meals need not name
    // it; every row read from the database carries it.
    servings?: number | null;
    notes: string | null;
    idempotency_key: string | null;
    items?: MealItem[];
}

export interface MealItem {
    id: string;
    meal_id: string;
    user_id: string;
    household_id: string | null;
    food_id: string | null;
    recipe_id: string | null;
    label: string;
    amount: number | null;
    unit: string | null;
    grams: number | null;
    portions: number | null;
    calories: number | null;
    protein_g: number | null;
    carbs_g: number | null;
    fat_g: number | null;
    fiber_g: number | null;
    sugar_g: number | null;
    alcohol_g: number | null;
    caffeine_mg: number | null;
    sort_order: number;
    created_at: string;
}

export interface NutritionGoals {
    user_id: string;
    daily_calories: number | null;
    daily_protein_g: number | null;
    daily_carbs_g: number | null;
    daily_fat_g: number | null;
    daily_fiber_g: number | null;
    // Total sugars, and pure ethanol. Both are ceilings ("stay under"), unlike
    // every other goal here, which is a floor — see formatGoalLine in mcp.ts.
    daily_sugar_g: number | null;
    daily_alcohol_g: number | null;
    // Milligrams, and a ceiling too — 0 means "none". numeric(7,2) in the DB,
    // since mg targets run three orders larger than the gram ones above.
    daily_caffeine_mg: number | null;
    daily_water_ml: number | null;
    target_weight_g: number | null;
    // The name a member gives their goals ("Recomp"), a short note, and the
    // calendar day the targets were last set (YYYY-MM-DD, in the member's
    // timezone). Null means never given, never an empty string. Optional in
    // the type so the many hand-built goal literals (fixtures, the preview,
    // the Today page's sample) need not name them; every row read from the
    // database carries all three.
    goal_name?: string | null;
    goal_note?: string | null;
    goals_set_on?: string | null;
    updated_at: string;
}

export interface NutritionGoalsInput {
    daily_calories?: number | null;
    daily_protein_g?: number | null;
    daily_carbs_g?: number | null;
    daily_fat_g?: number | null;
    daily_fiber_g?: number | null;
    daily_sugar_g?: number | null;
    daily_alcohol_g?: number | null;
    daily_caffeine_mg?: number | null;
    daily_water_ml?: number | null;
    target_weight_g?: number | null;
    /** Omitted keeps the stored value; null clears it. */
    goal_name?: string | null;
    goal_note?: string | null;
    goals_set_on?: string | null;
}

export interface WaterEntry {
    id: string;
    user_id: string;
    amount_ml: number;
    logged_at: string;
    notes: string | null;
    created_at: string;
    idempotency_key: string | null;
}
/** The largest calories a meal may carry (the api's bulk import limit too). */
export const MAX_CALORIES = 20_000;
/** The largest grams of one macro a meal may carry. */
export const MAX_MACRO_G = 5_000;
