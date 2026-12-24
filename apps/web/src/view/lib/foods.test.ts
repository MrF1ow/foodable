import { test, expect } from "bun:test";
import type { FoodResult } from "./food-result.js";
import {
    catalogNutritionFromOff,
    foodFromRow,
    isUsualGroceryLine,
    matchFoodsByWords,
    newFood,
    normalizeFoodName,
} from "./foods.js";

const HH = "hh-1";

function off(
    over: Partial<FoodResult> & Pick<FoodResult, "name" | "barcode">,
): FoodResult {
    return {
        brand: null,
        serving: "100 g",
        calories: 98,
        protein_g: 11,
        carbs_g: 3,
        fat_g: 4.3,
        fiber_g: 0,
        sugar_g: 3,
        alcohol_g: null,
        nutriscore_grade: null,
        nova_group: null,
        source: `off:${over.barcode}`,
        source_name: "openfoodfacts",
        ...over,
    };
}

test("normalizeFoodName trims, lowercases, and collapses spaces", () => {
    expect(normalizeFoodName("  Eggs  ")).toBe("eggs");
    expect(normalizeFoodName("chicken   thighs")).toBe("chicken thighs");
});
test("catalogNutritionFromOff treats negative saturated fat as unknown", () => {
    expect(
        catalogNutritionFromOff(
            off({
                name: "Bad data",
                barcode: "44444444",
                serving: "100 g",
                saturated_fat_g: -0.5,
            }),
        ).saturatedFatG,
    ).toBeNull();
});

test("catalogNutritionFromOff keeps 100 g figures and refuses a serving basis", () => {
    expect(
        catalogNutritionFromOff(
            off({
                name: "Cottage",
                barcode: "070852010016",
                serving: "100 g",
                calories: 98,
                saturated_fat_g: 2.5,
            }),
        ),
    ).toMatchObject({ calories: 98, saturatedFatG: 2.5 });
    expect(
        catalogNutritionFromOff(
            off({
                name: "Yogurt",
                barcode: "11111111",
                serving: "150 g",
                calories: 140,
                saturated_fat_g: 1.2,
            }),
        ),
    ).toMatchObject({ calories: null, saturatedFatG: null });
});
test("matchFoodsByWords ranks whole-word matches ahead of prefix matches", () => {
    const named = (name: string) =>
        newFood({ householdId: HH, kind: "food", name });
    const catalog = [
        "Eggplant",
        "Duck eggs",
        "Kirkland Large Eggs",
        "Milkshake",
        "Whole milk",
        "Hamburger",
        "Black forest ham",
    ].map(named);
    const names = (query: string) =>
        matchFoodsByWords(query, catalog, new Map()).map((f) => f.name);
    expect(names("eggs")).toEqual([
        "Duck eggs",
        "Kirkland Large Eggs",
        "Eggplant",
    ]);
    expect(names("milk")).toEqual(["Whole milk", "Milkshake"]);
    expect(names("ham")).toEqual(["Black forest ham", "Hamburger"]);
});

test("matchFoodsByWords finds foods by tokens across name, brand, and aliases", () => {
    const half = newFood({
        householdId: HH,
        kind: "food",
        name: "Half & Half",
        brand: "Members Mark",
    });
    const eggs = newFood({ householdId: HH, kind: "food", name: "Eggs" });
    const largeEggs = newFood({
        householdId: HH,
        kind: "food",
        name: "Kirkland Large Eggs",
    });
    const flourA = newFood({
        householdId: HH,
        kind: "food",
        name: "All purpose flour",
    });
    const flourB = newFood({
        householdId: HH,
        kind: "food",
        name: "all-purpose flour",
    });
    const aliasFood = newFood({
        householdId: HH,
        kind: "food",
        name: "Cream",
    });
    const foods = [half, eggs, largeEggs, flourA, flourB, aliasFood];
    const aliases = new Map<string, string[]>([
        [aliasFood.id, ["half and half cream"]],
    ]);

    const markHits = matchFoodsByWords(
        "Member's Mark half and half",
        foods,
        aliases,
    );
    expect(markHits[0]?.id).toBe(half.id);

    const prefixHits = matchFoodsByWords("half and ha", foods, aliases);
    expect(prefixHits.some((row) => row.id === half.id)).toBe(true);

    const eggHits = matchFoodsByWords("eggs", foods, aliases);
    expect(eggHits[0]?.id).toBe(eggs.id);

    const flourHits = matchFoodsByWords("all purpose", foods, aliases);
    expect(flourHits.map((row) => row.id).sort()).toEqual(
        [flourA.id, flourB.id].sort(),
    );

    expect(
        matchFoodsByWords("half and half cream", foods, aliases).some(
            (row) => row.id === aliasFood.id,
        ),
    ).toBe(true);

    expect(matchFoodsByWords("zzzznotfound", foods, aliases)).toEqual([]);
    expect(matchFoodsByWords("", foods, aliases)).toEqual([]);
    expect(matchFoodsByWords("   ", foods, aliases)).toEqual([]);
});
test("isUsualGroceryLine: the usual product and its generic's line are usual", () => {
    const generic = {
        genericFoodId: null,
        usualProductId: "p1",
        archivedAt: null,
    };
    const product = {
        genericFoodId: "g1",
        usualProductId: null,
        archivedAt: null,
    };
    const genericOf = (id: string) => (id === "g1" ? generic : undefined);
    expect(
        isUsualGroceryLine({
            lineFoodId: "p1",
            effectiveProductId: null,
            food: product,
            genericOf,
        }),
    ).toBe(true);
    expect(
        isUsualGroceryLine({
            lineFoodId: "g1",
            effectiveProductId: "p1",
            food: generic,
            genericOf,
        }),
    ).toBe(true);
});

test("isUsualGroceryLine: a plain food that is a usual with no product is usual", () => {
    const typed = {
        genericFoodId: null,
        usualProductId: null,
        usualAddedAt: "2026-11-13T12:00:00.000Z",
        archivedAt: null,
    };
    expect(
        isUsualGroceryLine({
            lineFoodId: "t1",
            effectiveProductId: undefined,
            food: typed,
            genericOf: () => undefined,
        }),
    ).toBe(true);
    expect(
        isUsualGroceryLine({
            lineFoodId: "t1",
            effectiveProductId: undefined,
            food: { ...typed, usualAddedAt: null },
            genericOf: () => undefined,
        }),
    ).toBe(false);
    expect(
        isUsualGroceryLine({
            lineFoodId: "t1",
            effectiveProductId: undefined,
            food: { ...typed, archivedAt: "2026-11-13T12:00:00.000Z" },
            genericOf: () => undefined,
        }),
    ).toBe(false);
});

test("isUsualGroceryLine: another product of the family is not usual", () => {
    const generic = {
        genericFoodId: null,
        usualProductId: "p1",
        archivedAt: null,
    };
    const other = {
        genericFoodId: "g1",
        usualProductId: null,
        archivedAt: null,
    };
    expect(
        isUsualGroceryLine({
            lineFoodId: "p2",
            effectiveProductId: null,
            food: other,
            genericOf: () => generic,
        }),
    ).toBe(false);
    expect(
        isUsualGroceryLine({
            lineFoodId: null,
            effectiveProductId: null,
            food: null,
            genericOf: () => generic,
        }),
    ).toBe(false);
});

test("isUsualGroceryLine: an archived generic or food gives no usual", () => {
    const archived = {
        genericFoodId: null,
        usualProductId: "p1",
        archivedAt: "2026-11-09T12:00:00.000Z",
    };
    const product = {
        genericFoodId: "g1",
        usualProductId: null,
        archivedAt: null,
    };
    expect(
        isUsualGroceryLine({
            lineFoodId: "p1",
            effectiveProductId: null,
            food: product,
            genericOf: () => archived,
        }),
    ).toBe(false);
    expect(
        isUsualGroceryLine({
            lineFoodId: "g1",
            effectiveProductId: "p1",
            food: archived,
            genericOf: () => undefined,
        }),
    ).toBe(false);
});

test("foodFromRow keeps only Open Food Facts' low, moderate and high levels", () => {
    const row = (levels: unknown) =>
        foodFromRow({
            id: "f1",
            household_id: HH,
            kind: "food",
            name: "Cola",
            normalized_name: "cola",
            off_nutrient_levels: levels,
        } as never);
    // Case and padding are tidied; a word that is not a level is dropped.
    expect(
        row({
            sugars: " HIGH ",
            "saturated-fat": "unknown",
            salt: 3,
        }).offNutrientLevels,
    ).toEqual({ sugars: "high" });
    // Nothing valid left is no levels at all.
    expect(row({ sugars: "very high" }).offNutrientLevels).toBeNull();
    expect(row(["low"]).offNutrientLevels).toBeNull();
    expect(row(null).offNutrientLevels).toBeNull();
});

test("foodFromRow reads the nutrition sources a food can have and no longer reads estimate", () => {
    const sourceOf = (source: unknown) =>
        foodFromRow({
            id: "f1",
            household_id: HH,
            kind: "food",
            name: "Oats",
            normalized_name: "oats",
            nutrition_source: source,
        } as never).nutritionSource;
    expect(sourceOf("openfoodfacts")).toBe("openfoodfacts");
    expect(sourceOf("manual")).toBe("manual");
    expect(sourceOf("recipe")).toBe("recipe");
    expect(sourceOf("estimate")).toBeNull();
});
