import { expect, test } from "bun:test";
import {
    effectiveFood,
    mergedFoodFields,
    NO_USUAL_SCHEDULE,
    type Food,
} from "./foods.js";

const HH = "hh-merge";

test("mergedFoodFields: takes drop nutrition block when keep has none", () => {
    const keep = sampleRow({
        calories: null,
        proteinG: null,
        nutritionSource: null,
    });
    const drop = sampleRow({
        calories: 100,
        proteinG: 10,
        carbsG: 20,
        fatG: 3,
        fiberG: 2,
        sugarG: 1,
        alcoholG: null,
        caffeineMg: null,
        nutritionSource: "openfoodfacts",
    });
    const m = mergedFoodFields(keep, drop);
    expect(nutritionOf(m)).toEqual({
        calories: 100,
        proteinG: 10,
        carbsG: 20,
        fatG: 3,
        fiberG: 2,
        sugarG: 1,
        alcoholG: null,
        caffeineMg: null,
        nutritionSource: "openfoodfacts",
    });
});

test("mergedFoodFields: fills null keep saturated fat from drop", () => {
    const keep = sampleRow({
        calories: 200,
        saturatedFatG: null,
        nutritionSource: "manual",
    });
    const drop = sampleRow({
        calories: 999,
        saturatedFatG: 3.2,
        nutritionSource: "openfoodfacts",
    });
    expect(mergedFoodFields(keep, drop).saturatedFatG).toBe(3.2);
});

test("mergedFoodFields: keep sole saturated fat with drop nutrition block", () => {
    const keep = sampleRow({
        saturatedFatG: 2,
        nutritionSource: null,
    });
    const drop = sampleRow({
        calories: 400,
        proteinG: 12,
        nutritionSource: "openfoodfacts",
    });
    const merged = mergedFoodFields(keep, drop);
    expect(merged.calories).toBe(400);
    expect(merged.proteinG).toBe(12);
    expect(merged.saturatedFatG).toBe(2);
});

test("mergedFoodFields: keeps partial keep block when drop has full nutrition", () => {
    const keep = sampleRow({
        calories: 50,
        proteinG: null,
        carbsG: null,
        nutritionSource: "manual",
    });
    const drop = sampleRow({
        calories: 999,
        proteinG: 99,
        carbsG: 99,
        fatG: 99,
        fiberG: 99,
        sugarG: 99,
        alcoholG: 0,
        caffeineMg: 0,
        nutritionSource: "openfoodfacts",
    });
    const m = mergedFoodFields(keep, drop);
    expect(nutritionOf(m)).toEqual({
        calories: 50,
        proteinG: null,
        carbsG: null,
        fatG: null,
        fiberG: null,
        sugarG: null,
        alcoholG: null,
        caffeineMg: null,
        nutritionSource: "manual",
    });
});

function nutritionOf(m: Partial<Food>) {
    return {
        calories: m.calories,
        proteinG: m.proteinG,
        carbsG: m.carbsG,
        fatG: m.fatG,
        fiberG: m.fiberG,
        sugarG: m.sugarG,
        alcoholG: m.alcoholG,
        caffeineMg: m.caffeineMg,
        nutritionSource: m.nutritionSource,
    };
}

test("mergedFoodFields: fills grams factors field by field", () => {
    const keep = sampleRow({
        gramsPerEach: 50,
        gramsPerMl: null,
    });
    const drop = sampleRow({
        gramsPerEach: 60,
        gramsPerMl: 1.03,
    });
    const m = mergedFoodFields(keep, drop);
    expect(m.gramsPerEach).toBe(50);
    expect(m.gramsPerMl).toBe(1.03);
});

test("mergedFoodFields: unions allergens with keep order first", () => {
    const keep = sampleRow({ allergens: ["milk"] });
    const drop = sampleRow({ allergens: ["egg", "milk"] });
    expect(mergedFoodFields(keep, drop).allergens).toEqual(["milk", "egg"]);
});

test("mergedFoodFields: offQuality keep wins and arrays prefer keep", () => {
    const fetchedKeep = "2026-11-08T00:00:00.000Z";
    const fetchedDrop = "2026-11-07T00:00:00.000Z";
    const keep = sampleRow({
        offQuality: {
            nutriscoreGrade: null,
            novaGroup: 2,
            ecoscoreGrade: "c",
            additives: [],
            allergensTags: ["en:gluten"],
            tracesTags: null,
            ingredientsAnalysisTags: null,
            labelsTags: null,
            fetchedAt: fetchedKeep,
        },
    });
    const drop = sampleRow({
        offQuality: {
            nutriscoreGrade: "e",
            novaGroup: 4,
            ecoscoreGrade: "f",
            additives: [{ tag: "en:e250", risk: "high" }],
            allergensTags: ["en:milk"],
            tracesTags: ["en:nuts"],
            ingredientsAnalysisTags: null,
            labelsTags: ["en:organic"],
            fetchedAt: fetchedDrop,
        },
    });
    const merged = mergedFoodFields(keep, drop);
    expect(merged.offQuality?.nutriscoreGrade).toBe("e");
    expect(merged.offQuality?.novaGroup).toBe(2);
    expect(merged.offQuality?.additives).toEqual([]);
    expect(merged.offQuality?.allergensTags).toEqual(["en:gluten"]);
    expect(merged.offQuality?.tracesTags).toEqual(["en:nuts"]);
    expect(merged.offQuality?.fetchedAt).toBe(fetchedKeep);
});

test("mergedFoodFields: replaces empty default unit only", () => {
    const keep = sampleRow({ defaultUnit: "   " });
    const drop = sampleRow({ defaultUnit: "g" });
    expect(mergedFoodFields(keep, drop).defaultUnit).toBe("g");
    const k2 = sampleRow({ defaultUnit: "each" });
    const d2 = sampleRow({ defaultUnit: "g" });
    expect(mergedFoodFields(k2, d2).defaultUnit).toBe("each");
});
function sampleRow(over: Partial<Food>): Food {
    const now = "2026-01-01T00:00:00.000Z";
    return {
        id: "id",
        householdId: HH,
        kind: "food",
        name: "N",
        normalizedName: "n",
        brand: null,
        defaultUnit: "g",
        gramsPerEach: null,
        gramsPerMl: null,
        serving: null,
        nutritionBasis: null,
        calories: null,
        proteinG: null,
        carbsG: null,
        fatG: null,
        fiberG: null,
        sugarG: null,
        saturatedFatG: null,
        alcoholG: null,
        caffeineMg: null,
        nutritionSource: null,
        offNutrientLevels: null,
        allergens: [],
        offSourceId: null,
        genericFoodId: null,
        usualProductId: null,
        usualStoreId: null,
        usualAmount: null,
        ...NO_USUAL_SCHEDULE,
        usualAddedAt: null,
        offQuality: null,
        createdBy: null,
        archivedAt: null,
        createdAt: now,
        updatedAt: now,
        ...over,
    };
}
const HALF_AND_HALF_SERVING = {
    label: "1 portion (30 ml)",
    amount: 30,
    unit: "ml",
} as const;

test("mergedFoodFields: the nutrition block carries its basis and serving", () => {
    const keep = sampleRow({
        name: "Half and half",
        calories: null,
        nutritionSource: null,
    });
    const drop = sampleRow({
        calories: 133.33,
        nutritionBasis: "100ml",
        serving: { ...HALF_AND_HALF_SERVING },
        nutritionSource: "openfoodfacts",
    });
    const merged = mergedFoodFields(keep, drop);
    expect(merged.calories).toBe(133.33);
    expect(merged.nutritionBasis).toBe("100ml");
    expect(merged.serving).toEqual(HALF_AND_HALF_SERVING);
});

test("mergedFoodFields: keep's own basis stays and drop's saturated fat per another basis is not mixed in", () => {
    const keep = sampleRow({
        calories: 120,
        saturatedFatG: null,
        nutritionBasis: null,
        nutritionSource: "manual",
    });
    const drop = sampleRow({
        calories: 133.33,
        saturatedFatG: 6.67,
        nutritionBasis: "100ml",
        nutritionSource: "openfoodfacts",
        serving: { ...HALF_AND_HALF_SERVING },
    });
    const merged = mergedFoodFields(keep, drop);
    expect(merged.calories).toBe(120);
    expect(merged.nutritionBasis).toBeNull();
    expect(merged.saturatedFatG).toBeNull();
    // Keep's per-100 g block cannot carry drop's ml serving.
    expect(merged.serving).toBeNull();
});

test("mergedFoodFields: same basis still fills saturated fat; null and 100g count as the same", () => {
    const keep = sampleRow({
        calories: 200,
        saturatedFatG: null,
        nutritionBasis: null,
    });
    const drop = sampleRow({
        calories: 999,
        saturatedFatG: 3.2,
        nutritionBasis: "100g",
    });
    const merged = mergedFoodFields(keep, drop);
    expect(merged.saturatedFatG).toBe(3.2);
    expect(merged.nutritionBasis).toBeNull();
});

test("mergedFoodFields: keep's serving wins over drop's", () => {
    const keep = sampleRow({
        calories: 120,
        nutritionBasis: "100ml",
        serving: { label: "1 cup", amount: 240, unit: "ml" },
    });
    const drop = sampleRow({
        calories: 133.33,
        nutritionBasis: "100ml",
        serving: { ...HALF_AND_HALF_SERVING },
    });
    expect(mergedFoodFields(keep, drop).serving).toEqual({
        label: "1 cup",
        amount: 240,
        unit: "ml",
    });
});

test("effectiveFood: the usual product's nutrition block brings its basis", () => {
    const plain = sampleRow({
        id: "plain",
        name: "Cream",
        usualProductId: "prod",
        saturatedFatG: 1,
    });
    const product = sampleRow({
        id: "prod",
        name: "Half & Half",
        genericFoodId: "plain",
        calories: 133.33,
        nutritionBasis: "100ml",
        saturatedFatG: null,
    });
    const effective = effectiveFood(
        plain,
        new Map([
            [plain.id, plain],
            [product.id, product],
        ]),
    );
    expect(effective.calories).toBe(133.33);
    expect(effective.nutritionBasis).toBe("100ml");
    // The plain food's saturated fat is per 100 g: not mixed into a 100 ml block.
    expect(effective.saturatedFatG).toBeNull();
});
