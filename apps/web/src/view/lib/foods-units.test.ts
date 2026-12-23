import { describe, expect, test } from "bun:test";
import {
    canonicalUnitText,
    convertQuantity,
    resolveQuantityUnit,
} from "./quantity.js";

describe("unit table", () => {
    test("spellings resolve to one unit, unknown ones stay as written", () => {
        expect(resolveQuantityUnit("Cups")).toBe("cup");
        expect(resolveQuantityUnit(" tablespoons ")).toBe("tbsp");
        expect(resolveQuantityUnit("Litres")).toBe("l");
        expect(resolveQuantityUnit("pints")).toBe("pint");
        expect(resolveQuantityUnit("qt.")).toBe("quart");
        expect(resolveQuantityUnit("fluid ounces")).toBe("fl oz");
        expect(resolveQuantityUnit("kilograms")).toBe("kg");
        // Ambiguous shorthands are refused, not guessed.
        expect(resolveQuantityUnit("T")).toBeNull();
        expect(resolveQuantityUnit("c")).toBeNull();
        expect(resolveQuantityUnit("clove")).toBeNull();
        expect(canonicalUnitText(" Pints ")).toBe("pint");
        expect(canonicalUnitText(" bag ")).toBe("bag");
    });

    test("the new volume and mass units convert by definition", () => {
        expect(convertQuantity({ amount: 1, unit: "pint" }, "ml").amount).toBe(
            473.2,
        );
        expect(
            convertQuantity({ amount: 1, unit: "quart" }, "pint").amount,
        ).toBe(2);
        expect(
            convertQuantity({ amount: 1, unit: "gallon" }, "quart").amount,
        ).toBe(4);
        expect(convertQuantity({ amount: 2, unit: "l" }, "ml").amount).toBe(
            2000,
        );
        expect(convertQuantity({ amount: 1.5, unit: "kg" }, "g").amount).toBe(
            1500,
        );
        expect(convertQuantity({ amount: 500, unit: "mg" }, "g").amount).toBe(
            0.5,
        );
    });
});
