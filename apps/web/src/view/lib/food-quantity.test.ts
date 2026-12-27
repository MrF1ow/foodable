import { test, expect } from "bun:test";
import {
    fromGrams,
    missingNutritionScaleGap,
    nutritionScaleAmount,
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

// ---- numbers that are one serving's (a quick log's own numbers in use)

const burrito = (over: Record<string, unknown> = {}) => ({
    gramsPerEach: null as number | null,
    gramsPerMl: null as number | null,
    nutritionBasis: null as "100g" | "100ml" | null,
    perServing: true,
    ...over,
});

test("a per-serving food's each is the count times its numbers, whatever weight it holds", () => {
    for (const gramsPerEach of [null, 100, 340]) {
        const food = burrito({ gramsPerEach });
        expect(nutritionScaleAmount({ amount: 2, unit: "each" }, food)).toBe(
            200,
        );
        expect(nutritionScaleAmount({ amount: 0.25, unit: "each" }, food)).toBe(
            25,
        );
        expect(nutritionScaleAmount({ amount: 1, unit: "each" }, food)).toBe(
            100,
        );
    }
});

test("a per-serving food has no amount in a weight, a volume or an unknown unit", () => {
    for (const nutritionBasis of ["100g", "100ml", null] as const) {
        const food = burrito({
            gramsPerEach: 340,
            gramsPerMl: 1.03,
            nutritionBasis,
        });
        for (const unit of [
            "g",
            "kg",
            "oz",
            "lb",
            "ml",
            "l",
            "tsp",
            "cup",
            "pint",
            "serving",
            "bunch",
            "",
            "Each",
        ]) {
            expect(
                nutritionScaleAmount({ amount: 300, unit }, food),
            ).toBeNull();
        }
        // The same food read as any other converts by what it holds.
        expect(
            nutritionScaleAmount(
                { amount: 300, unit: "g" },
                { ...food, perServing: false },
            ),
        ).not.toBeNull();
    }
});

test("a per-serving food converts nothing between each and a weight", () => {
    const weighed = burrito({ gramsPerEach: 340 });
    expect(toGrams({ amount: 2, unit: "each" }, weighed)).toBeNull();
    expect(fromGrams(680, "each", weighed)).toBeNull();
    expect(
        toGrams({ amount: 2, unit: "each" }, { ...weighed, perServing: false }),
    ).toBe(680);
    expect(toGrams({ amount: 300, unit: "g" }, weighed)).toBe(300);
});

test("a per-serving food's gap is no nutrition for a weight or a volume, none for each", () => {
    const food = burrito({ gramsPerEach: 340, gramsPerMl: 1.03 });
    expect(
        missingNutritionScaleGap("Burrito", { unit: "each" }, food),
    ).toBeNull();
    for (const unit of ["g", "ml", "cup", "lb"]) {
        expect(missingNutritionScaleGap("Burrito", { unit }, food)).toEqual({
            reason: "no_nutrition",
            message: "Burrito: no nutrition — add it, or pick a usual product",
        });
    }
    expect(missingNutritionScaleGap("Burrito", { unit: "roll" }, food)).toEqual(
        {
            reason: "unknown_unit",
            message: "Burrito: unknown unit",
        },
    );
    // Not for a food whose numbers are per 100 g: it asks for what it lacks.
    expect(
        missingNutritionScaleGap(
            "Burrito",
            { unit: "each" },
            { ...food, gramsPerEach: null, perServing: false },
        ),
    ).toEqual({
        reason: "missing_grams_per_each",
        message: "Burrito: set grams per each",
    });
});
