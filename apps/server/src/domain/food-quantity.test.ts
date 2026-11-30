import { test, expect } from "bun:test";
import {
    fromGrams,
    missingGramsReason,
    missingNutritionScaleGap,
    nutritionScaleAmount,
    storedFoodUnit,
    toGrams,
} from "./food-quantity.js";

const egg = { gramsPerEach: 50, gramsPerMl: null };
const milk = { gramsPerEach: null, gramsPerMl: 1.03 };

test("3 each at 50 g each is 150 g", () => {
    expect(toGrams({ amount: 3, unit: "each" }, egg)).toBe(150);
});

test("1 cup of milk at 1.03 g/ml is about 247 g (240 ml cup)", () => {
    // FDA labeling cup is 240 ml (existing ML_PER_CUP). 240 × 1.03 = 247.2.
    // A US customary cup (236.588 ml) would be about 244 g.
    expect(toGrams({ amount: 1, unit: "cup" }, milk)).toBeCloseTo(247.2, 1);
});

test("each without a factor is null", () => {
    expect(
        toGrams(
            { amount: 2, unit: "each" },
            { gramsPerEach: null, gramsPerMl: null },
        ),
    ).toBeNull();
    expect(toGrams({ amount: 2, unit: "each" }, null)).toBeNull();
});

test("volume without density is null, never a guess", () => {
    expect(toGrams({ amount: 1, unit: "cup" }, egg)).toBeNull();
    expect(toGrams({ amount: 100, unit: "ml" }, null)).toBeNull();
});

test("mass converts without a food row", () => {
    expect(toGrams({ amount: 48, unit: "oz" }, null)).toBe(1360.8);
    expect(toGrams({ amount: 1, unit: "lb" }, egg)).toBe(453.6);
});

test("unknown or non-finite units do not convert", () => {
    expect(toGrams({ amount: 1, unit: "roll" }, egg)).toBeNull();
    expect(toGrams({ amount: Number.NaN, unit: "g" }, egg)).toBeNull();
});

test("fromGrams inverts toGrams in the need unit", () => {
    expect(fromGrams(150, "each", egg)).toBe(3);
    expect(fromGrams(247.2, "cup", milk)).toBeCloseTo(1, 1);
});

test("missingGramsReason names the factor that is absent", () => {
    expect(
        missingGramsReason(
            "Eggs",
            { unit: "each" },
            {
                gramsPerEach: null,
                gramsPerMl: null,
            },
        ),
    ).toBe("Eggs: set grams per each");
    expect(missingGramsReason("Milk", { unit: "cup" }, egg)).toBe(
        "Milk: set grams per millilitre",
    );
    expect(missingGramsReason("Eggs", { unit: "g" }, null)).toBeNull();
});

test("storedFoodUnit prefers an explicit unit then the food default", () => {
    expect(storedFoodUnit("each", { defaultUnit: "g" })).toBe("each");
    expect(storedFoodUnit("  ", { defaultUnit: "cup" })).toBe("cup");
    expect(storedFoodUnit(undefined, { defaultUnit: "g" })).toBe("g");
});

test("per-100 ml scaling: ml is direct, g and each go through grams per ml", () => {
    const oil = {
        gramsPerMl: 0.92,
        gramsPerEach: 46,
        nutritionBasis: "100ml" as const,
    };
    expect(nutritionScaleAmount({ amount: 100, unit: "ml" }, oil)).toBe(100);
    // 92 g at 0.92 g/ml is 100 ml, not 92.
    expect(nutritionScaleAmount({ amount: 92, unit: "g" }, oil)).toBe(100);
    expect(nutritionScaleAmount({ amount: 2, unit: "each" }, oil)).toBe(100);
    expect(nutritionScaleAmount({ amount: 1, unit: "cup" }, oil)).toBe(240);
});

test("per-100 ml scaling never assumes 1 g = 1 ml", () => {
    const noDensity = {
        gramsPerMl: null,
        gramsPerEach: 330,
        nutritionBasis: "100ml" as const,
    };
    expect(
        nutritionScaleAmount({ amount: 100, unit: "g" }, noDensity),
    ).toBeNull();
    expect(
        nutritionScaleAmount({ amount: 1, unit: "each" }, noDensity),
    ).toBeNull();
    expect(nutritionScaleAmount({ amount: 250, unit: "ml" }, noDensity)).toBe(
        250,
    );
    // Per 100 g stays grams.
    expect(
        nutritionScaleAmount(
            { amount: 3, unit: "each" },
            { gramsPerMl: null, gramsPerEach: 50, nutritionBasis: "100g" },
        ),
    ).toBe(150);
});

const perMl100 = (gramsPerMl: number | null, gramsPerEach: number | null) => ({
    nutritionBasis: "100ml" as const,
    gramsPerMl,
    gramsPerEach,
});

test("missingNutritionScaleGap is missingGramsGap for a per-100 g food", () => {
    expect(missingNutritionScaleGap("Honey", { unit: "ml" }, egg)).toEqual({
        reason: "missing_grams_per_ml",
        message: "Honey: set grams per millilitre",
    });
    expect(missingNutritionScaleGap("Milk", { unit: "ml" }, milk)).toBeNull();
});

test("missingNutritionScaleGap needs no density to measure a per-100 ml food in ml", () => {
    expect(
        missingNutritionScaleGap("Oil", { unit: "ml" }, perMl100(null, null)),
    ).toBeNull();
    expect(
        missingNutritionScaleGap("Oil", { unit: "cup" }, perMl100(null, null)),
    ).toBeNull();
});

test("missingNutritionScaleGap asks for a density when a per-100 ml food is in grams or each", () => {
    expect(
        missingNutritionScaleGap("Oil", { unit: "g" }, perMl100(null, null)),
    ).toEqual({
        reason: "missing_grams_per_ml",
        message: "Oil: set grams per millilitre",
    });
    expect(
        missingNutritionScaleGap("Oil", { unit: "g" }, perMl100(0.92, null)),
    ).toBeNull();
    // Each needs both factors; with grams per each but no density it is the density missing.
    expect(
        missingNutritionScaleGap("Oil", { unit: "each" }, perMl100(null, 20)),
    ).toEqual({
        reason: "missing_grams_per_ml",
        message: "Oil: set grams per millilitre",
    });
    expect(
        missingNutritionScaleGap("Oil", { unit: "each" }, perMl100(0.92, 20)),
    ).toBeNull();
});

test("missingNutritionScaleGap reports a missing grams per each for a per-100 ml food", () => {
    expect(
        missingNutritionScaleGap("Oil", { unit: "each" }, perMl100(0.92, null)),
    ).toEqual({
        reason: "missing_grams_per_each",
        message: "Oil: set grams per each",
    });
});

test("missingNutritionScaleGap flags an unknown unit", () => {
    expect(
        missingNutritionScaleGap("Oil", { unit: "dash" }, perMl100(0.92, 20)),
    ).toEqual({ reason: "unknown_unit", message: "Oil: unknown unit" });
});
