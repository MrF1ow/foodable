// The recipe pages' rows from the api, as the TS types the page builders
// and the pure recipe functions read. The api sends raw rows
// (`/api/v1/views/recipe-pages/*`); the readers below answer the store reads those
// functions make from these rows alone, in the api's order, so a page is worked
// out exactly as it was from the TS stores. A write through a reader is a bug:
// every write goes to the api.
import type { ApiSchemas } from "@foodable/contract";
import type { EffectiveFood, Food, FoodReads } from "./lib/foods.js";
import type { FridgeItem, FridgeSnapshot, FridgeReads } from "./lib/fridge.js";
import type { RecipesListPrefetch } from "./lib/notices-for.js";
import { lineReadOf } from "./lib/recipe-import.js";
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
import { effectiveFoodsNamed, type Catalog } from "./kitchen.js";

export type ApiRecipeRows = ApiSchemas["RecipeRows"];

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
            ...lineReadOf(p),
        })),
        dismissedMentions: row.dismissed_mentions,
        importedAt: row.imported_at,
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
 * What the recipe suggestions read ("use soon"): the saved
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
        foodsById: effectiveFoodsNamed(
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

// ---- The Log result's "Add to groceries" sheet -------------------------------

/**
 * One ticked row of the sheet, as its checkbox posts it: the food, the amount
 * and unit shown (both null for a row with no amount), whether the row came
 * ticked from the api, and the name the person saw. The name travels so the
 * message can name a food that is gone by the time of the add.
 */
export type GroceryPick = {
    foodId: string;
    amount: number | null;
    unit: string | null;
    ticked: boolean;
    name: string;
};

const PICK_UUID =
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const PICK_MAX_LENGTH = 2000;
/** The name is only for the message, so a long one is cut; no food's name is too long to add. */
const PICK_NAME_CHARACTERS = 120;

/** The most rows one add carries (the api's own limit). */
export const GROCERY_PICKS_MAX = 200;

/** The value of a row's checkbox. */
export function encodeGroceryPick(pick: GroceryPick): string {
    return JSON.stringify({
        f: pick.foodId,
        a: pick.amount,
        u: pick.unit,
        t: pick.ticked,
        n: [...pick.name].slice(0, PICK_NAME_CHARACTERS).join(""),
    });
}

/**
 * A posted row, or null when it is not one the sheet could have made. Which
 * amounts and units the list takes is the api's to say.
 */
export function decodeGroceryPick(value: string): GroceryPick | null {
    if (value.length > PICK_MAX_LENGTH) return null;
    let parsed: unknown;
    try {
        parsed = JSON.parse(value);
    } catch {
        return null;
    }
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed))
        return null;
    const { f, a, u, t, n } = parsed as Record<string, unknown>;
    if (typeof f !== "string" || !PICK_UUID.test(f)) return null;
    if (typeof t !== "boolean") return null;
    if (typeof n !== "string" || n.length > 2 * PICK_NAME_CHARACTERS)
        return null;
    if (a === null || u === null) {
        if (a !== null || u !== null) return null;
        return {
            foodId: f.toLowerCase(),
            amount: null,
            unit: null,
            ticked: t,
            name: n.trim(),
        };
    }
    if (typeof a !== "number" || !Number.isFinite(a)) return null;
    if (a <= 0) return null;
    if (typeof u !== "string" || u.trim() === "") return null;
    return {
        foodId: f.toLowerCase(),
        amount: a,
        unit: u,
        ticked: t,
        name: n.trim(),
    };
}

/**
 * What the sheet's add did, as the Logged line says it: how many ticked foods
 * really weren't added (0 reads "Added"), and the name of a single one.
 */
export type GroceryOutcome = { notAdded: number; name: string };

/**
 * The outcome of an add, or null when nothing went on the list because every
 * ticked food was covered by then: the line's own count says that. A repeated
 * send is answered with what the first one did, so it reads the same.
 */
export function groceryOutcomeOf(
    answer: ApiSchemas["PlanMissingAdded"],
    sent: readonly GroceryPick[],
): GroceryOutcome | null {
    const notAdded = (
        foods: readonly { food_id: string | null; display_name: string }[],
    ): GroceryOutcome => {
        const [first] = foods;
        const name =
            first?.display_name ||
            sent.find((pick) => pick.foodId === first?.food_id)?.name ||
            "A food";
        return { notAdded: foods.length, name: foods.length === 1 ? name : "" };
    };
    const left = [
        // One no longer missing was listed or bought since the sheet was drawn.
        ...answer.skipped.filter((l) => l.reason !== "No longer missing."),
        // An older api answers without `not_added` and `raised`.
        ...(answer.not_added ?? []),
    ];
    if (left.length > 0) return notAdded(left);
    if (answer.added.length + (answer.raised ?? []).length > 0) {
        return { notAdded: 0, name: "" };
    }
    if (answer.skipped.length + answer.on_list.length > 0) return null;
    return notAdded(
        sent.map((pick) => ({ food_id: pick.foodId, display_name: pick.name })),
    );
}

/** The outcome as its cookie's text. The name is cut: a cookie holds 4096 bytes. */
export function encodeGroceryOutcome(outcome: GroceryOutcome): string {
    return `${outcome.notAdded}.${[...outcome.name].slice(0, 80).join("")}`;
}

/** The outcome a cookie holds, or undefined for one {@link encodeGroceryOutcome} did not write. */
export function decodeGroceryOutcome(
    text: string | undefined,
): GroceryOutcome | undefined {
    const [, count, name] = /^(\d{1,3})\.(.{0,160})$/su.exec(text ?? "") ?? [];
    return count === undefined
        ? undefined
        : { notAdded: Number(count), name: name ?? "" };
}
