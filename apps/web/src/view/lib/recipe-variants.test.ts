import { describe, expect, test } from "bun:test";
import { newFood, type Food } from "./foods.js";
import {
    compareVersions,
    overrideKey,
    recipeNeeds,
    versionDifferences,
    variantFor,
    type RecipeVariantOverride,
} from "./recipe-variants.js";
import { macrosForPerson, type RecipeIngredient } from "./recipes.js";

const HH = "hh-1";

/** The key the compare read gives one person's change, read from the store. */

const R = "recipe-1";
const ALICE = "alice";
const BOB = "bob";

function ing(
    id: string,
    name: string,
    amount: number | null,
    unit: string,
    foodId: string,
    sortOrder: number,
): RecipeIngredient {
    return {
        id,
        householdId: HH,
        recipeId: R,
        kind: "food",
        displayName: name,
        quantity: amount == null ? null : { amount, unit },
        foodId,
        sortOrder,
        note: null,
    };
}

let tick = 0;
function over(
    userId: string,
    action: RecipeVariantOverride["action"],
    extra: Partial<RecipeVariantOverride> = {},
): RecipeVariantOverride {
    tick += 1;
    return {
        id: `o${tick}`,
        householdId: HH,
        recipeId: R,
        userId,
        ingredientId: null,
        action,
        amount: null,
        unit: null,
        foodId: null,
        displayName: null,
        createdAt: new Date(Date.UTC(2026, 0, 1, 0, 0, tick)).toISOString(),
        updatedAt: new Date(Date.UTC(2026, 0, 1, 0, 0, tick)).toISOString(),
        ...extra,
    };
}

const PASTA = ing("i1", "Pasta", 400, "g", "f-pasta", 0);
const CHEESE = ing("i2", "Cheese", 200, "g", "f-cheese", 1);
const SALT = ing("i3", "Salt", null, "g", "f-salt", 2);
const BASE = [PASTA, CHEESE, SALT];
const recipe = { id: R, ingredients: BASE };

describe("variantFor", () => {
    test("with no overrides a version is the base", () => {
        const v = variantFor(recipe, [], ALICE);
        expect(v.ingredients.map((i) => [i.displayName, i.quantity])).toEqual([
            ["Pasta", { amount: 400, unit: "g" }],
            ["Cheese", { amount: 200, unit: "g" }],
            ["Salt", null],
        ]);
        expect(v.removed).toEqual([]);
        expect(v.overrideCount).toBe(0);
        expect(v.ingredients.every((i) => i.change === null)).toBe(true);
    });

    test("an override wins over the base amount, and only for its person", () => {
        const overrides = [
            over(ALICE, "amount", {
                ingredientId: "i2",
                amount: 50,
                unit: "g",
            }),
        ];
        const alice = variantFor(recipe, overrides, ALICE);
        expect(alice.ingredients[1]?.quantity).toEqual({
            amount: 50,
            unit: "g",
        });
        expect(alice.ingredients[1]?.change).toBe("amount");
        expect(alice.overrideCount).toBe(1);
        const bob = variantFor(recipe, overrides, BOB);
        expect(bob.ingredients[1]?.quantity).toEqual({
            amount: 200,
            unit: "g",
        });
    });

    test("an amount override with no amount makes it to taste", () => {
        const v = variantFor(
            recipe,
            [over(ALICE, "amount", { ingredientId: "i2", unit: "g" })],
            ALICE,
        );
        expect(v.ingredients[1]?.quantity).toBeNull();
    });

    test("a base edit flows to a version unless that version overrides the ingredient", () => {
        const overrides = [
            over(ALICE, "amount", {
                ingredientId: "i2",
                amount: 50,
                unit: "g",
            }),
        ];
        const edited = [
            { ...PASTA, quantity: { amount: 500, unit: "g" } },
            { ...CHEESE, quantity: { amount: 300, unit: "g" } },
            SALT,
        ];
        const v = variantFor({ id: R, ingredients: edited }, overrides, ALICE);
        // Pasta follows the base edit; cheese keeps Alice's own amount.
        expect(v.ingredients[0]?.quantity).toEqual({ amount: 500, unit: "g" });
        expect(v.ingredients[1]?.quantity).toEqual({ amount: 50, unit: "g" });
    });

    test("a removed ingredient is left out and listed as removed", () => {
        const v = variantFor(
            recipe,
            [over(ALICE, "remove", { ingredientId: "i2" })],
            ALICE,
        );
        expect(v.ingredients.map((i) => i.displayName)).toEqual([
            "Pasta",
            "Salt",
        ]);
        expect(v.removed.map((i) => i.id)).toEqual(["i2"]);
        expect(v.overrideCount).toBe(1);
    });

    test("an override on an ingredient the base no longer has does nothing", () => {
        const v = variantFor(
            { id: R, ingredients: [PASTA, SALT] },
            [
                over(ALICE, "remove", { ingredientId: "i2" }),
                over(ALICE, "amount", {
                    ingredientId: "i2",
                    amount: 9,
                    unit: "g",
                }),
            ],
            ALICE,
        );
        expect(v.ingredients.map((i) => i.displayName)).toEqual([
            "Pasta",
            "Salt",
        ]);
        expect(v.removed).toEqual([]);
        expect(v.overrideCount).toBe(0);
    });

    test("a swapped food keeps its place and the base amount unless one is given", () => {
        const swapped = variantFor(
            recipe,
            [
                over(ALICE, "food", {
                    ingredientId: "i2",
                    foodId: "f-vegan",
                    displayName: "Vegan cheese",
                }),
            ],
            ALICE,
        );
        expect(swapped.ingredients[1]).toMatchObject({
            displayName: "Vegan cheese",
            foodId: "f-vegan",
            quantity: { amount: 200, unit: "g" },
            change: "food",
            baseIngredientId: "i2",
        });
        const withAmount = variantFor(
            recipe,
            [
                over(ALICE, "food", {
                    ingredientId: "i2",
                    foodId: "f-vegan",
                    displayName: "Vegan cheese",
                    amount: 100,
                    unit: "g",
                }),
            ],
            ALICE,
        );
        expect(withAmount.ingredients[1]?.quantity).toEqual({
            amount: 100,
            unit: "g",
        });
    });

    test("an added ingredient comes after the base ones, oldest first", () => {
        const v = variantFor(
            recipe,
            [
                over(ALICE, "add", {
                    foodId: "f-peas",
                    displayName: "Peas",
                    amount: 80,
                    unit: "g",
                }),
                over(ALICE, "add", {
                    foodId: "f-ham",
                    displayName: "Ham",
                    amount: 60,
                    unit: "g",
                }),
            ],
            ALICE,
        );
        expect(v.ingredients.map((i) => i.displayName)).toEqual([
            "Pasta",
            "Cheese",
            "Salt",
            "Peas",
            "Ham",
        ]);
        expect(v.ingredients[3]).toMatchObject({
            baseIngredientId: null,
            change: "add",
            foodId: "f-peas",
        });
        expect(v.overrideCount).toBe(2);
    });

    test("another recipe's overrides are ignored", () => {
        const v = variantFor(
            recipe,
            [
                over(ALICE, "remove", {
                    ingredientId: "i1",
                    recipeId: "other",
                }),
            ],
            ALICE,
        );
        expect(v.ingredients).toHaveLength(3);
    });
});

describe("macros per version", () => {
    function pastaFood(over2: Partial<Food>, id: string): Food {
        return {
            ...newFood({
                householdId: HH,
                kind: "food",
                name: id,
                calories: 100,
                proteinG: 10,
                carbsG: 0,
                fatG: 0,
            }),
            id,
            ...over2,
        };
    }

    test("each version's macros come from its own ingredients through the base macro path", () => {
        const foods = new Map<string, Food>([
            ["f-pasta", pastaFood({ calories: 350, proteinG: 12 }, "f-pasta")],
            [
                "f-cheese",
                pastaFood({ calories: 400, proteinG: 25 }, "f-cheese"),
            ],
            ["f-salt", pastaFood({ calories: 0, proteinG: 0 }, "f-salt")],
        ]);
        const base = macrosForPerson(BASE, 4, 1, foods);
        // 100 g pasta and 50 g cheese per portion.
        expect(base.calories).toBe(550);
        const lite = variantFor(
            recipe,
            [over(ALICE, "remove", { ingredientId: "i2" })],
            ALICE,
        );
        expect(macrosForPerson(lite.ingredients, 4, 1, foods).calories).toBe(
            350,
        );
        const doubled = variantFor(
            recipe,
            [
                over(BOB, "amount", {
                    ingredientId: "i2",
                    amount: 400,
                    unit: "g",
                }),
            ],
            BOB,
        );
        expect(macrosForPerson(doubled.ingredients, 4, 1, foods).calories).toBe(
            750,
        );
    });
});

describe("recipeNeeds", () => {
    // Yield 4: portions scale the base amounts by portions / 4.
    const amount = (lines: ReturnType<typeof recipeNeeds>, name: string) =>
        lines.filter((l) => l.displayName === name).map((l) => l.quantity);

    test("with no overrides it is the base scaled to the total", () => {
        const lines = recipeNeeds({
            ingredients: BASE,
            yieldPortions: 4,
            overrides: [],
            members: [
                { userId: ALICE, portions: 1 },
                { userId: BOB, portions: 1 },
            ],
            totalPortions: 2,
        });
        expect(amount(lines, "Pasta")).toEqual([{ amount: 200, unit: "g" }]);
        expect(amount(lines, "Cheese")).toEqual([{ amount: 100, unit: "g" }]);
        expect(amount(lines, "Salt")).toEqual([null]);
    });

    test("each member's portions use that member's version", () => {
        const lines = recipeNeeds({
            ingredients: BASE,
            yieldPortions: 4,
            overrides: [
                over(ALICE, "remove", { ingredientId: "i2" }),
                over(BOB, "amount", {
                    ingredientId: "i1",
                    amount: 800,
                    unit: "g",
                }),
            ],
            members: [
                { userId: ALICE, portions: 1 },
                { userId: BOB, portions: 2 },
            ],
            totalPortions: 3,
        });
        // Pasta: Alice 1/4 of 400 = 100, Bob 2/4 of 800 = 400.
        expect(amount(lines, "Pasta")).toEqual([{ amount: 500, unit: "g" }]);
        // Cheese: Alice leaves it out, Bob has the base: 2/4 of 200.
        expect(amount(lines, "Cheese")).toEqual([{ amount: 100, unit: "g" }]);
    });

    test("portions with nobody named count at the base", () => {
        const lines = recipeNeeds({
            ingredients: BASE,
            yieldPortions: 4,
            overrides: [over(ALICE, "remove", { ingredientId: "i1" })],
            members: [{ userId: ALICE, portions: 1 }],
            totalPortions: 4,
        });
        // Alice takes 1 portion without pasta; the other 3 are the base.
        expect(amount(lines, "Pasta")).toEqual([{ amount: 300, unit: "g" }]);
        expect(amount(lines, "Cheese")).toEqual([{ amount: 200, unit: "g" }]);
    });

    test("a total below the members' sum still serves every member", () => {
        const lines = recipeNeeds({
            ingredients: BASE,
            yieldPortions: 4,
            overrides: [],
            members: [{ userId: ALICE, portions: 2 }],
            totalPortions: 1,
        });
        expect(amount(lines, "Pasta")).toEqual([{ amount: 200, unit: "g" }]);
    });

    test("a swapped food is its own line, an added food joins the same food", () => {
        const lines = recipeNeeds({
            ingredients: BASE,
            yieldPortions: 4,
            overrides: [
                over(ALICE, "food", {
                    ingredientId: "i2",
                    foodId: "f-vegan",
                    displayName: "Vegan cheese",
                }),
                over(ALICE, "add", {
                    foodId: "f-peas",
                    displayName: "Peas",
                    amount: 40,
                    unit: "g",
                }),
                over(BOB, "add", {
                    foodId: "f-peas",
                    displayName: "Peas",
                    amount: 20,
                    unit: "g",
                }),
            ],
            members: [
                { userId: ALICE, portions: 2 },
                { userId: BOB, portions: 2 },
            ],
            totalPortions: 4,
        });
        // The swapped food stays at the cheese's place.
        expect(lines.map((l) => l.displayName)).toEqual([
            "Pasta",
            "Vegan cheese",
            "Cheese",
            "Salt",
            "Peas",
        ]);
        expect(amount(lines, "Cheese")).toEqual([{ amount: 100, unit: "g" }]);
        expect(amount(lines, "Vegan cheese")).toEqual([
            { amount: 100, unit: "g" },
        ]);
        // 2/4 of 40 + 2/4 of 20.
        expect(amount(lines, "Peas")).toEqual([{ amount: 30, unit: "g" }]);
    });

    test("one ingredient in two units stays two lines", () => {
        const lines = recipeNeeds({
            ingredients: BASE,
            yieldPortions: 4,
            overrides: [
                over(BOB, "amount", {
                    ingredientId: "i2",
                    amount: 2,
                    unit: "cup",
                }),
            ],
            members: [
                { userId: ALICE, portions: 4 },
                { userId: BOB, portions: 4 },
            ],
            totalPortions: 8,
        });
        expect(amount(lines, "Cheese")).toEqual([
            { amount: 200, unit: "g" },
            { amount: 2, unit: "cup" },
        ]);
    });

    test("a to-taste line goes when another version measures it", () => {
        const lines = recipeNeeds({
            ingredients: BASE,
            yieldPortions: 4,
            overrides: [
                over(BOB, "amount", {
                    ingredientId: "i3",
                    amount: 4,
                    unit: "g",
                }),
            ],
            members: [
                { userId: ALICE, portions: 2 },
                { userId: BOB, portions: 2 },
            ],
            totalPortions: 4,
        });
        expect(amount(lines, "Salt")).toEqual([{ amount: 2, unit: "g" }]);
    });
});

describe("recipeNeeds: added to taste", () => {
    test("an added food one person leaves to taste and another measures is one measured line", () => {
        const lines = recipeNeeds({
            ingredients: BASE,
            yieldPortions: 4,
            overrides: [
                over(ALICE, "add", {
                    foodId: "f-tofu",
                    displayName: "Tofu",
                    amount: null,
                    unit: null,
                }),
                over(BOB, "add", {
                    foodId: "f-tofu",
                    displayName: "Tofu",
                    amount: 100,
                    unit: "g",
                }),
            ],
            members: [
                { userId: ALICE, portions: 2 },
                { userId: BOB, portions: 2 },
            ],
            totalPortions: 4,
        });
        expect(lines.filter((l) => l.displayName === "Tofu")).toEqual([
            {
                displayName: "Tofu",
                foodId: "f-tofu",
                quantity: { amount: 50, unit: "g" },
            },
        ]);
    });
});

describe("member ids match in any case", () => {
    test("variantFor finds a version by an upper-case member id", () => {
        const rows = [over(ALICE, "remove", { ingredientId: "i1" })];
        const mine = variantFor(
            { id: R, ingredients: [PASTA] },
            rows,
            ALICE.toUpperCase(),
        );
        expect(mine.overrideCount).toBe(1);
        expect(mine.ingredients).toEqual([]);
    });

    test("recipeNeeds totals an upper-case member at their version", () => {
        const lines = recipeNeeds({
            ingredients: [PASTA],
            yieldPortions: 1,
            overrides: [over(ALICE, "remove", { ingredientId: "i1" })],
            members: [{ userId: ALICE.toUpperCase(), portions: 1 }],
            totalPortions: 1,
            recipeId: R,
        });
        expect(lines).toEqual([]);
    });
});

describe("comparing versions", () => {
    const CAROL = "carol";
    const overrides = [
        over(ALICE, "remove", { ingredientId: "i1" }),
        over(ALICE, "amount", { ingredientId: "i2", amount: 50, unit: "g" }),
        over(ALICE, "food", {
            ingredientId: "i3",
            foodId: "f-sea-salt",
            displayName: "Sea salt",
            amount: 2,
            unit: "g",
        }),
        over(ALICE, "add", {
            foodId: "f-peas",
            displayName: "Peas",
            amount: 40,
            unit: "g",
        }),
        over(BOB, "amount", { ingredientId: "i1", amount: 300, unit: "g" }),
    ];

    test("lists each kind of difference per person, against the base lines", () => {
        const view = compareVersions(recipe, overrides, [ALICE, BOB, CAROL]);
        expect(view.recipeId).toBe(R);
        expect(view.base.map((line) => line.displayName)).toEqual([
            "Pasta",
            "Cheese",
            "Salt",
        ]);
        const alice = view.versions.find((v) => v.userId === ALICE)!;
        expect(alice.differences.map((d) => d.kind)).toEqual([
            "removed",
            "amount",
            "swapped",
            "added",
        ]);
        expect(alice.differences[0]).toMatchObject({
            ref: "i1",
            ingredientId: "i1",
            displayName: "Pasta",
            base: { amount: 400, unit: "g" },
        });
        expect(alice.differences[1]).toMatchObject({
            ref: "i2",
            base: { amount: 200, unit: "g" },
            version: { amount: 50, unit: "g" },
        });
        expect(alice.differences[2]).toMatchObject({
            ref: "i3",
            displayName: "Salt",
            foodId: "f-sea-salt",
            foodName: "Sea salt",
            base: null,
            version: { amount: 2, unit: "g" },
        });
        expect(alice.differences[3]).toMatchObject({
            ingredientId: null,
            displayName: "Peas",
            foodId: "f-peas",
            version: { amount: 40, unit: "g" },
        });
        // An added line is named by its own id.
        expect(alice.differences[3]!.ref).toBe(overrides[3]!.id);
        expect(alice.overrideCount).toBe(4);
    });

    test("each difference carries the key of the stored row it shows", () => {
        const view = compareVersions(recipe, overrides, [ALICE]);
        expect(view.versions[0]!.differences.map((d) => d.rowKey)).toEqual(
            [overrides[0]!, overrides[1]!, overrides[2]!, overrides[3]!].map(
                overrideKey,
            ),
        );
    });

    test("says who has a version and who uses the base", () => {
        const view = compareVersions(recipe, overrides, [ALICE, BOB, CAROL]);
        expect(view.versions.map((v) => v.userId)).toEqual([ALICE, BOB]);
        expect(view.usingBase).toEqual([CAROL]);
    });

    test("ignores people who are not members, and a row on a deleted ingredient", () => {
        const view = compareVersions(
            recipe,
            [
                ...overrides,
                over("stranger", "remove", { ingredientId: "i1" }),
                over(CAROL, "remove", { ingredientId: "gone" }),
            ],
            [ALICE, BOB, CAROL],
        );
        expect(view.versions.map((v) => v.userId)).toEqual([ALICE, BOB]);
        expect(view.usingBase).toEqual([CAROL]);
    });

    test("versionDifferences is one person's list, and empty for the base", () => {
        expect(
            versionDifferences(recipe, overrides, BOB).map((d) => d.kind),
        ).toEqual(["amount"]);
        expect(versionDifferences(recipe, overrides, CAROL)).toEqual([]);
    });
});
