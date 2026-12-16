/**
 * Which recipe uses each expiring item. Pure and serialisable: callers pass
 * data the page already loaded (recipes with their ingredients and per-portion
 * macros, the stock, the expiring items) and get plain objects back.
 */

import type { FridgeItem } from "./fridge.js";
import { familyIdOf } from "./food-quantity.js";
import { sameFood, type LinkedNeed } from "./linking.js";
import {
    macrosForPerson,
    recipeCanMakeNow,
    recipeTotalMinutes,
    type RecipeFilterRow,
} from "./recipes.js";
import type { Food } from "./foods.js";
import type { RecipesListPrefetch } from "./notices-for.js";

/** A recipe with its ingredients and the macros of one portion. */
export type SuggestionRecipe = RecipeFilterRow;

/** The part of a fridge item the Use soon helpers read. */
export type ExpiringItem = Pick<
    FridgeItem,
    "id" | "displayName" | "foodId" | "expiresOn"
>;

export type ExpiringRecipe = {
    recipeId: string;
    name: string;
    /** Macros of one portion are not fully known. */
    incomplete: boolean;
};

export type ExpiringUse = {
    item: { id: string; displayName: string; expiresOn: string };
    /** Cookable recipes that use the item, best first (the "Use in:" line). */
    recipes: ExpiringRecipe[];
};

type DatedItem = ExpiringItem & { expiresOn: string };

/** Expiring items with a date, soonest first, ties by name then id. */
function datedItems(expiring: readonly ExpiringItem[]): DatedItem[] {
    return expiring
        .filter((item): item is DatedItem => Boolean(item.expiresOn))
        .sort(
            (a, b) =>
                a.expiresOn.localeCompare(b.expiresOn) ||
                a.displayName.localeCompare(b.displayName) ||
                a.id.localeCompare(b.id),
        );
}

/** The expiring items a recipe uses (ingredient and item are the same food). */
function usedItems(
    row: SuggestionRecipe,
    items: readonly DatedItem[],
    foodsById: ReadonlyMap<string, Food>,
): DatedItem[] {
    return items.filter((item) =>
        row.ingredients.some((ingredient) =>
            sameFood(
                { quantity: ingredient.quantity, foodId: ingredient.foodId },
                { quantity: null, foodId: item.foodId },
                foodsById,
            ),
        ),
    );
}

/**
 * The first item of each food family in `items`, which must already be sorted
 * soonest first, so two packs of the same food count once, at the date that
 * goes off first.
 */
function onePerFood(
    items: readonly DatedItem[],
    foodsById: ReadonlyMap<string, Food>,
): DatedItem[] {
    const seen = new Set<string>();
    return items.filter((item) => {
        const key = item.foodId
            ? `food:${familyIdOf(item.foodId, foodsById)}`
            : `item:${item.id}`;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
    });
}

/**
 * For each expiring item (soonest first), the cookable recipes that use it.
 * Recipes with incomplete macros are allowed here: the line only names a
 * recipe, it does not claim a fit. Within an item, recipes with fully known
 * macros come first, then those using more expiring items, then name and id;
 * `recipes[0]` is the one for the "Use in: ..." line. Items no cookable recipe
 * uses are returned with an empty list so callers can align rows with items.
 */
export function recipesUsingExpiring(
    recipes: readonly SuggestionRecipe[],
    stock: LinkedNeed[],
    expiring: readonly ExpiringItem[],
    foodsById: ReadonlyMap<string, Food> = new Map(),
): ExpiringUse[] {
    const items = datedItems(expiring);
    const cookable = recipes
        .filter((row) =>
            recipeCanMakeNow(row.recipe, row.ingredients, stock, foodsById),
        )
        .map((row) => {
            const used = usedItems(row, items, foodsById);
            return {
                row,
                usedIds: new Set(used.map((item) => item.id)),
                usedCount: onePerFood(used, foodsById).length,
            };
        });

    return items.map((item) => {
        const matching = cookable
            .filter((c) => c.usedIds.has(item.id))
            .sort((a, b) => {
                const aDone = !a.row.macrosPerPortion.incomplete;
                const bDone = !b.row.macrosPerPortion.incomplete;
                if (aDone !== bDone) return aDone ? -1 : 1;
                if (a.usedCount !== b.usedCount) {
                    return b.usedCount - a.usedCount;
                }
                return (
                    a.row.recipe.name.localeCompare(b.row.recipe.name) ||
                    a.row.recipe.id.localeCompare(b.row.recipe.id)
                );
            });
        return {
            item: {
                id: item.id,
                displayName: item.displayName,
                expiresOn: item.expiresOn,
            },
            recipes: matching.map((c) => ({
                recipeId: c.row.recipe.id,
                name: c.row.recipe.name,
                incomplete: c.row.macrosPerPortion.incomplete,
            })),
        };
    });
}

/** Recipes as the Recipes page reads them, from data already loaded. */
export function recipeRowsFromPrefetch(
    prefetch: RecipesListPrefetch,
): SuggestionRecipe[] {
    const byRecipe = new Map<string, RecipesListPrefetch["allIngredients"]>();
    for (const row of prefetch.allIngredients) {
        const list = byRecipe.get(row.recipeId) ?? [];
        list.push(row);
        byRecipe.set(row.recipeId, list);
    }
    return prefetch.recipes.map((recipe) => {
        const ingredients = byRecipe.get(recipe.id) ?? [];
        return {
            recipe,
            ingredients,
            macrosPerPortion: macrosForPerson(
                ingredients,
                recipe.yieldPortions,
                1,
                prefetch.foodsById,
            ),
        };
    });
}

/**
 * The recipes that use each expiring item, plus the one cookable recipe that
 * uses the most of them (two or more; a recipe using a single item is already
 * that item's "Use in" line). Ties keep the first recipe in item order.
 */
export function useSoonFromPrefetch(
    prefetch: RecipesListPrefetch,
    expiring: readonly ExpiringItem[],
): {
    uses: ExpiringUse[];
    best: { row: SuggestionRecipe; itemCount: number } | null;
} {
    if (expiring.length === 0) return { uses: [], best: null };
    const rows = recipeRowsFromPrefetch(prefetch);
    const uses = recipesUsingExpiring(
        rows,
        prefetch.fridgeItems.map((item) => ({
            quantity: item.quantity,
            foodId: item.foodId,
        })),
        expiring,
        prefetch.foodsById,
    );
    const counts = new Map<string, number>();
    for (const use of uses) {
        for (const recipe of use.recipes) {
            counts.set(recipe.recipeId, (counts.get(recipe.recipeId) ?? 0) + 1);
        }
    }
    let best: { recipeId: string; count: number } | null = null;
    for (const use of uses) {
        for (const recipe of use.recipes) {
            const count = counts.get(recipe.recipeId) ?? 0;
            if (count >= 2 && (best == null || count > best.count)) {
                best = { recipeId: recipe.recipeId, count };
            }
        }
    }
    const row = best && rows.find((r) => r.recipe.id === best.recipeId);
    return {
        uses,
        best: best && row ? { row, itemCount: best.count } : null,
    };
}

export type UseSoonHighlight = {
    recipeId: string;
    name: string;
    /** How many of the expiring items the recipe uses. */
    itemCount: number;
    /** How many items are expiring. */
    totalItems: number;
    minutes: number | null;
    kcalPerPortion: number | null;
};

/** The recipes that use each expiring item, plus the one using the most. */
export function useSoonFor(
    prefetch: RecipesListPrefetch,
    expiring: readonly ExpiringItem[],
): { uses: ExpiringUse[]; highlight: UseSoonHighlight | null } {
    const { uses, best } = useSoonFromPrefetch(prefetch, expiring);
    if (best == null) return { uses, highlight: null };
    const { row, itemCount } = best;
    return {
        uses,
        highlight: {
            recipeId: row.recipe.id,
            name: row.recipe.name,
            itemCount,
            totalItems: uses.length,
            minutes: recipeTotalMinutes(row.recipe),
            kcalPerPortion: row.macrosPerPortion.incomplete
                ? null
                : row.macrosPerPortion.calories,
        },
    };
}
