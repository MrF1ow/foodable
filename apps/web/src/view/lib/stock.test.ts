import { test, expect } from "bun:test";
import { FoodsInputError } from "./foods.js";
import { RecipeInputError } from "./recipes.js";
import { RecipeUnverifiedError } from "./recipe-import.js";
import {
    expiryLevel,
    listExpiring,
    utcTodayFromDate,
    isCookPreviewUnavailable,
    StockInputError,
} from "./stock.js";

const HH = "hh-1";
test("expiryLevel uses UTC-day boundaries", () => {
    const today = utcTodayFromDate(new Date("2026-10-05T12:00:00.000Z"));
    expect(today).toBe("2026-10-05");
    expect(expiryLevel(null, today)).toBe(null);
    expect(expiryLevel("2026-10-03", today)).toBe("expired");
    expect(expiryLevel("2026-10-04", today)).toBe("expired");
    expect(expiryLevel("2026-10-05", today)).toBe("high");
    expect(expiryLevel("2026-10-06", today)).toBe("high");
    expect(expiryLevel("2026-10-07", today)).toBe("medium");
    expect(expiryLevel("2026-10-08", today)).toBe("medium");
    expect(expiryLevel("2026-10-09", today)).toBe("low");
    expect(expiryLevel("2026-10-12", today)).toBe("low");
    expect(expiryLevel("2026-10-13", today)).toBe(null);
});

test("listExpiring horizon is today through today+days inclusive", () => {
    const today = "2026-10-05";
    const items = [
        {
            id: "edge",
            householdId: HH,
            locationId: "loc",
            kind: "food" as const,
            displayName: "Edge",
            quantity: { amount: 1, unit: "each" },
            foodId: "f1",
            expiresOn: "2026-10-08",
        },
        {
            id: "past",
            householdId: HH,
            locationId: "loc",
            kind: "food" as const,
            displayName: "Past",
            quantity: { amount: 1, unit: "each" },
            foodId: "f2",
            expiresOn: "2026-10-09",
        },
    ];
    const listed = listExpiring(items, today, 3);
    expect(listed.map((i) => i.id)).toEqual(["edge"]);
});

test("list_expiring includes items within the window, oldest first", () => {
    const today = "2026-10-05";
    const listed = listExpiring(
        [
            {
                id: "later",
                householdId: HH,
                locationId: "loc",
                kind: "food",
                displayName: "Yogurt",
                quantity: { amount: 1, unit: "each" },
                foodId: "f1",
                expiresOn: "2026-10-20",
            },
            {
                id: "soon",
                householdId: HH,
                locationId: "loc",
                kind: "food",
                displayName: "Milk",
                quantity: { amount: 1, unit: "l" },
                foodId: "f2",
                expiresOn: "2026-10-07",
            },
            {
                id: "none",
                householdId: HH,
                locationId: "loc",
                kind: "food",
                displayName: "Rice",
                quantity: { amount: 500, unit: "g" },
                foodId: "f3",
            },
        ],
        today,
        3,
    );
    expect(listed.map((item) => item.id)).toEqual(["soon"]);
});
test("cook preview is unavailable for the four domain errors and nothing else", () => {
    expect(isCookPreviewUnavailable(new StockInputError("x"))).toBe(true);
    expect(isCookPreviewUnavailable(new RecipeInputError("x"))).toBe(true);
    expect(isCookPreviewUnavailable(new RecipeUnverifiedError("Soup"))).toBe(
        true,
    );
    expect(isCookPreviewUnavailable(new FoodsInputError("x"))).toBe(true);
    expect(isCookPreviewUnavailable(new Error("db down"))).toBe(false);
    expect(isCookPreviewUnavailable("nope")).toBe(false);
    expect(isCookPreviewUnavailable(null)).toBe(false);
});
