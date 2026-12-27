import { test, expect } from "bun:test";
import { FoodsInputError, newFood } from "./foods.js";
import { RecipeInputError } from "./recipes.js";
import { RecipeUnverifiedError } from "./recipe-import.js";
import {
    expiryLevel,
    listExpiring,
    utcTodayFromDate,
    isCookPreviewUnavailable,
    planDecrement,
    previewCookRecipe,
    StockInputError,
} from "./stock.js";
import { amountInUnit } from "./linking.js";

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
                quantity: { amount: 480, unit: "g" },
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

test("a cook preview reads the conversion factors the api sent for each food", async () => {
    const eggs = newFood({ householdId: HH, kind: "food", name: "Eggs" });
    const recipe = {
        id: "r1",
        householdId: HH,
        creatorId: "u1",
        name: "Omelette",
        yieldPortions: 1,
        instructions: null,
        sourceUrl: null,
        tags: [],
        notes: null,
        prepMinutes: null,
        cookMinutes: null,
        verification: "verified" as const,
        updatedAt: "2026-12-01T00:00:00.000Z",
    };
    const line = {
        id: "i1",
        householdId: HH,
        recipeId: "r1",
        kind: "food" as const,
        displayName: "Eggs",
        quantity: { amount: 4, unit: "each" },
        foodId: eggs.id,
        sortOrder: 0,
        note: null,
    };
    const item = {
        id: "stock1",
        householdId: HH,
        locationId: "loc",
        kind: "food" as const,
        displayName: "Eggs",
        quantity: { amount: 480, unit: "g" },
        foodId: eggs.id,
    };
    const reads = {
        recipes: {
            getRecipe: async () => recipe,
            listIngredients: async () => [line],
        } as unknown as Parameters<typeof previewCookRecipe>[0],
        fridge: {
            listItems: async () => [item],
        } as unknown as Parameters<typeof previewCookRecipe>[1],
        foods: {
            listFoods: async () => [eggs],
            getFoodsByIds: async () => new Map([[eggs.id, eggs]]),
        } as unknown as Parameters<typeof previewCookRecipe>[2],
    };
    const input = { householdId: HH, recipeId: "r1", totalPortions: 1 };
    // The plain food has no weight for one egg; the api says its usual
    // product's is 60 g, so four eggs leave 240 g of the 480 g.
    const withFactor = await previewCookRecipe(
        reads.recipes,
        reads.fridge,
        reads.foods,
        new Map([[eggs.id, { gramsPerEach: 60, gramsPerMl: null }]]),
        input,
    );
    expect(withFactor.lines.map((l) => [l.before, l.after, l.unit])).toEqual([
        [480, 240, "g"],
    ]);
    expect(withFactor.shortfalls).toEqual([]);
    // With nothing sent for the food the same cook cannot count the stock.
    const without = await previewCookRecipe(
        reads.recipes,
        reads.fridge,
        reads.foods,
        new Map(),
        input,
    );
    expect(without.lines).toEqual([]);
    expect(without.shortfalls.map((s) => s.unknownFactor)).toEqual([true]);
});

// One serving's numbers on either side of a family leave nothing to convert a
// piece by, whichever food is the row and whichever is the need.
const OTHER = {
    perServing: { gramsPerEach: null, gramsPerMl: null, perServing: true },
    ordinary: { gramsPerEach: 250, gramsPerMl: null },
};

test("an amount of a food's piece reads as a weight through a sibling's weight per piece only when neither is per serving", () => {
    const each = { amount: 2, unit: "each" };
    // Both ordinary: the row has no weight, its sibling's 250 g stands.
    expect(
        amountInUnit(
            each,
            "g",
            { gramsPerEach: null, gramsPerMl: null },
            OTHER.ordinary,
        ),
    ).toBe(500);
    // The row is one serving's numbers.
    expect(
        amountInUnit(each, "g", OTHER.perServing, OTHER.ordinary),
    ).toBeNull();
    // The sibling asked for is one serving's numbers.
    expect(
        amountInUnit(each, "g", OTHER.ordinary, OTHER.perServing),
    ).toBeNull();
    // And a weight asked for in pieces of it.
    expect(
        amountInUnit(
            { amount: 500, unit: "g" },
            "each",
            OTHER.ordinary,
            OTHER.perServing,
        ),
    ).toBeNull();
    expect(
        amountInUnit(
            { amount: 500, unit: "g" },
            "each",
            OTHER.perServing,
            OTHER.ordinary,
        ),
    ).toBeNull();
    // Mass to mass never needed a factor.
    expect(
        amountInUnit(
            { amount: 1, unit: "kg" },
            "g",
            OTHER.perServing,
            OTHER.perServing,
        ),
    ).toBe(1000);
});

test("a decrement of a family's weight leaves a quick log's pieces alone, whichever of the two is the row", () => {
    const plain = {
        ...newFood({
            householdId: HH,
            kind: "food",
            name: "Burrito",
            gramsPerEach: 250,
        }),
        id: "f-plain",
    };
    const quick = {
        ...newFood({ householdId: HH, kind: "food", name: "Quick burrito" }),
        id: "f-quick",
        genericFoodId: "f-plain",
        quickLogged: true,
        perServing: true as const,
    };
    const item = (foodId: string) => ({
        id: "i1",
        householdId: HH,
        locationId: "l1",
        kind: "food" as const,
        displayName: "Burrito",
        quantity: { amount: 2, unit: "each" },
        foodId,
        expiresOn: null,
    });
    const family = new Map([
        [plain.id, plain],
        [quick.id, quick],
    ]);
    const input = { foodId: plain.id, delta: -300, unit: "g" };
    // The row is the quick log's piece: a piece of it has no weight.
    const rowIsQuick = planDecrement(
        [item(quick.id)],
        family,
        plain,
        { gramsPerEach: 250, gramsPerMl: null },
        input,
    );
    expect(rowIsQuick.applied).toBe(0);
    expect(rowIsQuick.skippedForUnits).toBe(true);
    // The row is the plain food's piece, and the food asked for is the quick log.
    const needIsQuick = planDecrement(
        [item(plain.id)],
        family,
        quick,
        { gramsPerEach: null, gramsPerMl: null, perServing: true },
        { ...input, foodId: quick.id },
    );
    expect(needIsQuick.applied).toBe(0);
    expect(needIsQuick.skippedForUnits).toBe(true);
    // Neither is: the plain food's weight converts, as it always did.
    const ordinary = planDecrement(
        [item(plain.id)],
        family,
        plain,
        { gramsPerEach: 250, gramsPerMl: null },
        input,
    );
    expect(ordinary.applied).toBe(300);
    expect(ordinary.skippedForUnits).toBe(false);
});
