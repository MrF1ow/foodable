import {
    convertQuantity,
    dimensionOf,
    isQuantityUnit,
    type Quantity,
    type QuantityUnit,
} from "./quantity.js";

export type FoodQuantityFactors = {
    gramsPerEach: number | null;
    gramsPerMl: number | null;
    genericFoodId?: string | null;
    /**
     * The numbers in use are one serving's (a quick log's own, as the api's
     * `per_serving` says): only "each" scales them, by the count, and no
     * weight or volume is an amount of them. Nothing converts between "each"
     * and a weight either, so the weight per piece a food holds is not read.
     * The api's rule is `nutrition_scale_amount` in `core/quantity.py`.
     */
    perServing?: boolean;
};

/** The words of a gap for a food with no numbers, as the api words it. */
const NO_NUTRITION_GAP = "no nutrition — add it, or pick a usual product";

/** Family id of a food reference: the plain food's id for a product, else the id itself. */
export function familyIdOf(
    foodId: string,
    foodsById: ReadonlyMap<string, { genericFoodId?: string | null }>,
): string {
    return foodsById.get(foodId)?.genericFoodId ?? foodId;
}

function roundAmount(amount: number): number {
    return Math.round(amount * 10) / 10;
}

function asQuantity(
    quantity: { amount: number; unit: string },
    unit: QuantityUnit,
): Quantity {
    return { amount: quantity.amount, unit } as Quantity;
}

/**
 * Convert a food quantity to grams. Mass converts directly. Volume needs
 * `gramsPerMl`. Count needs `gramsPerEach`. A missing factor returns null —
 * unknown is never treated as zero.
 */
export function toGrams(
    quantity: { amount: number; unit: string },
    food: FoodQuantityFactors | null | undefined,
): number | null {
    if (!Number.isFinite(quantity.amount)) return null;
    if (!isQuantityUnit(quantity.unit)) return null;
    const dim = dimensionOf(quantity.unit);
    if (dim === "mass") {
        return convertQuantity(asQuantity(quantity, quantity.unit), "g").amount;
    }
    if (dim === "volume") {
        const density = food?.gramsPerMl;
        if (density == null || !(density > 0)) return null;
        const ml = convertQuantity(
            asQuantity(quantity, quantity.unit),
            "ml",
        ).amount;
        return roundAmount(ml * density);
    }
    // A serving's numbers have no weight per piece to convert a count by.
    if (food?.perServing) return null;
    const gramsPerEach = food?.gramsPerEach;
    if (gramsPerEach == null || !(gramsPerEach > 0)) return null;
    return roundAmount(quantity.amount * gramsPerEach);
}

/**
 * The amount a food's per-100 nutrition scales by. For a food whose columns
 * are per 100 ml that is millilitres: a volume is that many ml directly, and
 * a mass or count turns into ml only through the food's own `gramsPerMl`
 * (grams ÷ density), never a guessed 1 g = 1 ml. Everything else scales by
 * grams, as `toGrams` resolves them. Null when a factor is missing.
 */
export function nutritionScaleAmount(
    quantity: { amount: number; unit: string },
    food:
        | (FoodQuantityFactors & { nutritionBasis?: "100g" | "100ml" | null })
        | null
        | undefined,
): number | null {
    if (food?.perServing) {
        if (!Number.isFinite(quantity.amount) || quantity.unit !== "each") {
            return null;
        }
        return roundAmount(quantity.amount * 100);
    }
    if (food?.nutritionBasis !== "100ml") return toGrams(quantity, food);
    if (!Number.isFinite(quantity.amount)) return null;
    if (!isQuantityUnit(quantity.unit)) return null;
    if (dimensionOf(quantity.unit) === "volume") {
        return roundAmount(
            convertQuantity(asQuantity(quantity, quantity.unit), "ml").amount,
        );
    }
    const grams = toGrams(quantity, food);
    const density = food.gramsPerMl;
    if (grams == null || density == null || !(density > 0)) return null;
    return roundAmount(grams / density);
}

/** Convert grams back into `unit` when that unit can be resolved for `food`. */
export function fromGrams(
    grams: number,
    unit: string,
    food: FoodQuantityFactors | null | undefined,
): number | null {
    if (!Number.isFinite(grams)) return null;
    const one = toGrams({ amount: 1, unit }, food);
    if (one == null || one === 0) return null;
    return roundAmount(grams / one);
}

export type GramsGapReason =
    | "unknown_unit"
    | "missing_grams_per_each"
    | "missing_grams_per_ml"
    | "no_nutrition";

export function missingGramsGap(
    displayName: string,
    quantity: { unit: string },
    food: FoodQuantityFactors | null | undefined,
): { reason: GramsGapReason; message: string } | null {
    if (!isQuantityUnit(quantity.unit)) {
        return {
            reason: "unknown_unit",
            message: `${displayName}: unknown unit`,
        };
    }
    const dim = dimensionOf(quantity.unit);
    if (dim === "mass") return null;
    if (toGrams({ amount: 1, unit: quantity.unit }, food) != null) return null;
    if (dim === "count") {
        return {
            reason: "missing_grams_per_each",
            message: `${displayName}: set grams per each`,
        };
    }
    return {
        reason: "missing_grams_per_ml",
        message: `${displayName}: set grams per millilitre`,
    };
}

/**
 * The gap that stops a food's per-100 nutrition from scaling by `quantity`.
 * A per-100 g food scales by grams, so it is `missingGramsGap`. A per-100 ml
 * food scales by millilitres (`nutritionScaleAmount`): a volume needs no
 * density, a mass or count needs the food's own `gramsPerMl`.
 */
export function missingNutritionScaleGap(
    displayName: string,
    quantity: { unit: string },
    food:
        | (FoodQuantityFactors & { nutritionBasis?: "100g" | "100ml" | null })
        | null
        | undefined,
): { reason: GramsGapReason; message: string } | null {
    if (food?.perServing) {
        // The numbers are one serving's: "each" counts, and a weight or volume of
        // them is the gap a food with no numbers gives, never grams to set.
        if (!isQuantityUnit(quantity.unit)) {
            return {
                reason: "unknown_unit",
                message: `${displayName}: unknown unit`,
            };
        }
        if (quantity.unit === "each") return null;
        return {
            reason: "no_nutrition",
            message: `${displayName}: ${NO_NUTRITION_GAP}`,
        };
    }
    if (food?.nutritionBasis !== "100ml") {
        return missingGramsGap(displayName, quantity, food);
    }
    if (!isQuantityUnit(quantity.unit)) {
        return {
            reason: "unknown_unit",
            message: `${displayName}: unknown unit`,
        };
    }
    if (
        nutritionScaleAmount({ amount: 1, unit: quantity.unit }, food) != null
    ) {
        return null;
    }
    return (
        missingGramsGap(displayName, quantity, food) ?? {
            reason: "missing_grams_per_ml",
            message: `${displayName}: set grams per millilitre`,
        }
    );
}
