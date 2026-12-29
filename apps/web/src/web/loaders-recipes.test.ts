import { expect, test } from "bun:test";
import type { Recipe } from "../view/lib/recipes.js";
import type { RecipeImport } from "../view/lib/recipe-import.js";
import type { RecipeSet } from "../view/recipes.js";
import { draftProblems } from "./loaders-recipes.js";

const RECIPE: Recipe = {
    id: "r1",
    householdId: "hh-1",
    creatorId: "u1",
    name: "Shrimp rice",
    yieldPortions: 2,
    instructions: "Cook.",
    sourceUrl: null,
    tags: [],
    notes: null,
    prepMinutes: null,
    cookMinutes: null,
    verification: "unverified",
    updatedAt: "2026-01-01T00:00:00.000Z",
};

function setWith(
    unresolvedLines: string[],
    problems: RecipeImport["problems"],
): RecipeSet {
    return {
        recipes: [RECIPE],
        ingredients: [],
        overrides: [],
        portions: [],
        imports: [
            {
                recipeId: "r1",
                householdId: "hh-1",
                sourceKind: "text",
                sourceUrl: null,
                sourceText: null,
                sourceTextOrigin: null,
                transcript: null,
                credit: null,
                unresolvedLines,
                problems,
                dismissedMentions: [],
                importedAt: "2026-01-01T00:00:00.000Z",
            },
        ],
        favouriteIds: [],
    };
}

test("a draft's problem for a not-found line carries the api's message and what it read", () => {
    const set = setWith(
        ["1 lb shrimp, peeled", "a pinch of love"],
        [
            {
                code: "unresolved_lines",
                message: "x",
                ingredientId: null,
                line: "1 lb shrimp, peeled",
                reason: "not_found",
                name: "shrimp",
                amount: 1,
                unit: "lb",
                note: "peeled",
            },
            {
                code: "unresolved_lines",
                message: "y",
                ingredientId: null,
                line: "a pinch of love",
            },
        ],
    );
    const lines = draftProblems(set, "r1").filter((p) => p.line);
    expect(lines).toEqual([
        {
            message:
                '"1 lb shrimp, peeled" was not found. Pick a food for it, or add one.',
            ingredientId: null,
            line: "1 lb shrimp, peeled",
            reason: "not_found",
            name: "shrimp",
            amount: 1,
            unit: "lb",
            note: "peeled",
        },
        {
            message: '"a pinch of love" couldn\'t be read as an ingredient.',
            ingredientId: null,
            line: "a pinch of love",
        },
    ]);
});
