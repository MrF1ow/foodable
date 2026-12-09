import { test, expect } from "bun:test";
import type { FoodResult } from "./food-result.js";
import { defaultFreezeExpiry } from "./fridge.js";

const HH = "hh-1";

function food(
    over: Partial<FoodResult> & Pick<FoodResult, "name" | "barcode">,
): FoodResult {
    return {
        brand: null,
        serving: "100 g",
        calories: 80,
        protein_g: 11,
        carbs_g: 3,
        fat_g: 2,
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
test("defaultFreezeExpiry adds three months with month-end clamp", () => {
    expect(defaultFreezeExpiry("2026-01-31")).toBe("2026-04-30");
    expect(defaultFreezeExpiry("2026-05-15")).toBe("2026-08-15");
    expect(() => defaultFreezeExpiry("2026-02-30")).toThrow();
    expect(() => defaultFreezeExpiry("2026-13-01")).toThrow();
});
