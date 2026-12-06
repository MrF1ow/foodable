// recipeMentionWarnings: the web's adapter that loads what findMissingMentions
// needs (ported from d3bb0311's recipe-mentions-check.test.ts; the adding and
// dismissing halves moved to the api with the recipe writes).
import { describe, expect, test } from "bun:test";
import { newFood, type Food, type FoodReads } from "./foods.js";
import type { RecipeImport } from "./recipe-import.js";
import { recipeMentionWarnings } from "./recipe-mentions-check.js";
import type { Recipe, RecipeIngredient, RecipeReads } from "./recipes.js";

const HH = "hh-1";
const RECIPE = "recipe-1";

function importRow(dismissedMentions: string[] = []): RecipeImport {
    return {
        recipeId: RECIPE,
        householdId: HH,
        sourceKind: "website",
        sourceUrl: "https://www.slowfoodmama.com/pad-see-ew",
        sourceText: null,
        sourceTextOrigin: null,
        transcript: null,
        credit: null,
        unresolvedLines: [],
        problems: [],
        dismissedMentions,
        importedAt: "2026-11-01T10:00:00.000Z",
    };
}

function catalog(foods: Food[]): FoodReads {
    return {
        listFoods: async () => foods,
        getFoodsByIds: async (_h, ids) =>
            new Map(
                foods.filter((f) => ids.includes(f.id)).map((f) => [f.id, f]),
            ),
        listAllAliases: async () => new Map(),
    };
}

/** A reader that fails the test when it is read: what was loaded is enough. */
const unread = new Proxy({} as RecipeReads, {
    get: (_t, name) => () => {
        throw new Error(`read ${String(name)} again`);
    },
});

function recipe(steps: string): Recipe {
    return { id: RECIPE, householdId: HH, instructions: steps } as Recipe;
}

function line(name: string, foodId: string | null = null): RecipeIngredient {
    return { displayName: name, foodId } as RecipeIngredient;
}

const PAD_SEE_EW = [
    line("wide rice noodles"),
    line("chopped Chinese broccoli"),
    line("soy sauce"),
    line("oyster sauce"),
];

const SCRAMBLE =
    "Soak the noodles until pliable.\nHeat a wok, push the broccoli aside, and scramble 2 lightly beaten eggs.";

async function warn(
    steps: string,
    ingredients: RecipeIngredient[],
    foods: Food[] = [],
    imported: RecipeImport | null = importRow(),
) {
    return (
        await recipeMentionWarnings(
            { recipes: unread, foods: catalog(foods) },
            HH,
            RECIPE,
            { recipe: recipe(steps), ingredients, importRow: imported },
        )
    ).map((w) => w.key);
}

describe("recipeMentionWarnings", () => {
    test("an imported Pad See Ew warns about the egg its steps scramble", async () => {
        expect(await warn(SCRAMBLE, PAD_SEE_EW)).toEqual(["egg"]);
    });

    test("a recipe with no import row gets no warnings, and reads nothing", async () => {
        expect(await warn(SCRAMBLE, PAD_SEE_EW, [], null)).toEqual([]);
    });

    test("a dismissed food stops warning", async () => {
        expect(
            await warn(SCRAMBLE, PAD_SEE_EW, [], importRow(["egg"])),
        ).toEqual([]);
    });

    test("the recipe, ingredients and import row it is handed are not read again", async () => {
        // `unread` throws on any read: the loaded rows are all it uses.
        expect(await warn(SCRAMBLE, PAD_SEE_EW)).toEqual(["egg"]);
    });
});

describe("an ingredient that is a brand's product covers the plain food's mention", () => {
    function withProduct(plainName: string, productName: string) {
        const plain = newFood({
            householdId: HH,
            kind: "food",
            name: plainName,
        });
        const product = newFood({
            householdId: HH,
            kind: "food",
            name: productName,
            brand: "Brand",
            genericFoodId: plain.id,
        });
        return {
            foods: [plain, product],
            lines: [line("rice"), line(product.name, product.id)],
        };
    }

    test("a product of Cream cheese covers 'the cream cheese' though its own name lacks the words", async () => {
        const { foods, lines } = withProduct(
            "Cream cheese",
            "Philadelphia Original",
        );
        expect(
            await warn(
                "Fry the rice.\nBeat the cream cheese until smooth.",
                lines,
                foods,
            ),
        ).toEqual([]);
    });

    test("a product of Eggs covers a scrambled egg", async () => {
        const { foods, lines } = withProduct("Eggs", "Happy Hens Free Range");
        expect(
            await warn(
                "Fry the rice.\nWhisk 2 eggs and pour in.",
                lines,
                foods,
            ),
        ).toEqual([]);
    });

    test("a product of another food leaves the gap showing", async () => {
        const { foods, lines } = withProduct("Butter", "Happy Hens Free Range");
        expect(
            await warn(
                "Fry the rice.\nWhisk 2 eggs and pour in.",
                lines,
                foods,
            ),
        ).toEqual(["egg"]);
    });
});
