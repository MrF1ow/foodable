// The recipe pages' rows from the api, as the TS types the page builders
// and the pure recipe functions read. The api sends raw rows
// (`/api/v1/views/recipe-pages/*`); the readers below answer the store reads those
// functions make from these rows alone, in the api's order, so a page is worked
// out exactly as it was from the TS stores. A write through a reader is a bug:
// every write goes to the api.
import type { ApiSchemas } from "@foodable/contract";
import type { ToastKey } from "../copy/toasts.js";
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

/** What a toast's text holds: its params stop at 80 characters. */
const SENTENCE_MAX = 80;

/** A food in the message, and what is said of it: its new total, or why it was left out. */
type Said = { name: string; about?: string };

/**
 * "Prefix A, B, C." fitted to one toast sentence: as many foods as fit, then
 * how many more ("Prefix A, B and 3 more."). When not even the first fits, its
 * name is cut and what is said of it stays.
 */
function foodsSentence(prefix: string, foods: Said[], tail = ""): string {
    const textOf = ({ name, about }: Said) =>
        about ? `${name} ${about}` : name;
    const unique = [...new Map(foods.map((f) => [textOf(f), f])).values()];
    const sentence = (shown: string, more: number) =>
        `${prefix}${shown}${more > 0 ? ` and ${more} more` : ""}.${tail}`;
    for (let keep = unique.length; keep >= 1; keep--) {
        const shown = unique.slice(0, keep).map(textOf).join(", ");
        const text = sentence(shown, unique.length - keep);
        if (text.length <= SENTENCE_MAX) return text;
    }
    const first = unique[0] ?? { name: "" };
    const cut = (name: string) =>
        sentence(
            textOf({ ...first, name: `${name.trimEnd()}…` }),
            unique.length - 1,
        );
    let name = "";
    for (const character of first.name) {
        if (cut(name + character).length > SENTENCE_MAX) break;
        name += character;
    }
    return cut(name).slice(0, SENTENCE_MAX);
}

export type GroceryAddMessage = {
    /** At most four sentences, each short enough for one toast field. */
    sentences: string[];
    /**
     * `warning` when a ticked food really wasn't added. One that is no longer
     * missing is already covered, so beside an add it is no warning.
     */
    kind: "success" | "warning";
};

/**
 * What the sheet's add did, in words: what was added, the new total of each
 * line that went up, what was left out and why. A repeated send says the first
 * send's words again, starting "Already added:" only when something was added,
 * and names what this send ticked beyond it as not added. `say` writes an
 * amount the way the pages do.
 */
export function groceryAddMessage(
    answer: ApiSchemas["PlanMissingAdded"],
    sent: readonly GroceryPick[],
    say: (amount: number, unit: string) => string,
): GroceryAddMessage {
    const sentName = new Map(sent.map((p) => [p.foodId, p.name]));
    const foodOf = (l: {
        food_id: string | null;
        display_name: string;
    }): Said => ({
        name:
            l.display_name ||
            (l.food_id != null && sentName.get(l.food_id)) ||
            "a food",
    });
    const sentences: string[] = [];
    const added = answer.added.map(foodOf);
    // An older api answers without these two.
    const raised = answer.raised ?? [];
    const notAdded = answer.not_added ?? [];
    if (answer.repeated) {
        const foods = [...added, ...raised.map(foodOf)];
        if (foods.length > 0) {
            sentences.push(
                foodsSentence(
                    "Already added: ",
                    foods,
                    " Tick again to add more.",
                ),
            );
        }
    } else if (added.length > 0) {
        sentences.push(foodsSentence("Added to groceries: ", added));
    }
    if (raised.length > 0) {
        const totals = raised.map((l) => ({
            ...foodOf(l),
            about:
                l.amount != null && l.unit != null
                    ? say(l.amount, l.unit)
                    : undefined,
        }));
        sentences.push(foodsSentence("Now on the list: ", totals));
    }
    const noLonger = [
        ...answer.on_list.map(foodOf),
        ...answer.skipped
            .filter((l) => l.reason === "No longer missing.")
            .map(foodOf),
    ];
    if (noLonger.length > 0) {
        sentences.push(
            foodsSentence(
                "No longer missing: ",
                noLonger,
                " Tick again to add anyway.",
            ),
        );
    }
    const left = [
        ...answer.skipped
            .filter((l) => l.reason !== "No longer missing.")
            .map((l) => {
                const why =
                    l.reason === "Unknown food."
                        ? "gone"
                        : l.reason.replace(/\.$/, "").toLowerCase();
                return { ...foodOf(l), about: `(${why})` };
            }),
        ...notAdded.map(foodOf),
    ];
    if (left.length > 0) sentences.push(foodsSentence("Not added: ", left));
    if (sentences.length === 0) sentences.push("Nothing was added.");
    return {
        sentences: sentences.slice(0, 4),
        kind:
            left.length > 0 || added.length + raised.length === 0
                ? "warning"
                : "success",
    };
}

/** The toast for one, two, three or four sentences. */
const GROCERY_TOASTS = {
    success: [
        "missing.sheet.1",
        "missing.sheet.2",
        "missing.sheet.3",
        "missing.sheet.4",
    ],
    warning: [
        "missing.sheet.warn.1",
        "missing.sheet.warn.2",
        "missing.sheet.warn.3",
        "missing.sheet.warn.4",
    ],
} as const satisfies Record<GroceryAddMessage["kind"], readonly ToastKey[]>;

/** How long a toast stays for each sentence it holds. */
const SENTENCE_MS = 3000;

/** The toast that says a {@link GroceryAddMessage}: one field a sentence. */
export function groceryToastOf(message: GroceryAddMessage): {
    key: ToastKey;
    params: Record<string, string>;
    dismissMs: number;
} {
    const toasts = GROCERY_TOASTS[message.kind];
    const sentences = message.sentences.slice(0, toasts.length);
    return {
        key: toasts[sentences.length - 1] ?? toasts[0],
        dismissMs: SENTENCE_MS * sentences.length,
        params: Object.fromEntries(
            sentences.map((text, i) => [`s${i + 1}`, text]),
        ),
    };
}
