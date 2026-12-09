import { describe, test, expect } from "bun:test";
import {
    recipeSteps,
    recipeHighProtein,
    recipeTotalMinutes,
    toTasteNote,
    measuredNote,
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
