import { normalizeFoodName } from "./foods.js";

export class MealItemsError extends Error {
    readonly code: "meal_items" | "recipe_unverified";

    constructor(
        message: string,
        code: "meal_items" | "recipe_unverified" = "meal_items",
    ) {
        super(message);
        this.name = "MealItemsError";
        this.code = code;
    }
}

export type MealItemSpec = {
    foodId?: string | null;
    recipeId?: string | null;
    name?: string | null;
    amount?: number | null;
    unit?: string | null;
    portions?: number | null;
    newFood?: boolean;
    /**
     * The snapshot this item was logged with, when the spec re-creates an
     * existing item (Again, an amount edit). It is only the
     * fallback for a unit the food cannot scale: the figures that were logged
     * are the truth then, rescaled by the amount ratio.
     */
    logged?: LoggedItemFigures | null;
};

export type MealNutrients = {
    calories: number | null;
    protein_g: number | null;
    carbs_g: number | null;
    fat_g: number | null;
    fiber_g: number | null;
    sugar_g: number | null;
    alcohol_g: number | null;
    caffeine_mg: number | null;
};

export type LoggedItemFigures = MealNutrients & {
    amount: number | null;
    unit: string | null;
    grams: number | null;
};

export type MealItemSnapshot = MealNutrients & {
    foodId: string | null;
    recipeId: string | null;
    label: string;
    amount: number | null;
    unit: string | null;
    grams: number | null;
    portions: number | null;
    sortOrder: number;
    unknown: boolean;
};
export function itemListDigest(specs: MealItemSpec[]): string {
    const rows = specs.map((spec) => ({
        food_id: spec.foodId?.trim() ?? "",
        recipe_id: spec.recipeId?.trim() ?? "",
        name: (spec.name ?? "").trim().toLowerCase(),
        amount: spec.amount ?? "",
        unit: (spec.unit ?? "").trim().toLowerCase(),
        portions: spec.portions ?? "",
    }));
    return JSON.stringify(rows);
}

export function descriptionFromItems(items: MealItemSnapshot[]): string {
    return items
        .map((item) => {
            if (item.portions != null) {
                return `${item.portions} portion${item.portions === 1 ? "" : "s"} ${item.label}`;
            }
            if (item.amount != null && item.unit) {
                return `${item.amount} ${item.unit} ${item.label}`;
            }
            return item.label;
        })
        .join(" + ");
}
export type RelogStoredItem = MealNutrients & {
    food_id: string | null;
    recipe_id: string | null;
    label: string;
    amount: number | null;
    unit: string | null;
    grams: number | null;
    portions: number | null;
    /** The api's word that a person typed this item's figures (a quick log). */
    typed_totals?: boolean;
};
/**
 * A meal whose one item is a quick log's: the figures were typed, the item only
 * names the food they were filed under. It reads as the meal it was, as a meal
 * logged with totals alone does.
 */
export function isTypedTotalsMeal(items: readonly object[]): boolean {
    return (
        items.length === 1 &&
        (items[0] as { typed_totals?: unknown }).typed_totals === true
    );
}
function specFromStoredItem(item: RelogStoredItem): MealItemSpec {
    if (item.recipe_id) {
        return {
            recipeId: item.recipe_id,
            name: item.label,
            portions: item.portions ?? 1,
        };
    }
    if (item.food_id) {
        return {
            foodId: item.food_id,
            name: item.label,
            amount: item.amount ?? 1,
            unit: item.unit?.trim() || "g",
            logged: item,
        };
    }
    return {
        name: item.label,
        amount: item.amount ?? 1,
        unit: item.unit?.trim() || "g",
    };
}
/** Distinctness key for recent meal history (food set or normalized text). */
export function recentLogDistinctKey(meal: {
    description: string;
    items?: readonly RelogStoredItem[];
}): string {
    const items = meal.items ?? [];
    const textKey = `text:${normalizeFoodName(meal.description)}`;
    if (items.length === 0) {
        return textKey;
    }
    if (isTypedTotalsMeal(items)) {
        return textKey;
    }
    const specs = items.map(specFromStoredItem);
    specs.sort((a, b) => {
        const key = (s: MealItemSpec) =>
            [
                s.foodId ?? "",
                s.recipeId ?? "",
                (s.name ?? "").toLowerCase(),
                String(s.amount ?? ""),
                (s.unit ?? "").toLowerCase(),
                String(s.portions ?? ""),
            ].join("\0");
        return key(a).localeCompare(key(b));
    });
    return `items:${itemListDigest(specs)}`;
}
