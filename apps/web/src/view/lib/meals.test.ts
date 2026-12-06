import { test, expect } from "bun:test";
import { itemListDigest, type RelogStoredItem } from "./meals.js";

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
