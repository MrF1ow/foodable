// The recipe pages' rows from the api (P17), as the TS types the page builders
// and the pure recipe and plan functions read. The api sends raw rows
// (`/api/v1/views/recipe-pages/*`); the readers below answer the store reads those
// functions make from these rows alone, in the api's order, so a page is worked
// out exactly as it was from the TS stores. A write through a reader is a bug:
// every write goes to the api.
import type { ApiSchemas } from "@foodable/contract";
import type { EffectiveFood, Food, FoodReads } from "./lib/foods.js";
import type { FridgeItem, FridgeSnapshot, FridgeReads } from "./lib/fridge.js";
import type { RecipesListPrefetch } from "./lib/notices-for.js";
import type { PlanRepeat, RecipePlan } from "./lib/plan.js";
import {
    loadPlanVersionSources,
    planRecipesOf,
    plansOfSavedRecipes,
    versionFoodIds,
    type PlanRecipe,
} from "./lib/plan-week.js";
import type {
    RecipeImport,
    RecipeProblemCode,
    RecipeSourceKind,
    RecipeTextOrigin,
} from "./lib/recipe-import.js";
import type {
    RecipeVariantOverride,
    VariantReads,
} from "./lib/recipe-variants.js";
import type {
    Recipe,
    RecipeIngredient,
    RecipePortion,
    RecipeReads,
} from "./lib/recipes.js";
import { effectiveFoodsOf, type Catalog } from "./kitchen.js";

export type ApiRecipeRows = ApiSchemas["RecipeRows"];
export type ApiPlanRows = ApiSchemas["PlanRows"];

export function recipeOf(row: ApiSchemas["RecipeRow"]): Recipe {
    return {
        id: row.id,
        householdId: row.household_id,
        creatorId: row.creator_id,
        name: row.name,
        yieldPortions: row.yield_portions,
        instructions: row.instructions ?? null,
        sourceUrl: row.source_url ?? null,
        tags: row.tags,
        notes: row.notes ?? null,
        prepMinutes: row.prep_minutes ?? null,
        cookMinutes: row.cook_minutes ?? null,
        verification: row.verification,
        draftExpiresAt:
            row.draft_expires_at == null
                ? null
                : new Date(row.draft_expires_at).toISOString(),
        updatedAt: row.updated_at ?? new Date().toISOString(),
    };
}

export function ingredientOf(
    row: ApiSchemas["IngredientRow"],
): RecipeIngredient {
    return {
        id: row.id,
        householdId: row.household_id,
        recipeId: row.recipe_id,
        kind: "food",
        displayName: row.display_name,
        quantity: row.quantity
            ? { amount: row.quantity.amount, unit: row.quantity.unit }
            : null,
        foodId: row.food_id ?? null,
        sortOrder: row.sort_order,
        note: row.note ?? null,
    };
}

export function overrideOf(
    row: ApiSchemas["OverrideRow"],
): RecipeVariantOverride {
    return {
        id: row.id,
        householdId: row.household_id,
        recipeId: row.recipe_id,
        userId: row.user_id,
        ingredientId: row.ingredient_id ?? null,
        action: row.action,
        amount: row.amount ?? null,
        unit: row.unit ?? null,
        foodId: row.food_id ?? null,
        displayName: row.display_name ?? null,
        createdAt: row.created_at,
        updatedAt: row.updated_at,
    };
}

export function portionOf(row: ApiSchemas["PortionRow"]): RecipePortion {
    return {
        recipeId: row.recipe_id,
        householdId: row.household_id,
        userId: row.user_id,
        portionCount: row.portion_count,
    };
}

export function importOf(row: ApiSchemas["ImportRow"]): RecipeImport {
    return {
        recipeId: row.recipe_id,
        householdId: row.household_id,
        sourceKind: row.source_kind as RecipeSourceKind,
        sourceUrl: row.source_url ?? null,
        sourceText: row.source_text ?? null,
        sourceTextOrigin: (row.source_text_origin ??
            null) as RecipeTextOrigin | null,
        transcript: row.transcript ?? null,
        credit: row.credit ?? null,
        unresolvedLines: row.unresolved_lines,
        problems: row.problems.map((p) => ({
            code: p.code as RecipeProblemCode,
            message: p.message,
            ingredientId: p.ingredient_id ?? null,
            line: p.line ?? null,
        })),
        dismissedMentions: row.dismissed_mentions,
        importedAt: row.imported_at,
    };
}

export function planOf(row: ApiSchemas["PlanRow"]): RecipePlan {
    return {
        id: row.id,
        householdId: row.household_id,
        recipeId: row.recipe_id,
        date: row.date,
        slot: row.slot,
        servings: row.servings,
        memberIds: row.member_ids,
        createdBy: row.created_by ?? null,
        createdAt: row.created_at,
        // A one-off plan has no `ruleId` at all, as the TS store read it.
        ...(row.rule_id ? { ruleId: row.rule_id } : {}),
    };
}
/** The recipe rows of a view, as the TS types. */
export type RecipeSet = {
    /** Saved recipes by name, then drafts by name. */
    recipes: Recipe[];
    ingredients: RecipeIngredient[];
    overrides: RecipeVariantOverride[];
    portions: RecipePortion[];
    imports: RecipeImport[];
    favouriteIds: string[];
};

export function recipeSetOf(rows: ApiRecipeRows): RecipeSet {
    return {
        recipes: rows.recipes.map(recipeOf),
        ingredients: rows.ingredients.map(ingredientOf),
        overrides: rows.overrides.map(overrideOf),
        portions: rows.portions.map(portionOf),
        imports: rows.imports.map(importOf),
        favouriteIds: rows.favourite_ids,
    };
}

export function isDraft(recipe: Pick<Recipe, "verification">): boolean {
    return recipe.verification === "unverified";
}

/** The saved recipes, by name (`listRecipes`). */
export function savedRecipesOf(set: RecipeSet): Recipe[] {
    return set.recipes.filter((recipe) => !isDraft(recipe));
}

/**
 * What the recipe suggestions read ("use soon", Today's slot ideas): the saved
 * recipes, every ingredient, the fridge's items and the ingredients' foods, as
 * the household's notices read used to hand them over.
 */
export function recipesPrefetchOf(
    set: RecipeSet,
    fridgeItems: FridgeItem[],
    catalog: Catalog,
): RecipesListPrefetch {
    return {
        recipes: savedRecipesOf(set),
        allIngredients: set.ingredients,
        fridgeItems,
        foodsById: effectiveFoodsOf(
            catalog,
            set.ingredients.map((row) => row.foodId),
        ),
    };
}

/** The drafts, by name (`listDraftRecipes`). */
export function draftRecipesOf(set: RecipeSet): Recipe[] {
    return set.recipes.filter(isDraft);
}

/**
 * A store answering the reads `impl` names; any other call throws, so a page
 * that would write (or read something the view did not send) fails loudly.
 */
function readOnly<T extends object>(name: string, impl: Partial<T>): T {
    return new Proxy(impl, {
        get(target, prop) {
            if (prop in target) return target[prop as keyof typeof target];
            if (typeof prop !== "string" || prop === "then") return undefined;
            return () => {
                throw new Error(
                    `${name}.${prop} is not read from the api's rows`,
                );
            };
        },
    }) as T;
}

/** The recipe store reads of `set`, for the pure recipe functions. */
export function recipesReader(set: RecipeSet): RecipeReads {
    const byId = new Map(set.recipes.map((recipe) => [recipe.id, recipe]));
    return readOnly<RecipeReads>("recipes", {
        listRecipes: async () => savedRecipesOf(set),
        listDraftRecipes: async () => draftRecipesOf(set),
        getRecipe: async (_householdId, id) => byId.get(id) ?? null,
        listIngredients: async (_householdId, recipeId) =>
            set.ingredients.filter((row) => row.recipeId === recipeId),
        listIngredientsForHousehold: async () => set.ingredients,
        getPortion: async (_householdId, recipeId, userId) =>
            set.portions.find(
                (row) => row.recipeId === recipeId && row.userId === userId,
            ) ?? null,
        getImport: async (_householdId, recipeId) =>
            set.imports.find((row) => row.recipeId === recipeId) ?? null,
        listImports: async () => set.imports,
        listFavourites: async () => set.favouriteIds,
    });
}

/** The version reads of these overrides. */
export function variantsReader(
    overrides: readonly RecipeVariantOverride[],
): VariantReads {
    return readOnly<VariantReads>("variants", {
        listOverrides: async (_householdId, recipeId) =>
            overrides.filter((row) => row.recipeId === recipeId),
        listOverridesForRecipes: async (_householdId, recipeIds) =>
            overrides.filter((row) => recipeIds.includes(row.recipeId)),
    });
}

/** The catalog reads (`listFoods`, `listAllAliases`, `getFoodsByIds`) of the catalog the api sent. */
export function foodsReader(catalog: Catalog): FoodReads {
    const byId = new Map<string, Food>();
    for (const food of [...catalog.foods, ...catalog.extra]) {
        byId.set(food.id, food);
    }
    return readOnly<FoodReads>("foods", {
        listFoods: async () => catalog.foods,
        listAllAliases: async () =>
            new Map(
                [...catalog.aliases].map(([id, names]) => [id, [...names]]),
            ),
        getFoodsByIds: async (_householdId, ids) => {
            const out = new Map<string, Food>();
            for (const id of ids) {
                const food = byId.get(id);
                if (food) out.set(id, food);
            }
            return out;
        },
    });
}

/** The fridge reads of a snapshot. */
export function fridgeReader(snapshot: FridgeSnapshot): FridgeReads {
    return readOnly<FridgeReads>("fridge", {
        listLocations: async () => snapshot.locations,
        listItems: async () => snapshot.items,
    });
}

/** What the week plan is worked out from (`loadWeekPlanInputs`). */
export type WeekPlanRows = {
    today: string;
    plans: RecipePlan[];
    recipes: PlanRecipe[];
    stock: {
        quantity: { amount: number; unit: string } | null;
        foodId: string | null;
    }[];
    foodsById: Map<string, EffectiveFood>;
    plannedIngredients: RecipeIngredient[];
    savedRecipes: { id: string; name: string }[];
    rules: Map<string, { repeat: PlanRepeat; days: number[] }>;
};

/**
 * `loadWeekPlanInputs` over a view's rows: the week's plans on saved recipes,
 * what they need, the stock and the foods they name. With nothing planned it is
 * empty, the saved recipes included, as the TS reader left it.
 */
export async function weekPlanRowsOf(input: {
    week: ApiPlanRows;
    recipes: RecipeSet;
    fridge: FridgeSnapshot;
    catalog: Catalog;
}): Promise<WeekPlanRows> {
    const listed = input.week.plans.map(planOf);
    const today = input.week.today;
    if (listed.length === 0) {
        return {
            today,
            plans: listed,
            recipes: [],
            stock: [],
            foodsById: new Map(),
            plannedIngredients: [],
            savedRecipes: [],
            rules: new Map(),
        };
    }
    const allRecipes = savedRecipesOf(input.recipes);
    const allIngredients = input.recipes.ingredients;
    const plans = plansOfSavedRecipes(listed, allRecipes);
    const portions = input.week.portions.map(portionOf);
    const versions = await loadPlanVersionSources(
        {
            recipes: recipesReader({ ...input.recipes, portions }),
            variants: variantsReader(input.week.overrides.map(overrideOf)),
        },
        "",
        plans,
        allIngredients,
    );
    const recipes = planRecipesOf(plans, allRecipes, allIngredients, versions);
    const rules = new Map<string, { repeat: PlanRepeat; days: number[] }>();
    const named = new Set(plans.flatMap((p) => (p.ruleId ? [p.ruleId] : [])));
    for (const rule of input.week.rules) {
        if (named.has(rule.id)) {
            rules.set(rule.id, { repeat: rule.repeat, days: rule.days });
        }
    }
    const planned = new Set(plans.map((p) => p.recipeId));
    const plannedIngredients = allIngredients.filter((row) =>
        planned.has(row.recipeId),
    );
    const foodsById = effectiveFoodsOf(input.catalog, [
        ...plannedIngredients.map((row) => row.foodId),
        ...versionFoodIds(versions),
        ...input.fridge.items.map((item) => item.foodId),
    ]);
    return {
        today,
        plans,
        recipes,
        stock: input.fridge.items.map((item) => ({
            quantity: item.quantity,
            foodId: item.foodId,
        })),
        foodsById,
        plannedIngredients,
        savedRecipes: allRecipes.map((recipe) => ({
            id: recipe.id,
            name: recipe.name,
        })),
        rules,
    };
}
