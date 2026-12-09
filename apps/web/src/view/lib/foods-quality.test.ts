import { expect, test } from "bun:test";
import type { FoodResult } from "./food-result.js";
import { foodQualityFromHit } from "./foods.js";

const HH = "hh-quality";
const BARCODE = "3017624010701";
const FETCHED = "2026-11-07T12:00:00.000Z";

function hitWithQuality(
    overrides: Partial<NonNullable<FoodResult["quality"]>> = {},
): FoodResult {
    return {
        name: "Nutella",
        brand: "Ferrero",
        serving: "100 g",
        calories: 539,
        protein_g: 6.3,
        carbs_g: 57.5,
        fat_g: 30.9,
        fiber_g: null,
        sugar_g: 56.3,
        alcohol_g: null,
        nutriscore_grade: "e",
        nova_group: 4,
        source: `off:${BARCODE}`,
        source_name: "openfoodfacts",
        barcode: BARCODE,
        quality: {
            nutriscore_grade: "e",
            nova_group: 4,
            ecoscore_grade: "d",
            additives_tags: ["en:e322"],
            allergens_tags: ["en:nuts"],
            traces_tags: ["en:milk"],
            ingredients_analysis_tags: null,
            labels_tags: [],
            fetched_at: FETCHED,
            ...overrides,
        },
    };
}

test("foodQualityFromHit returns null without quality", () => {
    const hit = hitWithQuality();
    delete hit.quality;
    expect(foodQualityFromHit(hit)).toBeNull();
});
