import { test, expect } from "bun:test";
import { toDrinks, fromDrinks, isDrinkUnit, DRINK_UNITS } from "./alcohol.js";
test("fromDrinks is the inverse of toDrinks", () => {
    expect(fromDrinks(1, "us")).toBe(14);
    expect(fromDrinks(2, "us")).toBe(28);
    expect(fromDrinks(1, "uk")).toBe(7.89);
    for (const unit of DRINK_UNITS) {
        for (const n of [0.5, 1, 2, 3.5]) {
            expect(toDrinks(fromDrinks(n, unit), unit)).toBe(n);
        }
    }
});
test("isDrinkUnit guards us/uk only", () => {
    expect(isDrinkUnit("us")).toBe(true);
    expect(isDrinkUnit("uk")).toBe(true);
    expect(isDrinkUnit("US")).toBe(false);
    expect(isDrinkUnit("au")).toBe(false);
    expect(isDrinkUnit("")).toBe(false);
    expect(isDrinkUnit(undefined)).toBe(false);
    for (const u of DRINK_UNITS) expect(isDrinkUnit(u)).toBe(true);
});
