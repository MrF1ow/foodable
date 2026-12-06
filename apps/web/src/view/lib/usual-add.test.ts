import { describe, expect, test } from "bun:test";
import { newFood } from "./foods.js";
import {
    isPlainFoodRow,
    nameWithoutBrand,
    suggestUsualFoods,
} from "./usual-add.js";

const HH = "hh-usual-add";

describe("nameWithoutBrand", () => {
    test("drops the brand at either end, and only there", () => {
        expect(nameWithoutBrand("Kirkland Large Eggs", "Kirkland")).toBe(
            "Large Eggs",
        );
        expect(
            nameWithoutBrand("Half & Half - Member's Mark", "Member's Mark"),
        ).toBe("Half & Half");
        expect(
            nameWithoutBrand("Kirkland Signature Kirkland", "Kirkland"),
        ).toBe("Signature");
        expect(nameWithoutBrand("Eggs", null)).toBe("Eggs");
    });

    test("collapses the spaces inside a name", () => {
        expect(nameWithoutBrand("Kirkland  Large   Eggs", "Kirkland")).toBe(
            "Large Eggs",
        );
        expect(nameWithoutBrand("  Large   Eggs ", null)).toBe("Large Eggs");
    });

    test("keeps the whole name when the brand is all there is", () => {
        expect(nameWithoutBrand("Kirkland", "Kirkland")).toBe("Kirkland");
    });
});

describe("isPlainFoodRow", () => {
    test("is true only for an unfiled, unbranded, unscanned food", () => {
        expect(
            isPlainFoodRow({
                genericFoodId: null,
                brand: null,
                offSourceId: null,
            }),
        ).toBe(true);
        expect(
            isPlainFoodRow({
                genericFoodId: "x",
                brand: null,
                offSourceId: null,
            }),
        ).toBe(false);
        expect(
            isPlainFoodRow({
                genericFoodId: null,
                brand: "Kirkland",
                offSourceId: null,
            }),
        ).toBe(false);
        expect(
            isPlainFoodRow({
                genericFoodId: null,
                brand: null,
                offSourceId: "123",
            }),
        ).toBe(false);
    });
});

describe("suggestUsualFoods", () => {
    const none = new Map<string, string[]>();
    const plain = (name: string) =>
        newFood({ householdId: HH, kind: "food", name });
    const product = (
        name: string,
        over: Partial<Parameters<typeof newFood>[0]> = {},
    ) =>
        newFood({
            householdId: HH,
            kind: "food",
            name,
            brand: "Brand",
            ...over,
        });

    test("offers only plain foods, never another brand's product", () => {
        const eggs = plain("Eggs");
        const organic = product("Eggs", { offSourceId: "0093966000016" });
        const scanned = product("Large Eggs", {
            brand: "Kirkland",
            offSourceId: "0096619000000",
        });
        const result = suggestUsualFoods(
            scanned,
            [eggs, organic, scanned],
            none,
        );
        expect(result.filed).toBeNull();
        expect(result.matches.map((f) => f.id)).toEqual([eggs.id]);
    });

    test("puts the food a product is filed under first, and not again in the matches", () => {
        const eggs = plain("Eggs");
        const scanned = product("Large Eggs", {
            brand: "Kirkland",
            genericFoodId: eggs.id,
        });
        const result = suggestUsualFoods(scanned, [eggs, scanned], none);
        expect(result.filed?.id).toBe(eggs.id);
        expect(result.matches).toEqual([]);
    });

    test("a search replaces the name match", () => {
        const eggs = plain("Eggs");
        const flour = plain("Flour");
        const scanned = product("Large Eggs", { brand: "Kirkland" });
        const result = suggestUsualFoods(
            scanned,
            [eggs, flour, scanned],
            none,
            "flo",
        );
        expect(result.matches.map((f) => f.id)).toEqual([flour.id]);
    });
});
