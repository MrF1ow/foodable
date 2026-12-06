import type { Meal, MealItem } from "./nutrition.js";

export function todayEditSheetId(mealId: string): string {
    return `fd-edit-meal-${mealId}`;
}

export type EditItemQuantity = {
    value: number;
    unit: string;
    mode: "portions" | "amount";
};

/** Stepper display value and unit for a meal_items row. */
/**
 * Recipe rows step in portions. So does a row whose recipe (or food) was
 * deleted after logging: `on delete set null` clears the reference but keeps
 * `portions`, and with no amount there is nothing else to scale by.
 */
function editsByPortions(
    item: Pick<MealItem, "recipe_id" | "food_id" | "amount">,
): boolean {
    return (
        item.recipe_id != null || (item.food_id == null && item.amount == null)
    );
}

export function editItemQuantity(item: MealItem): EditItemQuantity {
    if (editsByPortions(item)) {
        const portions = item.portions ?? 1;
        return { value: portions, unit: "portion(s)", mode: "portions" };
    }
    const amount = item.amount ?? 1;
    const unit = item.unit?.trim() || "g";
    return { value: amount, unit, mode: "amount" };
}
export function mealLocalTimeValue(
    loggedAt: string,
    _day: string,
    tz: string,
): string {
    const d = new Date(loggedAt);
    const fmt = new Intl.DateTimeFormat("en-GB", {
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
        timeZone: tz,
    });
    const parts = fmt.formatToParts(d);
    let hour = "00";
    let minute = "00";
    for (const p of parts) {
        if (p.type === "hour") hour = p.value;
        if (p.type === "minute") minute = p.value;
    }
    return `${hour}:${minute}`;
}
export type MacroTileValues = {
    calories: number | null;
    protein_g: number | null;
    carbs_g: number | null;
    fat_g: number | null;
};

function scaleNullable(value: number | null, factor: number): number | null {
    if (value == null || !Number.isFinite(value)) return null;
    return value * factor;
}
/** What a quick or free-text meal was last saved at; null or unusable is 1. */
export function mealServings(meal: Pick<Meal, "servings">): number {
    const s = meal.servings;
    return s != null && Number.isFinite(s) && s > 0 ? s : 1;
}
export function itemMacrosAtAmount(
    item: Pick<
        MealItem,
        | "amount"
        | "portions"
        | "recipe_id"
        | "food_id"
        | "calories"
        | "protein_g"
        | "carbs_g"
        | "fat_g"
        | "fiber_g"
        | "sugar_g"
        | "alcohol_g"
        | "caffeine_mg"
    >,
    amount: number,
): MacroTileValues & {
    fiber_g: number | null;
    sugar_g: number | null;
    alcohol_g: number | null;
    caffeine_mg: number | null;
} {
    const base = editsByPortions(item) ? (item.portions ?? 1) : item.amount;
    if (base == null || !Number.isFinite(base) || base <= 0) {
        return {
            calories: item.calories,
            protein_g: item.protein_g,
            carbs_g: item.carbs_g,
            fat_g: item.fat_g,
            fiber_g: item.fiber_g,
            sugar_g: item.sugar_g,
            alcohol_g: item.alcohol_g,
            caffeine_mg: item.caffeine_mg,
        };
    }
    const factor = amount / base;
    return {
        calories:
            item.calories == null ? null : Math.round(item.calories * factor),
        protein_g: scaleNullable(item.protein_g, factor),
        carbs_g: scaleNullable(item.carbs_g, factor),
        fat_g: scaleNullable(item.fat_g, factor),
        fiber_g: scaleNullable(item.fiber_g, factor),
        sugar_g: scaleNullable(item.sugar_g, factor),
        alcohol_g: scaleNullable(item.alcohol_g, factor),
        caffeine_mg: scaleNullable(item.caffeine_mg, factor),
    };
}

export function sumMacroTiles(
    parts: readonly MacroTileValues[],
): MacroTileValues {
    let calories = 0;
    let calKnown = false;
    let protein = 0;
    let proteinKnown = false;
    let carbs = 0;
    let carbsKnown = false;
    let fat = 0;
    let fatKnown = false;
    for (const p of parts) {
        if (p.calories != null) {
            calories += p.calories;
            calKnown = true;
        }
        if (p.protein_g != null) {
            protein += p.protein_g;
            proteinKnown = true;
        }
        if (p.carbs_g != null) {
            carbs += p.carbs_g;
            carbsKnown = true;
        }
        if (p.fat_g != null) {
            fat += p.fat_g;
            fatKnown = true;
        }
    }
    return {
        calories: calKnown ? Math.round(calories) : null,
        protein_g: proteinKnown ? Math.round(protein * 10) / 10 : null,
        carbs_g: carbsKnown ? Math.round(carbs * 10) / 10 : null,
        fat_g: fatKnown ? Math.round(fat * 10) / 10 : null,
    };
}
