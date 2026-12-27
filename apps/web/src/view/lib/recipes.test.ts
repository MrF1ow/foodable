import { describe, test, expect } from "bun:test";
import { newFood, type Food } from "./foods.js";
import {
    macrosForPerson,
    measuredNote,
    recipeHighProtein,
    recipeIngredientGaps,
    recipeSteps,
    recipeTotalMinutes,
    toTasteNote,
    type RecipeIngredient,
} from "./recipes.js";

const HH = "hh-1";
const ALICE = "alice";

test("recipeSteps splits lines and drops typed numbering", () => {
    expect(recipeSteps(null)).toEqual([]);
    expect(recipeSteps("  \n ")).toEqual([]);
    expect(
        recipeSteps("1. Boil water\n2) Add pasta\n\nStep 3: Drain\n- Serve"),
    ).toEqual(["Boil water", "Add pasta", "Drain", "Serve"]);
    expect(recipeSteps("1.5 cups flour into a bowl\r\nWhisk")).toEqual([
        "1.5 cups flour into a bowl",
        "Whisk",
    ]);
});

test("recipeSteps treats paragraphs as steps when blank lines separate them", () => {
    expect(
        recipeSteps(
            "Heat the oil\nin a large pan.\n\n2. Add onions\nand stir.",
        ),
    ).toEqual(["Heat the oil in a large pan.", "Add onions and stir."]);
});

test("recipeSteps wraps unnumbered lines into the numbered step above", () => {
    expect(recipeSteps("1. Boil the water\nwith salt\n2. Add pasta")).toEqual([
        "Boil the water with salt",
        "Add pasta",
    ]);
});
const verifiedRecipeBase = {
    id: "r-filter",
    householdId: HH,
    creatorId: ALICE,
    name: "Filter test",
    yieldPortions: 2,
    instructions: "Go",
    sourceUrl: null,
    tags: [],
    notes: null,
    prepMinutes: null as number | null,
    cookMinutes: null as number | null,
    verification: "verified" as const,
    updatedAt: "2026-01-01T00:00:00.000Z",
};

const emptyMacros = {
    calories: null,
    protein_g: null,
    carbs_g: null,
    fat_g: null,
    fiber_g: null,
    sugar_g: null,
    alcohol_g: null,
    incomplete: true,
    incompleteReasons: [],
    gaps: [],
};

test("recipeTotalMinutes sums prep and cook when both known", () => {
    expect(
        recipeTotalMinutes({
            ...verifiedRecipeBase,
            prepMinutes: 10,
            cookMinutes: 15,
        }),
    ).toBe(25);
    expect(recipeTotalMinutes({ ...verifiedRecipeBase, prepMinutes: 5 })).toBe(
        null,
    );
    expect(
        recipeTotalMinutes({ ...verifiedRecipeBase, cookMinutes: 20 }),
    ).toBeNull();
    expect(recipeTotalMinutes(verifiedRecipeBase)).toBeNull();
});

test("recipeHighProtein uses 25% kcal from protein boundary", () => {
    expect(
        recipeHighProtein({ ...emptyMacros, calories: 400, protein_g: 25 }),
    ).toBe(true);
    expect(
        recipeHighProtein({ ...emptyMacros, calories: 400, protein_g: 24.9 }),
    ).toBe(false);
    expect(
        recipeHighProtein({ ...emptyMacros, calories: null, protein_g: 30 }),
    ).toBe(false);
    expect(
        recipeHighProtein({ ...emptyMacros, calories: 400, protein_g: null }),
    ).toBe(false);
});

describe("editing a recipe's lines from the app", () => {
    test("toTasteNote keeps the person's words and adds to taste unless the note already says it is not measured", () => {
        expect(toTasteNote(null)).toBe("to taste");
        expect(toTasteNote("  ")).toBe("to taste");
        expect(toTasteNote("finely chopped")).toBe("finely chopped, to taste");
        expect(toTasteNote(" sliced ")).toBe("sliced, to taste");
        expect(toTasteNote("to taste")).toBe("to taste");
        expect(toTasteNote("a pinch, optional")).toBe("a pinch, optional");
    });

    test("measuredNote takes the added to taste back off once the line has an amount", () => {
        expect(measuredNote("to taste")).toBeNull();
        expect(measuredNote(" To taste ")).toBeNull();
        expect(measuredNote("finely chopped, to taste")).toBe("finely chopped");
        expect(measuredNote("sliced")).toBe("sliced");
        expect(measuredNote("")).toBeNull();
        expect(measuredNote(null)).toBeNull();
        // Only a trailing "to taste" is the one the sheet added.
        expect(measuredNote("to taste, then more")).toBe("to taste, then more");
    });
});

describe("a recipe line of a food whose numbers are one serving's", () => {
    const line = (
        id: string,
        name: string,
        amount: number,
        unit: string,
        foodId: string,
    ): RecipeIngredient => ({
        id,
        householdId: HH,
        recipeId: "r-burrito",
        kind: "food",
        displayName: name,
        quantity: { amount, unit },
        foodId,
        sortOrder: 0,
        note: null,
    });
    const burrito: Food = {
        ...newFood({
            householdId: HH,
            kind: "food",
            name: "Burrito",
            calories: 850,
            proteinG: 35,
            carbsG: 90,
            fatG: 38,
        }),
        id: "f-burrito",
        quickLogged: true,
        perServing: true,
    };
    const rice: Food = {
        ...newFood({
            householdId: HH,
            kind: "food",
            name: "Rice",
            calories: 130,
            proteinG: 3,
            carbsG: 28,
            fatG: 0.3,
        }),
        id: "f-rice",
    };
    const foods = new Map([
        [burrito.id, burrito],
        [rice.id, rice],
    ]);

    test("a line in g, ml or any weight or volume is a gap of no nutrition, in the words the page always had", () => {
        for (const [amount, unit] of [
            [300, "g"],
            [300, "ml"],
            [2, "cup"],
            [1, "oz"],
        ] as const) {
            const gaps = recipeIngredientGaps(
                line("i1", "Burrito", amount, unit, burrito.id),
                burrito,
            );
            expect(gaps.map((g) => [g.reason, g.message])).toEqual([
                [
                    "no_nutrition",
                    "Burrito: no nutrition — add it, or pick a usual product",
                ],
            ]);
        }
    });

    test("a line in each counts, and asks for no weight per each", () => {
        expect(
            recipeIngredientGaps(
                line("i1", "Burrito", 2, "each", burrito.id),
                burrito,
            ),
        ).toEqual([]);
        // A weight it kept from an old edit changes nothing while it is per serving.
        expect(
            recipeIngredientGaps(line("i1", "Burrito", 2, "each", burrito.id), {
                ...burrito,
                gramsPerEach: 340,
            }),
        ).toEqual([]);
    });

    test("a food with no numbers at all and a weight line is one gap of no nutrition, not two", () => {
        const bare: Food = {
            ...burrito,
            calories: null,
            proteinG: null,
            carbsG: null,
            fatG: null,
        };
        const gaps = recipeIngredientGaps(
            line("i1", "Burrito", 300, "g", burrito.id),
            bare,
        );
        expect(gaps.map((g) => g.reason)).toEqual(["no_nutrition"]);
    });

    test("a unit that is no quantity at all stays an unknown unit", () => {
        const gaps = recipeIngredientGaps(
            line("i1", "Burrito", 1, "bunch", burrito.id),
            burrito,
        );
        expect(gaps.map((g) => [g.reason, g.message])).toEqual([
            ["unknown_unit", "Burrito: unknown unit"],
        ]);
    });

    test("two each of it beside 100 g of rice is the sum of both, and the recipe is complete", () => {
        const macros = macrosForPerson(
            [
                line("i1", "Burrito", 2, "each", burrito.id),
                line("i2", "Rice", 100, "g", rice.id),
            ],
            1,
            1,
            foods,
        );
        expect(macros.calories).toBe(1830);
        expect(macros.incomplete).toBe(false);
    });

    test("300 g of it beside 100 g of rice counts only the rice and marks the recipe incomplete", () => {
        const macros = macrosForPerson(
            [
                line("i1", "Burrito", 300, "g", burrito.id),
                line("i2", "Rice", 100, "g", rice.id),
            ],
            1,
            1,
            foods,
        );
        expect(macros.calories).toBe(130);
        expect(macros.incomplete).toBe(true);
    });

    test("under a usual product with numbers it is no longer per serving, and its grams count", () => {
        const underUsual: Food = {
            ...burrito,
            perServing: undefined,
            calories: 200,
            proteinG: 8,
            carbsG: 25,
            fatG: 7,
            gramsPerEach: 250,
        };
        delete underUsual.perServing;
        const item = line("i1", "Burrito", 300, "g", burrito.id);
        expect(recipeIngredientGaps(item, underUsual)).toEqual([]);
        expect(
            macrosForPerson([item], 1, 1, new Map([[burrito.id, underUsual]])),
        ).toMatchObject({ calories: 600, incomplete: false });
    });
});
