import {
    afterAll,
    afterEach,
    beforeAll,
    beforeEach,
    describe,
    expect,
    test,
} from "bun:test";
import type { FoodResult } from "./food-result.js";
import {
    catalogNutritionFromOff,
    newFood,
    perServingFromFood,
    servingFromOff,
} from "./foods.js";

// The Open Food Facts record for Members Mark Half & Half (barcode
// 0193968379117), trimmed to the keys the mapper reads.
const realFetch = globalThis.fetch;

let realUserAgent: string | undefined;

beforeAll(() => {
    realUserAgent = process.env.OFF_USER_AGENT;
});

beforeEach(() => {
    process.env.OFF_USER_AGENT = "foodable-test (test@example.com)";
});

// Later test files in the same run must not see this file's user agent, or
// their searches would reach Open Food Facts for real.
afterAll(() => {
    if (realUserAgent === undefined) delete process.env.OFF_USER_AGENT;
    else process.env.OFF_USER_AGENT = realUserAgent;
});
afterEach(() => {
    globalThis.fetch = realFetch;
});

const HH = "hh-serving";

function hit(over: Partial<FoodResult> = {}): FoodResult {
    return {
        name: "Half & Half",
        brand: "Members Mark",
        serving: "1 portion (30 ml)",
        serving_size: "1 portion (30 ml)",
        serving_quantity: 30,
        serving_quantity_unit: "ml",
        calories: 40,
        protein_g: 1,
        carbs_g: 1,
        fat_g: 3,
        fiber_g: null,
        sugar_g: 1,
        saturated_fat_g: 2,
        alcohol_g: null,
        nutriscore_grade: null,
        nova_group: null,
        nutrition_basis: "100ml",
        per_100: {
            calories: 133.3,
            protein_g: 3.3,
            carbs_g: 3.3,
            fat_g: 10,
            fiber_g: null,
            sugar_g: 3.3,
            saturated_fat_g: 6.7,
            alcohol_g: null,
        },
        source: "off:0193968379117",
        source_name: "openfoodfacts",
        barcode: "0193968379117",
        ...over,
    };
}

describe("servingFromOff", () => {
    test("keeps the pack label, the amount and the ml unit", () => {
        expect(servingFromOff(hit())).toEqual({
            label: "1 portion (30 ml)",
            amount: 30,
            unit: "ml",
        });
    });

    test("normalises gram spellings", () => {
        for (const unit of ["g", "gr", "gram", "Grams"]) {
            expect(
                servingFromOff(hit({ serving_quantity_unit: unit }))?.unit,
            ).toBe("g");
        }
        expect(servingFromOff(hit({ serving_quantity_unit: "mL" }))?.unit).toBe(
            "ml",
        );
    });

    test("no serving: missing label, bad amount or other unit give null", () => {
        expect(servingFromOff(hit({ serving_size: null }))).toBeNull();
        expect(servingFromOff(hit({ serving_size: "  " }))).toBeNull();
        expect(servingFromOff(hit({ serving_quantity: 0 }))).toBeNull();
        expect(servingFromOff(hit({ serving_quantity: null }))).toBeNull();
        expect(servingFromOff(hit({ serving_quantity: -5 }))).toBeNull();
        expect(servingFromOff(hit({ serving_quantity_unit: "oz" }))).toBeNull();
        expect(servingFromOff(hit({ serving_quantity_unit: null }))).toBeNull();
    });

    test("a payload from before the pack label was kept has no serving", () => {
        const old = hit();
        delete old.serving_size;
        expect(servingFromOff(old)).toBeNull();
    });
});

describe("catalogNutritionFromOff", () => {
    test("a per-serving hit returns its per-100 values", () => {
        const n = catalogNutritionFromOff(hit());
        expect(n.calories).toBe(133.3);
        expect(n.fatG).toBe(10);
        expect(n.saturatedFatG).toBe(6.7);
    });

    test("a negative per-100 saturated fat is dropped", () => {
        const h = hit();
        h.per_100 = { ...h.per_100!, saturated_fat_g: -1 };
        expect(catalogNutritionFromOff(h).saturatedFatG).toBeNull();
    });

    test("without per_100 it is the old behaviour", () => {
        const base = hit();
        delete base.per_100;
        expect(catalogNutritionFromOff(base).calories).toBeNull();
        const per100g = { ...base, serving: "100 g", calories: 372 };
        expect(catalogNutritionFromOff(per100g).calories).toBe(372);
    });
});

describe("perServingFromFood", () => {
    test("g serving on a 100 g basis scales by amount / 100", () => {
        const food = newFood({
            householdId: HH,
            kind: "food",
            name: "Cookies",
            calories: 480,
            fatG: 20,
            serving: { label: "2 cookies (30 g)", amount: 30, unit: "g" },
            nutritionBasis: "100g",
        });
        const s = perServingFromFood(food);
        expect(s?.calories).toBe(144);
        expect(s?.fatG).toBe(6);
        expect(s?.proteinG).toBeNull();
    });

    test("a null basis reads as per 100 g", () => {
        const food = newFood({
            householdId: HH,
            kind: "food",
            name: "Oats",
            calories: 400,
            serving: { label: "40 g", amount: 40, unit: "g" },
        });
        expect(perServingFromFood(food)?.calories).toBe(160);
    });

    test("an ml serving on a 100 g basis derives nothing: no density guess", () => {
        const food = newFood({
            householdId: HH,
            kind: "food",
            name: "Milk",
            calories: 60,
            serving: { label: "250 ml", amount: 250, unit: "ml" },
            nutritionBasis: "100g",
        });
        expect(perServingFromFood(food)).toBeNull();
    });

    test("a g serving on a 100 ml basis derives nothing", () => {
        const food = newFood({
            householdId: HH,
            kind: "food",
            name: "Syrup",
            calories: 300,
            serving: { label: "30 g", amount: 30, unit: "g" },
            nutritionBasis: "100ml",
        });
        expect(perServingFromFood(food)).toBeNull();
    });

    test("no serving gives null", () => {
        const food = newFood({
            householdId: HH,
            kind: "food",
            name: "Rice",
            calories: 130,
        });
        expect(perServingFromFood(food)).toBeNull();
    });
});

describe("a negative per-100 value from OFF", () => {
    function negative(): FoodResult {
        const h = hit();
        h.per_100 = { ...h.per_100!, protein_g: -0.1, calories: -5 };
        return h;
    }

    test("catalogNutritionFromOff drops every negative per-100 value", () => {
        const n = catalogNutritionFromOff(negative());
        expect(n.proteinG).toBeNull();
        expect(n.calories).toBeNull();
        expect(n.fatG).toBe(10);
    });
});
