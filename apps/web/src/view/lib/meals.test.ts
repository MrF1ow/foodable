import { test, expect } from "bun:test";
import {
    itemListDigest,
    recentLogDistinctKey,
    type RelogStoredItem,
} from "./meals.js";

const HH = "hh-1";
test("itemListDigest is stable and changes when the item list changes", () => {
    const a = itemListDigest([
        { foodId: "f1", amount: 2, unit: "each" },
        { foodId: "f2", amount: 1, unit: "each" },
    ]);
    const b = itemListDigest([
        { foodId: "f1", amount: 2, unit: "each" },
        { foodId: "f2", amount: 1, unit: "each" },
    ]);
    const c = itemListDigest([
        { foodId: "f1", amount: 3, unit: "each" },
        { foodId: "f2", amount: 1, unit: "each" },
    ]);
    expect(a).toBe(b);
    expect(a).not.toBe(c);
});
/** What the old log sheet stored for 30 g of a per-100 ml food: grams, with the kcal it showed. */
function loggedGramItem(foodId: string): RelogStoredItem {
    return {
        food_id: foodId,
        recipe_id: null,
        label: "Half & Half",
        amount: 30,
        unit: "g",
        grams: 30,
        portions: null,
        calories: 39,
        protein_g: null,
        carbs_g: null,
        fat_g: 3.3,
        fiber_g: null,
        sugar_g: null,
        alcohol_g: null,
        caffeine_mg: null,
    };
}

/** One "each" of a food whose numbers a person typed (a quick log) or the food's own. */
function eachItem(foodId: string, calories: number, typed: boolean) {
    return {
        food_id: foodId,
        recipe_id: null,
        label: "Quick calories",
        amount: 1,
        unit: "each",
        grams: null,
        portions: null,
        calories,
        protein_g: 20,
        carbs_g: 25,
        fat_g: 10,
        fiber_g: null,
        sugar_g: null,
        alcohol_g: null,
        caffeine_mg: null,
        typed_totals: typed,
    } satisfies RelogStoredItem;
}

test("recentLogDistinctKey keys a meal of one typed item by its text, as a meal with no items", () => {
    const first = recentLogDistinctKey({
        description: "Quick calories",
        items: [eachItem("f1", 300, true)],
    });
    const second = recentLogDistinctKey({
        description: "  QUICK  calories ",
        items: [eachItem("f1", 200, true)],
    });

    expect(first).toBe(second);
    expect(first).toBe(
        recentLogDistinctKey({ description: "Quick calories", items: [] }),
    );
});

test("recentLogDistinctKey keeps an ordinary log of the same food apart from a quick log", () => {
    const quick = recentLogDistinctKey({
        description: "1 each Quick calories",
        items: [eachItem("f1", 300, true)],
    });
    const ordinary = recentLogDistinctKey({
        description: "1 each Quick calories",
        items: [eachItem("f1", 300, false)],
    });
    const unmarked = recentLogDistinctKey({
        description: "1 each Quick calories",
        items: [{ ...eachItem("f1", 300, false), typed_totals: undefined }],
    });

    expect(ordinary).toStartWith("items:");
    expect(unmarked).toBe(ordinary);
    expect(quick).not.toBe(ordinary);
});
