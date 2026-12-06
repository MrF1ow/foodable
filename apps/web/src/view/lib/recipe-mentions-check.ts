import { type Food, type FoodReads } from "./foods.js";
import type { RecipeImport } from "./recipe-import.js";
import { type MentionWarning, findMissingMentions } from "./recipe-mentions.js";
import {
    type Recipe,
    type RecipeIngredient,
    type RecipeReads,
} from "./recipes.js";

/**
 * The adapters around `findMissingMentions`: load what it needs, store a
 * dismissal, add a mentioned food as an ingredient. Warnings are computed on
 * every read and never stored, and only a recipe with an import row gets any:
 * a hand-made recipe is the person's own word.
 */

/** Household foods and aliases the steps can name, with their ids. */
async function mentionVocabulary(
    foods: FoodReads,
    householdId: string,
): Promise<{ name: string; foodId: string }[]> {
    const [all, aliases] = await Promise.all([
        foods.listFoods(householdId),
        foods.listAllAliases(householdId),
    ]);
    const out: { name: string; foodId: string }[] = [];
    for (const food of all) {
        // A supply is not a recipe ingredient, and a brand's product page is
        // reached through the plain food it belongs to.
        if (food.kind !== "food" || food.archivedAt) continue;
        if (food.genericFoodId) continue;
        out.push({ name: food.name, foodId: food.id });
        for (const alias of aliases.get(food.id) ?? []) {
            out.push({ name: alias, foodId: food.id });
        }
    }
    return out;
}

/** What a caller that already loaded the recipe can hand over to skip the reads. */
export type LoadedRecipe = {
    recipe?: Recipe;
    ingredients?: RecipeIngredient[];
    /** `null` is "loaded, and it has no import row". */
    importRow?: RecipeImport | null;
};

export async function recipeMentionWarnings(
    stores: { recipes: RecipeReads; foods: FoodReads },
    householdId: string,
    recipeId: string,
    loaded: LoadedRecipe = {},
): Promise<MentionWarning[]> {
    const importRow =
        loaded.importRow !== undefined
            ? loaded.importRow
            : await stores.recipes.getImport(householdId, recipeId);
    if (!importRow) return [];
    const recipe =
        loaded.recipe ??
        (await stores.recipes.getRecipe(householdId, recipeId));
    if (!recipe) return [];
    const ingredients =
        loaded.ingredients ??
        (await stores.recipes.listIngredients(householdId, recipeId));
    const linked = await stores.foods.getFoodsByIds(
        householdId,
        ingredients.flatMap((i) => (i.foodId ? [i.foodId] : [])),
    );
    // A brand's product stands for the plain food it belongs to.
    const plainIds = [
        ...new Set(
            [...linked.values()].flatMap((f) =>
                f.genericFoodId && !linked.has(f.genericFoodId)
                    ? [f.genericFoodId]
                    : [],
            ),
        ),
    ];
    const plain =
        plainIds.length > 0
            ? await stores.foods.getFoodsByIds(householdId, plainIds)
            : new Map<string, Food>();
    return findMissingMentions({
        instructions: recipe.instructions,
        ingredients: ingredients.map((i) => {
            const food = i.foodId ? linked.get(i.foodId) : undefined;
            const generic = food?.genericFoodId
                ? (linked.get(food.genericFoodId) ??
                  plain.get(food.genericFoodId))
                : undefined;
            return {
                name: i.displayName,
                foodName: food?.name ?? null,
                foodId: i.foodId,
                genericFoodId: food?.genericFoodId ?? null,
                genericFoodName: generic?.name ?? null,
            };
        }),
        vocabulary: await mentionVocabulary(stores.foods, householdId),
        dismissed: importRow.dismissedMentions,
    });
}
