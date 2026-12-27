import { describe, expect, test } from "bun:test";
import { LOGIN_ERRORS } from "../copy/login.js";
import type { ViewerFlags } from "./lib/flags.js";
import { loginErrorText, siteLoginNext } from "./login.js";
import {
    alcoholUnit,
    hiddenNutrients,
    isHideableNutrient,
    profileTimezone,
    type ApiProfile,
} from "./profile.js";
import { viewerFlagsFromApi } from "./viewer-flags.js";
import {
    catalogOf,
    effectiveFoodOf,
    effectiveFoodsNamed,
    foodOf,
    type ApiFoodCatalog,
    type ApiFoodRow,
} from "./kitchen.js";
// By module, so this file loads where these two names do not exist yet.
import * as kitchen from "./kitchen.js";

function profile(patch: Partial<ApiProfile> = {}): ApiProfile {
    return {
        hidden_nutrients: [],
        alcohol_tracking_enabled: false,
        preferred_drink_unit: null,
        timezone: null,
        ...patch,
    } as ApiProfile;
}

describe("the sign-in page's words", () => {
    test("a refused sign-up to a closed deploy reads as a wrong password", () => {
        expect(loginErrorText("signup_closed")).toBe(
            LOGIN_ERRORS.invalidCredentials,
        );
        expect(loginErrorText("invalid_credentials")).toBe(
            LOGIN_ERRORS.invalidCredentials,
        );
    });

    test("a code it does not know never reads as a wrong password", () => {
        for (const code of [
            "rate_limited",
            "sign_in_unavailable",
            "<b>x</b>",
        ]) {
            expect(loginErrorText(code)).toBe(LOGIN_ERRORS.signInUnavailable);
        }
    });

    test("a share page comes back to itself; anything else to what it named", () => {
        const share = "/share?url=https%3A%2F%2Fx.test";
        expect(siteLoginNext(share, "/settings")).toBe(share);
        expect(siteLoginNext("/share/probe?u=1", undefined)).toBeNull();
        expect(siteLoginNext("/settings", " /recipes ")).toBe("/recipes");
        expect(siteLoginNext("/settings", "  ")).toBeNull();
        expect(siteLoginNext("/settings", undefined)).toBeNull();
    });
});

describe("a person's settings as Settings reads them", () => {
    test("hidden nutrients come in Settings' order and only the hideable ones", () => {
        expect(
            hiddenNutrients(
                profile({
                    // An older row may hold a name Settings no longer hides.
                    hidden_nutrients: [
                        "caffeine",
                        "alcohol",
                        "fiber",
                    ] as unknown as ApiProfile["hidden_nutrients"],
                }),
            ),
        ).toEqual(["fiber", "caffeine"]);
        expect(isHideableNutrient("sugar")).toBe(true);
        expect(isHideableNutrient("alcohol")).toBe(false);
    });

    test("alcohol shows in the drink unit only with tracking on", () => {
        expect(alcoholUnit(profile())).toBeNull();
        expect(alcoholUnit(profile({ alcohol_tracking_enabled: true }))).toBe(
            "us",
        );
        expect(
            alcoholUnit(
                profile({
                    alcohol_tracking_enabled: true,
                    preferred_drink_unit: "uk",
                }),
            ),
        ).toBe("uk");
    });

    test("no zone, or a blank one, is UTC", () => {
        expect(profileTimezone(profile())).toBe("UTC");
        expect(profileTimezone(profile({ timezone: "  " }))).toBe("UTC");
        expect(profileTimezone(profile({ timezone: "Europe/Paris" }))).toBe(
            "Europe/Paris",
        );
    });
});

describe("the viewer's flags", () => {
    const base = {
        barcodeCamera: false,
        mcpShareLinks: false,
        recipeLinkReader: true,
    } as unknown as ViewerFlags;

    test("the api's ui flags win; a flag it does not send keeps the TS value", () => {
        const flags = viewerFlagsFromApi(
            { "mcp-share-links": true, "barcode-camera": true },
            base,
        ) as unknown as Record<string, boolean>;
        expect(flags.mcpShareLinks).toBe(true);
        expect(flags.barcodeCamera).toBe(true);
        expect(flags.recipeLinkReader).toBe(true);
    });

    test("an api flag that is off turns the TS value off", () => {
        const flags = viewerFlagsFromApi({ "mcp-share-links": false }, {
            ...base,
            mcpShareLinks: true,
        } as ViewerFlags);
        expect(flags.mcpShareLinks).toBe(false);
    });
});

describe("a catalog row's badge as the api sent it", () => {
    function row(patch: Record<string, unknown>): ApiFoodRow {
        return {
            id: "f1",
            household_id: "h1",
            kind: "food",
            name: "Milk",
            normalized_name: "milk",
            default_unit: "g",
            allergens: [],
            restock_paused: false,
            restock_when_low: false,
            created_at: "2026-01-01T00:00:00.000Z",
            updated_at: "2026-01-01T00:00:00.000Z",
            off_quality: null,
            ...patch,
        } as unknown as ApiFoodRow;
    }

    test("the score and its label are copied, never worked out from the quality", () => {
        // Quality that would score well on its own: the page still draws the
        // api's 43, which is the plain food's usual product's.
        const food = foodOf(
            row({
                score: 43,
                score_label: "middling",
                off_quality: {
                    nutriscore_grade: "a",
                    nova_group: 1,
                    ecoscore_grade: "a",
                    additives: [],
                    fetched_at: "2026-01-01T00:00:00.000Z",
                },
            }),
        );
        expect(food.score).toBe(43);
        expect(food.scoreLabel).toBe("middling");
    });

    test("a row the api sent no score on has none, and no label to read as not enough data", () => {
        const food = foodOf(row({}));
        expect(food.score).toBeNull();
        expect(food.scoreLabel).toBeNull();
    });
});

describe("a catalog row's effective numbers as the api sent them", () => {
    function row(patch: Record<string, unknown>): ApiFoodRow {
        return {
            id: "eggs",
            household_id: "h1",
            kind: "food",
            name: "Eggs",
            normalized_name: "eggs",
            default_unit: "g",
            allergens: ["milk"],
            restock_paused: false,
            restock_when_low: false,
            created_at: "2026-01-01T00:00:00.000Z",
            updated_at: "2026-01-01T00:00:00.000Z",
            off_quality: null,
            ...patch,
        } as unknown as ApiFoodRow;
    }
    const effective = {
        calories: 150,
        protein_g: 13,
        carbs_g: 1,
        fat_g: 10,
        fiber_g: null,
        sugar_g: 0.5,
        saturated_fat_g: null,
        alcohol_g: null,
        caffeine_mg: null,
        nutrition_source: "openfoodfacts",
        nutrition_basis: "100ml",
        grams_per_each: 60,
        grams_per_ml: 1.03,
        allergens: ["milk", "egg"],
        usual_store_id: "costco",
        usual_amount: { amount: 18, unit: "each" },
        product: { id: "kirkland", name: "Large Eggs", brand: "Kirkland" },
    };

    test("the numbers, factors, allergens, store, amount and product come from effective, over the row's own", () => {
        const food = effectiveFoodOf(
            row({
                calories: 143,
                saturated_fat_g: 3.1,
                grams_per_each: 50,
                nutrition_basis: "100g",
                usual_store_id: "aldi",
                usual_amount: { amount: 12, unit: "each" },
                serving: { label: "1 egg", amount: 50, unit: "g" },
                effective,
            }),
        );
        expect(food.calories).toBe(150);
        expect(food.proteinG).toBe(13);
        expect(food.fiberG).toBeNull();
        // The row's own saturated fat is per 100 g; the effective block is
        // per 100 ml and holds none, so none is read.
        expect(food.saturatedFatG).toBeNull();
        expect(food.nutritionSource).toBe("openfoodfacts");
        expect(food.nutritionBasis).toBe("100ml");
        expect(food.gramsPerEach).toBe(60);
        expect(food.gramsPerMl).toBe(1.03);
        expect(food.allergens).toEqual(["milk", "egg"]);
        expect(food.usualStoreId).toBe("costco");
        expect(food.usualAmount).toEqual({ amount: 18, unit: "each" });
        expect(food.product).toEqual({
            id: "kirkland",
            name: "Large Eggs",
            brand: "Kirkland",
        });
        // What effective does not carry stays the row's own.
        expect(food.name).toBe("Eggs");
        expect(food.serving).toEqual({ label: "1 egg", amount: 50, unit: "g" });
    });

    test("every field effective carries is read from it, none from the row's own column", () => {
        const food = effectiveFoodOf(
            row({
                calories: 1,
                protein_g: 2,
                carbs_g: 3,
                fat_g: 4,
                fiber_g: 5,
                sugar_g: 6,
                saturated_fat_g: 7,
                alcohol_g: 8,
                caffeine_mg: 9,
                nutrition_source: "manual",
                nutrition_basis: "100g",
                grams_per_each: 10,
                grams_per_ml: 0.5,
                allergens: ["milk"],
                usual_store_id: "aldi",
                usual_amount: { amount: 12, unit: "each" },
                effective: {
                    calories: 101,
                    protein_g: 102,
                    carbs_g: 103,
                    fat_g: 104,
                    fiber_g: 105,
                    sugar_g: 106,
                    saturated_fat_g: 107,
                    alcohol_g: 108,
                    caffeine_mg: 109,
                    nutrition_source: "openfoodfacts",
                    nutrition_basis: "100ml",
                    grams_per_each: 110,
                    grams_per_ml: 1.5,
                    allergens: ["egg", "soy"],
                    usual_store_id: "costco",
                    usual_amount: { amount: 18, unit: "g" },
                    product: { id: "kirkland", name: "Large Eggs", brand: "K" },
                },
            }),
        );
        expect(food.calories).toBe(101);
        expect(food.proteinG).toBe(102);
        expect(food.carbsG).toBe(103);
        expect(food.fatG).toBe(104);
        expect(food.fiberG).toBe(105);
        expect(food.sugarG).toBe(106);
        expect(food.saturatedFatG).toBe(107);
        expect(food.alcoholG).toBe(108);
        expect(food.caffeineMg).toBe(109);
        expect(food.nutritionSource).toBe("openfoodfacts");
        expect(food.nutritionBasis).toBe("100ml");
        expect(food.gramsPerEach).toBe(110);
        expect(food.gramsPerMl).toBe(1.5);
        expect(food.allergens).toEqual(["egg", "soy"]);
        expect(food.usualStoreId).toBe("costco");
        expect(food.usualAmount).toEqual({ amount: 18, unit: "g" });
        expect(food.product).toEqual({
            id: "kirkland",
            name: "Large Eggs",
            brand: "K",
        });
    });

    test("the row's own columns stay the food's own when it is read as a catalog food", () => {
        const own = foodOf(row({ calories: 143, effective }));
        expect(own.calories).toBe(143);
        expect(own.gramsPerEach).toBeNull();
        expect(own.allergens).toEqual(["milk"]);
    });

    test("a row an older api sent with no effective reads as its own columns and names no product", () => {
        const food = effectiveFoodOf(
            row({
                calories: 143,
                grams_per_each: 50,
                usual_amount: { amount: 12, unit: "each" },
            }),
        );
        expect(food.calories).toBe(143);
        expect(food.gramsPerEach).toBe(50);
        expect(food.usualAmount).toEqual({ amount: 12, unit: "each" });
        expect(food.allergens).toEqual(["milk"]);
        expect(food.product).toBeNull();
    });

    test("the catalog holds each live and archived food by id, and a named lookup returns only the ones named", () => {
        const catalog = catalogOf({
            foods: [row({ id: "eggs", effective })],
            extra: [row({ id: "old", name: "Old eggs", calories: 9 })],
            aliases: {},
            barcoded_food_ids: [],
        } as unknown as ApiFoodCatalog);
        expect([...catalog.effective.keys()]).toEqual(["eggs", "old"]);
        const named = effectiveFoodsNamed(catalog, [
            "old",
            null,
            undefined,
            "gone",
            "old",
        ]);
        expect([...named.keys()]).toEqual(["old"]);
        expect(named.get("old")?.calories).toBe(9);
        expect(catalog.effective.get("eggs")?.product?.id).toBe("kirkland");
    });
});

describe("a quick-logged food's marks and the numbers in use", () => {
    function row(patch: Record<string, unknown>): ApiFoodRow {
        return {
            id: "burrito",
            household_id: "h1",
            kind: "food",
            name: "Burrito",
            normalized_name: "burrito",
            default_unit: "each",
            calories: 850,
            protein_g: 35,
            carbs_g: 90,
            fat_g: 38,
            allergens: [],
            restock_paused: false,
            restock_when_low: false,
            created_at: "2026-01-01T00:00:00.000Z",
            updated_at: "2026-01-01T00:00:00.000Z",
            off_quality: null,
            quick_logged: false,
            per_serving: false,
            ...patch,
        } as unknown as ApiFoodRow;
    }
    const underUsual = {
        calories: 200,
        protein_g: 8,
        carbs_g: 25,
        fat_g: 7,
        fiber_g: null,
        sugar_g: null,
        saturated_fat_g: null,
        alcohol_g: null,
        caffeine_mg: null,
        nutrition_source: "openfoodfacts",
        nutrition_basis: "100g",
        grams_per_each: 250,
        grams_per_ml: null,
        allergens: [],
        usual_store_id: null,
        usual_amount: null,
        product: { id: "market", name: "Market burrito", brand: "Market" },
    };

    test("the mark and the per-serving flag are copied when the api says so, and are not there otherwise", () => {
        const marked = foodOf(row({ quick_logged: true, per_serving: true }));
        expect(marked.quickLogged).toBe(true);
        expect(marked.perServing).toBe(true);
        const plain = foodOf(row({}));
        expect("quickLogged" in plain).toBe(false);
        expect("perServing" in plain).toBe(false);
    });

    test("a marked food under a usual with numbers keeps its mark but is not per serving", () => {
        const food = effectiveFoodOf(
            row({
                quick_logged: true,
                per_serving: false,
                effective: underUsual,
            }),
        );
        expect(food.quickLogged).toBe(true);
        expect(food.perServing).toBeUndefined();
        expect(food.calories).toBe(200);
        expect(food.gramsPerEach).toBe(250);
    });

    test("a food that is per serving reads per serving through its effective numbers too", () => {
        const food = effectiveFoodOf(
            row({
                quick_logged: true,
                per_serving: true,
                effective: { ...underUsual, calories: 850, product: null },
            }),
        );
        expect(food.perServing).toBe(true);
    });

    test("a quick-logged food is shown by the numbers in use and any other food by its own columns", () => {
        const quick = kitchen.shownFoodOf(
            row({
                quick_logged: true,
                per_serving: false,
                effective: underUsual,
            }),
        );
        expect(quick.calories).toBe(200);
        // A food that is not quick-logged stays what foodOf always made of it,
        // even where the api's effective numbers differ.
        const ordinary = row({ effective: underUsual });
        expect(kitchen.shownFoodOf(ordinary)).toEqual(foodOf(ordinary));
        expect(kitchen.shownFoodOf(ordinary).calories).toBe(850);
    });

    test("the catalog's shown foods read a quick-logged food through its effective numbers and the rest as they are", () => {
        const catalog = catalogOf({
            foods: [
                row({ id: "q", quick_logged: true, effective: underUsual }),
                row({ id: "own", quick_logged: true, per_serving: true }),
                row({ id: "plain", effective: underUsual }),
            ],
            extra: [],
            aliases: {},
            barcoded_food_ids: [],
        } as unknown as ApiFoodCatalog);
        const shown = kitchen.shownFoodsById(catalog);
        expect(shown.get("q")?.calories).toBe(200);
        expect(shown.get("q")?.gramsPerEach).toBe(250);
        expect(shown.get("q")?.perServing).toBeUndefined();
        expect(shown.get("own")?.calories).toBe(850);
        expect(shown.get("own")?.perServing).toBe(true);
        expect(shown.get("plain")).toEqual(catalog.foods[2]!);
        expect(shown.get("plain")?.calories).toBe(850);
    });
});
