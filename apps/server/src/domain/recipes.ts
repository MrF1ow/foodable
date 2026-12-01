import { now as clockNow } from "./clock.js";
import { newId } from "./ids.js";
import { AsyncLocalStorage } from "node:async_hooks";
import { formatMissingNutrientList, noticeSentence } from "../copy/notices.js";
import { normalizeBarcode, type FoodResult } from "../foods.js";
import type { Notice, NoticeCode, NoticeRelated } from "./notices.js";
import { NOTICE_SEVERITY } from "./notices.js";
import {
    effectiveFoodsByIds,
    familyOf,
    findFoodById,
    findOrCreateFoodByBarcode,
    findOrCreateFoodByBarcodeFromHit,
    findOrCreateManualFood,
    findOrCreateManualFoodForRecipeImport,
    FoodsInputError,
    normalizeFoodName,
    similarFoodsForNames,
    SimilarFoodsError,
    type OnSimilar,
    type EffectiveFood,
    type Food,
    type FoodsStore,
    type Notify,
} from "./foods.js";
import { familyIdOf } from "./food-quantity.js";
import { applyFilters, matchesRecipeQuery } from "./recipe-filters.js";
import { canonicalUnitText } from "./quantity.js";
import { isNotMeasuredNote } from "./not-measured.js";
import {
    missingNutritionScaleGap,
    placeholderAmountUnit,
    storedFoodUnit,
    nutritionScaleAmount,
} from "./food-quantity.js";
import {
    resolveGrocerySectionId,
    suggestGrocerySection,
    type GroceryLine,
    type GroceryListStore,
} from "./grocery.js";
import {
    alreadyHaveTag,
    recipeToGroceryRemainder,
    type LinkedNeed,
    type RecipeGroceryRemainderLine,
} from "./linking.js";
import type { MemberAllergen } from "./rules.js";
import type { SettingsStore } from "./settings.js";
import {
    cleanupDismissalsForRecipe,
    cleanupDismissalsForSubject,
    type MemoryNoticeDismissalsHolder,
    type NoticeDismissalsStore,
} from "./notice-dismissals.js";
import {
    recheckRecipe,
    resolveUnresolvedLines,
    type RecipeImport,
    type RecipeProblem,
    type RecipeVerification,
} from "./recipe-import.js";
import {
    assertRecipeVerified,
    draftExpiryFrom,
    isRecipeDraft,
    verifyRecipe,
} from "./recipe-import.js";
import {
    recipeNeeds,
    variantFor,
    type MemberPortion,
    type RecipeVariantsStore,
} from "./recipe-variants.js";

export type { RecipeVerification, RecipeImport, RecipeProblem };
export {
    isRecipeDraft,
    recheckRecipe,
    RECIPE_DRAFT_REFUSAL,
    RecipeUnverifiedError,
    resolveUnresolvedLines,
    saveRecipeDraft,
} from "./recipe-import.js";

export type Recipe = {
    id: string;
    householdId: string;
    creatorId: string;
    name: string;
    yieldPortions: number;
    instructions: string | null;
    sourceUrl: string | null;
    tags: string[];
    notes: string | null;
    prepMinutes: number | null;
    cookMinutes: number | null;
    verification: RecipeVerification;
    /**
     * When an unsaved import (a draft) is swept; null once it is saved, and
     * on hand-made and shared recipes. See `isRecipeDraft`.
     */
    draftExpiresAt?: string | null;
    updatedAt: string;
};

export type IngredientNutrition = {
    calories: number | null;
    protein_g: number | null;
    carbs_g: number | null;
    fat_g: number | null;
    fiber_g: number | null;
    sugar_g: number | null;
    alcohol_g: number | null;
    basisAmount: number;
    basisUnit: string;
};

export type RecipeIngredient = {
    id: string;
    householdId: string;
    recipeId: string;
    kind: "food";
    displayName: string;
    quantity: { amount: number; unit: string } | null;
    foodId: string | null;
    sortOrder: number;
    note: string | null;
};

export type RecipePortion = {
    recipeId: string;
    householdId: string;
    userId: string;
    portionCount: number;
};

export type RecipeIngredientView = RecipeIngredient & {
    perPortionAmount: number | null;
    personAmount: number | null;
    /** How the viewer's version differs from the base here; null otherwise. */
    change: "amount" | "food" | "add" | null;
};

export type RecipeView = Recipe & {
    portionCount: number;
    ingredients: RecipeIngredientView[];
    /**
     * Set when the viewer has a version of the recipe: `ingredients` are then
     * that version's, and `removed` are the base ingredients it leaves out.
     * Null when the ingredients are the base's.
     */
    variant: { overrideCount: number; removed: RecipeIngredient[] } | null;
};

export type RecipeGapReason =
    | "no_food"
    | "no_nutrition"
    | "partial_nutrition"
    | "no_amount"
    | "unknown_unit"
    | "missing_grams_per_each"
    | "missing_grams_per_ml";

export type RecipeGapNutrient = "calories" | "protein_g" | "carbs_g" | "fat_g";

export type RecipeGap = {
    ingredientId: string;
    displayName: string;
    foodId: string | null;
    reason: RecipeGapReason;
    missingNutrients: RecipeGapNutrient[];
    usualProduct: { id: string; name: string } | null;
    message: string;
};

export type RecipeMacros = {
    calories: number | null;
    protein_g: number | null;
    carbs_g: number | null;
    fat_g: number | null;
    fiber_g: number | null;
    sugar_g: number | null;
    alcohol_g: number | null;
    incomplete: boolean;
};

export type RecipesStore = {
    /** The household's saved recipes, by name. Drafts are left out. */
    listRecipes(householdId: string): Promise<Recipe[]>;
    /** The household's drafts (unsaved imports), by name. */
    listDraftRecipes(householdId: string): Promise<Recipe[]>;
    /**
     * Drafts whose expiry has passed at `now`; one with no expiry goes 7 days
     * after it was made.
     */
    listExpiredDrafts(householdId: string, now: Date): Promise<Recipe[]>;
    /** Any recipe of the household, a draft included. */
    getRecipe(householdId: string, id: string): Promise<Recipe | null>;
    insertRecipe(row: Recipe): Promise<Recipe>;
    updateRecipe(row: Recipe): Promise<Recipe | null>;
    deleteRecipe(householdId: string, id: string): Promise<boolean>;
    /**
     * Deletes the recipe only while it is still a draft, in the same step as
     * the check, so a Save that lands first keeps it. False when it was saved
     * (or is gone): nothing changed.
     */
    deleteDraftRecipe(householdId: string, id: string): Promise<boolean>;
    listIngredients(
        householdId: string,
        recipeId: string,
    ): Promise<RecipeIngredient[]>;
    listIngredientsForHousehold(
        householdId: string,
    ): Promise<RecipeIngredient[]>;
    insertIngredient(row: RecipeIngredient): Promise<RecipeIngredient>;
    updateIngredient(row: RecipeIngredient): Promise<RecipeIngredient | null>;
    deleteIngredient(
        householdId: string,
        ingredientId: string,
    ): Promise<boolean>;
    getPortion(
        householdId: string,
        recipeId: string,
        userId: string,
    ): Promise<RecipePortion | null>;
    upsertPortion(row: RecipePortion): Promise<RecipePortion>;
    recipeActivityMsById?(householdId: string): Promise<Map<string, number>>;
    getImport(
        householdId: string,
        recipeId: string,
    ): Promise<RecipeImport | null>;
    /**
     * Save an import row. An existing row keeps the dismissed mentions it has:
     * they change only through `addDismissedMention`, so a writer holding a
     * stale copy of the row cannot undo a dismissal.
     */
    upsertImport(row: RecipeImport): Promise<RecipeImport>;
    /**
     * Append a key to the recipe's dismissed mentions unless it is there,
     * leaving the rest of the row alone. False when the recipe has no import
     * row.
     */
    addDismissedMention(
        householdId: string,
        recipeId: string,
        key: string,
    ): Promise<boolean>;
    /**
     * Records the check's problems on the import row. It never changes whether
     * the recipe is a draft.
     */
    recordProblems(
        householdId: string,
        recipeId: string,
        problems: RecipeProblem[],
    ): Promise<void>;
    /**
     * Save's write: a draft becomes a recipe and its expiry is cleared. Only a
     * recipe that is still a draft changes; false when there is none (it was
     * saved, discarded or swept).
     */
    promoteDraft(householdId: string, recipeId: string): Promise<boolean>;
    /**
     * Runs `fn` holding the recipe's edit lock, so a check and the write it
     * allows see the same recipe: Save, and every edit of a recipe's base or
     * of a draft, take it. Calls inside `fn` that take it again do not wait.
     * The live store runs `fn` in one transaction: the recipe's align lock
     * shared (an align holds it exclusive), then the recipe row.
     */
    withRecipeLock<T>(
        householdId: string,
        recipeId: string,
        fn: () => Promise<T>,
    ): Promise<T>;
    findRecipeBySourceUrl(
        householdId: string,
        urls: string[],
    ): Promise<Recipe | null>;
    listImports(householdId: string): Promise<RecipeImport[]>;
    /**
     * Stars (`on`) or unstars a recipe for one member. Either way is idempotent.
     * Returns false when the recipe is not in the household, true otherwise.
     */
    setFavourite(
        householdId: string,
        userId: string,
        recipeId: string,
        on: boolean,
    ): Promise<boolean>;
    /** The ids of the recipes this member has starred, oldest star first. */
    listFavourites(householdId: string, userId: string): Promise<string[]>;
};

export type RecipePatch = {
    name?: string;
    yieldPortions?: number;
    instructions?: string | null;
    sourceUrl?: string | null;
    tags?: string[];
    notes?: string | null;
    prepMinutes?: number | null;
    cookMinutes?: number | null;
};

export type RecipeIngredientPatch = {
    /** null clears amount and unit (to taste). */
    amount?: number | null;
    unit?: string;
    note?: string | null;
};

export type RecipeListFilter = {
    tag?: string | null;
    canMakeNow?: boolean;
    verification?: RecipeVerification | null;
    safeFor?: {
        allergens: MemberAllergen[];
        dislikes: { displayName: string }[];
    } | null;
    /** The shared registry (`recipe-filters.ts`): every id here must hold (AND). */
    filters?: readonly string[];
    /** Recipes whose name contains this text. */
    query?: string;
    /** The recipes the caller has starred, for the `favourites` filter. */
    favouriteIds?: ReadonlySet<string>;
};

export type RecipeImportIngredient = {
    name: string;
    amount?: number | null;
    unit?: string;
    note?: string | null;
    foodId?: string;
    barcode?: string;
    newFood?: boolean;
};

export type IngredientGapKind =
    "nutrition" | "amount" | "grams_per_each" | "grams_per_ml";

export type IngredientGap = {
    ingredientId: string;
    foodId: string | null;
    displayName: string;
    missing: IngredientGapKind[];
};

export class RecipeInputError extends Error {
    readonly code = "recipe_input" as const;

    constructor(message: string) {
        super(message);
        this.name = "RecipeInputError";
    }
}

/**
 * An edit refused because it would make a saved recipe fail its check. The
 * problems it would add come with it.
 */
export class RecipeEditBreaksCheckError extends RecipeInputError {
    readonly problems: RecipeProblem[];

    constructor(problems: RecipeProblem[]) {
        super(
            `That change would break this saved recipe: ${problems
                .map((p) => p.message)
                .join(" ")}`,
        );
        this.name = "RecipeEditBreaksCheckError";
        this.problems = problems;
    }
}

function problemKey(problem: {
    code: string;
    ingredientId: string | null;
    line: string | null;
}): string {
    return `${problem.code}:${problem.ingredientId ?? ""}:${problem.line ?? ""}`;
}

/**
 * The check problems an edit would add: those of the recipe after the edit
 * that it did not have before. Problems it already had never count.
 */
export function problemsAddedByEdit(
    before: { recipe: Recipe; ingredients: RecipeIngredient[] },
    after: { recipe: Recipe; ingredients: RecipeIngredient[] },
    importRow: RecipeImport | null,
): RecipeProblem[] {
    const had = new Set(
        verifyRecipe(before.recipe, before.ingredients, importRow).problems.map(
            problemKey,
        ),
    );
    return verifyRecipe(
        after.recipe,
        after.ingredients,
        importRow,
    ).problems.filter((problem) => !had.has(problemKey(problem)));
}

/**
 * The one rule for editing a recipe's base: a saved recipe never breaks. An
 * edit that would add a check problem to it is refused
 * (`RecipeEditBreaksCheckError`) before anything is written. A draft is never
 * refused; its problems are recorded after the edit instead.
 */
export function assertEditKeepsCheck(
    before: { recipe: Recipe; ingredients: RecipeIngredient[] },
    after: { recipe: Recipe; ingredients: RecipeIngredient[] },
    importRow: RecipeImport | null,
): void {
    if (isRecipeDraft(before.recipe)) return;
    const added = problemsAddedByEdit(before, after, importRow);
    if (added.length > 0) throw new RecipeEditBreaksCheckError(added);
}

/** `assertEditKeepsCheck` with the import row and base read from the store. */
async function guardBaseEdit(
    store: RecipesStore,
    recipe: Recipe,
    propose: (ingredients: RecipeIngredient[]) => {
        recipe?: Recipe;
        ingredients: RecipeIngredient[];
    },
): Promise<void> {
    if (isRecipeDraft(recipe)) return;
    // Called under the recipe's edit lock (`editUnderLock`), whose live
    // transaction runs one statement at a time.
    const ingredients = await store.listIngredients(
        recipe.householdId,
        recipe.id,
    );
    const importRow = await store.getImport(recipe.householdId, recipe.id);
    const next = propose(ingredients);
    assertEditKeepsCheck(
        { recipe, ingredients },
        { recipe: next.recipe ?? recipe, ingredients: next.ingredients },
        importRow,
    );
}

export class RecipeForbiddenError extends Error {
    readonly code = "recipe_forbidden" as const;

    constructor(message: string) {
        super(message);
        this.name = "RecipeForbiddenError";
    }
}

function roundAmount(amount: number): number {
    return Math.round(amount * 10) / 10;
}

function parseAmount(amount: number): number {
    if (!Number.isFinite(amount) || amount <= 0) {
        throw new RecipeInputError("Enter an amount greater than zero.");
    }
    return amount;
}

function quantityForNewIngredient(
    amount: number | null | undefined,
    unit: string | undefined,
    food: Food,
): RecipeIngredient["quantity"] {
    if (amount == null) return null;
    return {
        amount: parseAmount(amount),
        unit: storedFoodUnit(unit, food),
    };
}

/** An unmeasured line says "to taste" unless it already has a note. */
export function noteForUnmeasuredIngredient(
    quantity: RecipeIngredient["quantity"],
    note: string | null,
): string | null {
    if (quantity != null) return note;
    return note?.trim() ? note : "to taste";
}

/**
 * The note a line keeps when the person sets it to no amount ("0 is to
 * taste"): their words, with "to taste" after them unless they already say the
 * line is not measured (`isNotMeasuredNote`), so a prep note such as "finely
 * chopped" still leaves a line the check accepts. No note is "to taste".
 */
export function toTasteNote(note: string | null | undefined): string {
    const text = note?.trim() ?? "";
    if (text === "") return "to taste";
    return isNotMeasuredNote(text) ? text : `${text}, to taste`;
}

/**
 * The note an ingredient keeps once it is given an amount again: the "to
 * taste" `toTasteNote` added comes off (alone, or after the person's words),
 * so a measured line does not still say it is not measured. Null when nothing
 * is left.
 */
export function measuredNote(note: string | null | undefined): string | null {
    const text = (note?.trim() ?? "").replace(/(^|,\s*)to taste$/i, "").trim();
    return text === "" ? null : text;
}

function parseYield(yieldPortions: number): number {
    if (!Number.isFinite(yieldPortions) || yieldPortions <= 0) {
        throw new RecipeInputError("Enter a yield greater than zero.");
    }
    return yieldPortions;
}

/**
 * A recipe's source link: optional, and if it names a scheme it must be a
 * web link. Rejecting `javascript:` / `data:` here keeps a stored source from
 * ever becoming a script link (the page renders it as an href).
 */
function parseSourceUrl(value: string | null | undefined): string | null {
    const text = parseOptionalText(value, "Source URL", 2_000);
    if (text == null) return null;
    let parsed: URL | null = null;
    try {
        parsed = new URL(text);
    } catch {
        parsed = null;
    }
    if (parsed && parsed.protocol !== "https:" && parsed.protocol !== "http:") {
        throw new RecipeInputError(
            "Enter a web link for the source (https://…).",
        );
    }
    return text;
}

function parseOptionalText(
    value: string | null | undefined,
    label: string,
    max: number,
): string | null {
    if (value == null) return null;
    const trimmed = value.trim();
    if (!trimmed) return null;
    if (trimmed.length > max) {
        throw new RecipeInputError(`${label} is too long.`);
    }
    return trimmed;
}

function parseOptionalMinutes(
    value: number | null | undefined,
    label: string,
): number | null {
    if (value == null) return null;
    if (!Number.isFinite(value) || value < 0) {
        throw new RecipeInputError(`Enter ${label} as zero or more minutes.`);
    }
    if (!Number.isInteger(value)) {
        throw new RecipeInputError(`${label} must be a whole number.`);
    }
    return value;
}

const STEP_MARKER = /^(?:step\s*\d+\s*[:.)-]?|\d+[.)](?=\s|$)|[-*•](?=\s))\s*/i;

/**
 * Splits stored instructions into display steps. Plain lines are one step
 * each. Once the text uses blank lines or numbering, a step starts at a blank
 * line or a numbered/bulleted line and following lines wrap into it. Typed or
 * pasted numbering ("1.", "Step 2:", "-") is dropped because the list numbers
 * itself.
 */
export function recipeSteps(instructions: string | null): string[] {
    if (!instructions) return [];
    const lines = instructions
        .replace(/\r\n?/g, "\n")
        .split("\n")
        .map((line) => line.trim());
    const structured =
        lines.some((line) => STEP_MARKER.test(line)) ||
        /\n\s*\n/.test(instructions.replace(/\r\n?/g, "\n").trim());
    const steps: string[] = [];
    let current: string[] = [];
    const flush = () => {
        const step = current.join(" ").trim();
        if (step) steps.push(step);
        current = [];
    };
    for (const line of lines) {
        if (!line) {
            flush();
            continue;
        }
        const marked = STEP_MARKER.test(line);
        if (!structured || marked) flush();
        current.push(marked ? line.replace(STEP_MARKER, "") : line);
    }
    flush();
    return steps;
}

export function normalizeRecipeTags(tags: string[]): string[] {
    const seen = new Set<string>();
    const out: string[] = [];
    for (const raw of tags) {
        const tag = raw.trim().toLowerCase();
        if (!tag) continue;
        if (tag.length > 40) {
            throw new RecipeInputError("Tags must be 40 characters or fewer.");
        }
        if (seen.has(tag)) continue;
        seen.add(tag);
        out.push(tag);
        if (out.length > 20) {
            throw new RecipeInputError("A recipe can have at most 20 tags.");
        }
    }
    return out;
}

export function emptyRecipeDetails(): Pick<
    Recipe,
    | "instructions"
    | "sourceUrl"
    | "tags"
    | "notes"
    | "prepMinutes"
    | "cookMinutes"
> {
    return {
        instructions: null,
        sourceUrl: null,
        tags: [],
        notes: null,
        prepMinutes: null,
        cookMinutes: null,
    };
}

function cloneRecipe(row: Recipe): Recipe {
    const copy: Recipe & { createdAt?: string } = {
        ...row,
        tags: [...row.tags],
    };
    // The memory store's own creation stamp is not part of a recipe.
    delete copy.createdAt;
    return copy;
}

function cloneIngredient(row: RecipeIngredient): RecipeIngredient {
    return {
        ...row,
        quantity: row.quantity ? { ...row.quantity } : null,
    };
}

function parseUnit(unit: string | undefined): string {
    const trimmed = canonicalUnitText(unit ?? "");
    return trimmed || "g";
}

export function perPortionAmount(
    totalAmount: number,
    yieldPortions: number,
): number {
    return roundAmount(totalAmount / yieldPortions);
}

export function amountForPortion(
    totalAmount: number,
    yieldPortions: number,
    portionCount: number,
): number {
    return roundAmount(totalAmount * (portionCount / yieldPortions));
}

export function nutritionFromCatalogFood(
    food: Pick<
        Food,
        | "calories"
        | "proteinG"
        | "carbsG"
        | "fatG"
        | "fiberG"
        | "sugarG"
        | "alcoholG"
    >,
): IngredientNutrition | null {
    const nutrition: IngredientNutrition = {
        calories: food.calories,
        protein_g: food.proteinG,
        carbs_g: food.carbsG,
        fat_g: food.fatG,
        fiber_g: food.fiberG,
        sugar_g: food.sugarG,
        alcohol_g: food.alcoholG,
        basisAmount: 100,
        basisUnit: "g",
    };
    if (
        nutrition.calories == null &&
        nutrition.protein_g == null &&
        nutrition.carbs_g == null &&
        nutrition.fat_g == null
    ) {
        return null;
    }
    return nutrition;
}

export function isNutritionComplete(
    nutrition: IngredientNutrition | null,
): nutrition is IngredientNutrition {
    if (nutrition == null) return false;
    return (
        nutrition.calories != null &&
        nutrition.protein_g != null &&
        nutrition.carbs_g != null &&
        nutrition.fat_g != null
    );
}

const REQUIRED_MACRO_KEYS: RecipeGapNutrient[] = [
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
];

function missingRequiredNutrients(
    nutrition: IngredientNutrition,
): RecipeGapNutrient[] {
    return REQUIRED_MACRO_KEYS.filter((key) => nutrition[key] == null);
}

function usualProductRef(
    food: Food | undefined,
): { id: string; name: string } | null {
    if (!food || !("product" in food)) return null;
    const product = (food as EffectiveFood).product;
    if (!product) return null;
    return { id: product.id, name: product.name };
}

function gapBase(
    ingredient: RecipeIngredient,
    food: Food | undefined,
): Pick<RecipeGap, "ingredientId" | "displayName" | "foodId" | "usualProduct"> {
    return {
        ingredientId: ingredient.id,
        displayName: ingredient.displayName,
        foodId: ingredient.foodId,
        usualProduct: usualProductRef(food),
    };
}

export function recipeIngredientGaps(
    ingredient: RecipeIngredient,
    food: Food | undefined,
): RecipeGap[] {
    if (ingredient.quantity == null) {
        const note = ingredient.note?.trim();
        const taste = note || "to taste";
        return [
            {
                ...gapBase(ingredient, food),
                reason: "no_amount",
                missingNutrients: [...REQUIRED_MACRO_KEYS],
                message: `${ingredient.displayName} has no amount (${taste}), so it isn't counted.`,
            },
        ];
    }
    if (!ingredient.foodId || !food) {
        return [
            {
                ...gapBase(ingredient, food),
                reason: "no_food",
                missingNutrients: [],
                message: `${ingredient.displayName}: not linked to a food`,
            },
        ];
    }
    const gaps: RecipeGap[] = [];
    const nutrition = nutritionFromCatalogFood(food);
    if (nutrition == null) {
        const usual = usualProductRef(food);
        gaps.push({
            ...gapBase(ingredient, food),
            reason: "no_nutrition",
            missingNutrients: [],
            message: usual
                ? `${ingredient.displayName}: no nutrition — its usual product, ${usual.name}, has none either`
                : `${ingredient.displayName}: no nutrition — add it, or pick a usual product`,
        });
    } else if (!isNutritionComplete(nutrition)) {
        const missing = missingRequiredNutrients(nutrition);
        gaps.push({
            ...gapBase(ingredient, food),
            reason: "partial_nutrition",
            missingNutrients: missing,
            message: `${ingredient.displayName}: missing ${formatMissingNutrientList(missing)}`,
        });
    }
    const gramsGap = missingNutritionScaleGap(
        ingredient.displayName,
        ingredient.quantity,
        food,
    );
    if (gramsGap) {
        gaps.push({
            ...gapBase(ingredient, food),
            reason: gramsGap.reason,
            missingNutrients: [],
            message: gramsGap.message,
        });
    }
    return gaps;
}

function gapToNotice(recipeId: string, gap: RecipeGap): Notice {
    const code = `recipe.${gap.reason}` as NoticeCode;
    const related: NoticeRelated[] = gap.usualProduct
        ? [
              {
                  kind: "food",
                  id: gap.usualProduct.id,
                  name: gap.usualProduct.name,
              },
          ]
        : [];
    const params: Record<string, string | number | string[]> = {
        name: gap.displayName,
    };
    if (gap.foodId != null) {
        params.foodId = gap.foodId;
    }
    if (gap.reason === "partial_nutrition" && gap.missingNutrients.length > 0) {
        params.missing = [...gap.missingNutrients];
    }
    return {
        code,
        severity: NOTICE_SEVERITY[code],
        subject: {
            kind: "recipe_ingredient",
            id: gap.ingredientId,
            recipeId,
        },
        related,
        params,
    };
}

export function recipeIngredientNotices(
    recipeId: string,
    ingredient: RecipeIngredient,
    food: Food | undefined,
): Notice[] {
    return recipeIngredientGaps(ingredient, food).map((g) => {
        const notice = gapToNotice(recipeId, g);
        if (g.reason === "no_amount") {
            notice.params.taste = ingredient.note?.trim() || "to taste";
        }
        return notice;
    });
}

export function recipeNotices(
    recipeId: string,
    ingredients: readonly RecipeIngredient[],
    foodsById: ReadonlyMap<string, Food>,
): Notice[] {
    const out: Notice[] = [];
    for (const ingredient of ingredients) {
        const food = ingredient.foodId
            ? foodsById.get(ingredient.foodId)
            : undefined;
        out.push(...recipeIngredientNotices(recipeId, ingredient, food));
    }
    return out;
}

export function gapFromNotice(notice: Notice): RecipeGap {
    const reason = notice.code.replace("recipe.", "") as RecipeGapReason;
    const usual =
        notice.related[0] != null
            ? {
                  id: notice.related[0]!.id,
                  name: notice.related[0]!.name,
              }
            : null;
    const subj = notice.subject;
    const ingredientId = subj.kind === "recipe_ingredient" ? subj.id : "";
    const foodIdParam = notice.params.foodId;
    return {
        ingredientId,
        displayName: String(notice.params.name),
        foodId: typeof foodIdParam === "string" ? foodIdParam : null,
        reason,
        missingNutrients: Array.isArray(notice.params.missing)
            ? (notice.params.missing as RecipeGapNutrient[])
            : [],
        usualProduct: usual,
        message: noticeSentence(notice),
    };
}

type MacroNutrient = Exclude<keyof RecipeMacros, "incomplete">;

const MACRO_NUTRIENTS: readonly MacroNutrient[] = [
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
];

export function macrosForPerson(
    ingredients: RecipeIngredient[],
    yieldPortions: number,
    portionCount: number,
    foodsById: ReadonlyMap<string, Food> = new Map(),
): RecipeMacros {
    let hasGaps = false;
    const sum: RecipeMacros = {
        calories: null,
        protein_g: null,
        carbs_g: null,
        fat_g: null,
        fiber_g: null,
        sugar_g: null,
        alcohol_g: null,
        incomplete: false,
    };
    for (const ingredient of ingredients) {
        const catalog = ingredient.foodId
            ? foodsById.get(ingredient.foodId)
            : undefined;
        const notices = recipeIngredientNotices(
            ingredient.recipeId,
            ingredient,
            catalog,
        );
        if (notices.length > 0) {
            hasGaps = true;
            continue;
        }
        if (ingredient.quantity == null) continue;
        const nutrition = nutritionFromCatalogFood(catalog!)!;
        // Exact, not `amountForPortion`: a 0.1 rounding before the gram
        // conversion zeroes small cup/spoon shares of a high-yield recipe.
        const eaten =
            ingredient.quantity.amount * (portionCount / yieldPortions);
        // Per-100 g foods scale by grams, per-100 ml foods by millilitres.
        const scale = nutritionScaleAmount(
            { amount: eaten, unit: ingredient.quantity.unit },
            catalog,
        );
        if (scale == null) continue;
        const factor = scale / nutrition.basisAmount;
        const add = (key: MacroNutrient) => {
            const value = nutrition[key];
            if (value == null) return;
            sum[key] = (sum[key] ?? 0) + value * factor;
        };
        add("calories");
        add("protein_g");
        add("carbs_g");
        add("fat_g");
        add("fiber_g");
        add("sugar_g");
        add("alcohol_g");
    }
    for (const key of MACRO_NUTRIENTS) {
        const total = sum[key];
        if (total != null) sum[key] = roundAmount(total);
    }
    sum.incomplete = hasGaps;
    return sum;
}

function nowIso(): string {
    return clockNow().toISOString();
}

/** After an edit to a draft, record what its check now finds. */
async function recordDraftProblems(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
    wasDraft: boolean,
): Promise<void> {
    if (wasDraft) {
        await recheckRecipe(store, householdId, recipeId);
    }
}

/**
 * The in-memory twin of the live store's per-recipe lock: one holder per key
 * at a time, in arrival order. A holder that asks again for a key it holds
 * runs at once, as the live lock does inside its own transaction.
 */
function createKeyedLock() {
    const tails = new Map<string, Promise<void>>();
    const held = new AsyncLocalStorage<ReadonlySet<string>>();
    return {
        async hold<T>(key: string, fn: () => Promise<T>): Promise<T> {
            const mine = held.getStore();
            if (mine?.has(key)) return fn();
            const before = tails.get(key) ?? Promise.resolve();
            let release: () => void = () => {};
            const done = new Promise<void>((resolve) => (release = resolve));
            const tail = before.then(() => done);
            tails.set(key, tail);
            await before;
            try {
                return await held.run(new Set([...(mine ?? []), key]), fn);
            } finally {
                release();
                if (tails.get(key) === tail) tails.delete(key);
            }
        },
    };
}

export type MemoryRecipesStore = RecipesStore &
    MemoryNoticeDismissalsHolder & {
        __paritySetRecipeActivityAt?(id: string, activityAt: string): void;
    };

type MemoryRecipeRow = Recipe & { activityAt: string; createdAt: string };

export function createMemoryRecipesStore(): MemoryRecipesStore {
    const recipeLocks = createKeyedLock();
    const recipes: MemoryRecipeRow[] = [];
    const ingredients: RecipeIngredient[] = [];
    const portions: RecipePortion[] = [];
    // One row per star, in the order they were given.
    const favourites: {
        householdId: string;
        userId: string;
        recipeId: string;
    }[] = [];
    let linkedDismissals: NoticeDismissalsStore | undefined;
    const imports = new Map<string, RecipeImport>();

    function bumpRecipe(householdId: string, recipeId: string): void {
        const idx = recipes.findIndex(
            (row) => row.householdId === householdId && row.id === recipeId,
        );
        if (idx >= 0) {
            recipes[idx] = { ...recipes[idx]!, updatedAt: nowIso() };
        }
    }

    async function removeRecipe(
        householdId: string,
        id: string,
    ): Promise<boolean> {
        const ingIds = ingredients
            .filter(
                (row) => row.householdId === householdId && row.recipeId === id,
            )
            .map((row) => row.id);
        await cleanupDismissalsForRecipe(
            linkedDismissals,
            householdId,
            id,
            ingIds,
        );
        const before = recipes.length;
        const next = recipes.filter(
            (row) => !(row.householdId === householdId && row.id === id),
        );
        const removed = next.length < before;
        recipes.length = 0;
        recipes.push(...next);
        const keepIng = ingredients.filter(
            (row) => !(row.householdId === householdId && row.recipeId === id),
        );
        ingredients.length = 0;
        ingredients.push(...keepIng);
        const keepPortions = portions.filter(
            (row) => !(row.householdId === householdId && row.recipeId === id),
        );
        portions.length = 0;
        portions.push(...keepPortions);
        const keepFavourites = favourites.filter(
            (row) => !(row.householdId === householdId && row.recipeId === id),
        );
        favourites.length = 0;
        favourites.push(...keepFavourites);
        imports.delete(id);
        return removed;
    }

    return {
        linkDismissals(s) {
            linkedDismissals = s;
        },
        dismissalsStore() {
            return linkedDismissals;
        },
        async listRecipes(householdId) {
            return recipes
                .filter(
                    (row) =>
                        row.householdId === householdId && !isRecipeDraft(row),
                )
                .map(cloneRecipe)
                .sort((a, b) => a.name.localeCompare(b.name));
        },
        async listDraftRecipes(householdId) {
            return recipes
                .filter(
                    (row) =>
                        row.householdId === householdId && isRecipeDraft(row),
                )
                .map(cloneRecipe)
                .sort((a, b) => a.name.localeCompare(b.name));
        },
        async listExpiredDrafts(householdId, now) {
            const cutoff = now.getTime();
            return recipes
                .filter((row) => {
                    if (row.householdId !== householdId) return false;
                    if (!isRecipeDraft(row)) return false;
                    const expires = row.draftExpiresAt
                        ? Date.parse(row.draftExpiresAt)
                        : Date.parse(row.createdAt) + 7 * 24 * 60 * 60 * 1000;
                    return expires < cutoff;
                })
                .map(cloneRecipe);
        },
        async getRecipe(householdId, id) {
            const row = recipes.find(
                (recipe) =>
                    recipe.householdId === householdId && recipe.id === id,
            );
            return row ? cloneRecipe(row) : null;
        },
        async insertRecipe(row) {
            const stamp = clockNow().toISOString();
            const saved: MemoryRecipeRow = {
                ...cloneRecipe(row),
                activityAt: stamp,
                createdAt: stamp,
            };
            recipes.push(saved);
            return cloneRecipe(saved);
        },
        async updateRecipe(row) {
            const idx = recipes.findIndex(
                (recipe) =>
                    recipe.householdId === row.householdId &&
                    recipe.id === row.id,
            );
            if (idx < 0) return null;
            const updated: MemoryRecipeRow = {
                ...cloneRecipe({ ...row, updatedAt: nowIso() }),
                activityAt: clockNow().toISOString(),
                createdAt: recipes[idx]!.createdAt,
            };
            recipes[idx] = updated;
            return cloneRecipe(updated);
        },
        async recipeActivityMsById(householdId) {
            const map = new Map<string, number>();
            for (const recipe of recipes) {
                if (recipe.householdId === householdId) {
                    map.set(recipe.id, Date.parse(recipe.activityAt));
                }
            }
            return map;
        },
        __paritySetRecipeActivityAt(id: string, activityAt: string) {
            const row = recipes.find((recipe) => recipe.id === id);
            if (row) row.activityAt = activityAt;
        },
        // A delete waits for a Save or an edit in flight, as the live
        // store's row lock makes it.
        async deleteRecipe(householdId, id) {
            return recipeLocks.hold(id.toLowerCase(), () =>
                removeRecipe(householdId, id),
            );
        },
        async deleteDraftRecipe(householdId, id) {
            return recipeLocks.hold(id.toLowerCase(), async () => {
                const row = recipes.find(
                    (r) => r.householdId === householdId && r.id === id,
                );
                if (!row || !isRecipeDraft(row)) return false;
                return removeRecipe(householdId, id);
            });
        },
        async listIngredients(householdId, recipeId) {
            return ingredients
                .filter(
                    (row) =>
                        row.householdId === householdId &&
                        row.recipeId === recipeId,
                )
                .slice()
                .sort((a, b) => a.sortOrder - b.sortOrder)
                .map(cloneIngredient);
        },
        async listIngredientsForHousehold(householdId) {
            return ingredients
                .filter((row) => row.householdId === householdId)
                .slice()
                .sort(
                    (a, b) =>
                        a.recipeId.localeCompare(b.recipeId) ||
                        a.sortOrder - b.sortOrder,
                )
                .map(cloneIngredient);
        },
        async insertIngredient(row) {
            const saved = cloneIngredient(row);
            ingredients.push(saved);
            bumpRecipe(row.householdId, row.recipeId);
            return cloneIngredient(saved);
        },
        async updateIngredient(row) {
            const idx = ingredients.findIndex(
                (ingredient) =>
                    ingredient.householdId === row.householdId &&
                    ingredient.id === row.id,
            );
            if (idx < 0) return null;
            ingredients[idx] = cloneIngredient(row);
            bumpRecipe(row.householdId, row.recipeId);
            return cloneIngredient(row);
        },
        async deleteIngredient(householdId, ingredientId) {
            const target = ingredients.find(
                (row) =>
                    row.householdId === householdId && row.id === ingredientId,
            );
            const before = ingredients.length;
            const next = ingredients.filter(
                (row) =>
                    !(
                        row.householdId === householdId &&
                        row.id === ingredientId
                    ),
            );
            const removed = next.length < before;
            ingredients.length = 0;
            ingredients.push(...next);
            if (removed) {
                await cleanupDismissalsForSubject(
                    linkedDismissals,
                    householdId,
                    "recipe_ingredient",
                    ingredientId,
                );
            }
            if (removed && target) {
                bumpRecipe(householdId, target.recipeId);
            }
            return removed;
        },
        async getPortion(householdId, recipeId, userId) {
            const row = portions.find(
                (portion) =>
                    portion.householdId === householdId &&
                    portion.recipeId === recipeId &&
                    portion.userId === userId,
            );
            return row ? { ...row } : null;
        },
        async upsertPortion(row) {
            const idx = portions.findIndex(
                (portion) =>
                    portion.householdId === row.householdId &&
                    portion.recipeId === row.recipeId &&
                    portion.userId === row.userId,
            );
            if (idx >= 0) portions[idx] = { ...row };
            else portions.push({ ...row });
            return { ...row };
        },
        async getImport(householdId, recipeId) {
            const row = imports.get(recipeId);
            if (!row || row.householdId !== householdId) return null;
            return {
                ...row,
                unresolvedLines: [...row.unresolvedLines],
                problems: [...row.problems],
                dismissedMentions: [...row.dismissedMentions],
            };
        },
        async upsertImport(row) {
            const saved = {
                ...row,
                unresolvedLines: [...row.unresolvedLines],
                problems: [...row.problems],
                dismissedMentions: [
                    ...(imports.get(row.recipeId)?.dismissedMentions ??
                        row.dismissedMentions),
                ],
            };
            imports.set(row.recipeId, saved);
            return {
                ...saved,
                dismissedMentions: [...saved.dismissedMentions],
            };
        },
        async addDismissedMention(householdId, recipeId, key) {
            const row = imports.get(recipeId);
            if (!row || row.householdId !== householdId) return false;
            if (!row.dismissedMentions.includes(key)) {
                imports.set(recipeId, {
                    ...row,
                    dismissedMentions: [...row.dismissedMentions, key],
                });
            }
            return true;
        },
        async recordProblems(householdId, recipeId, problems) {
            const imp = imports.get(recipeId);
            if (imp && imp.householdId === householdId) {
                imports.set(recipeId, {
                    ...imp,
                    problems: problems.map((p) => ({ ...p })),
                });
            }
        },
        async promoteDraft(householdId, recipeId) {
            const idx = recipes.findIndex(
                (row) =>
                    row.householdId === householdId &&
                    row.id === recipeId &&
                    row.verification === "unverified",
            );
            if (idx < 0) return false;
            recipes[idx] = {
                ...recipes[idx]!,
                verification: "verified",
                draftExpiresAt: null,
            };
            return true;
        },
        async withRecipeLock(_householdId, recipeId, fn) {
            return recipeLocks.hold(recipeId.toLowerCase(), fn);
        },
        async findRecipeBySourceUrl(householdId, urls) {
            const keys = new Set(
                urls.map((u) => u.trim()).filter((u) => u.length > 0),
            );
            if (keys.size === 0) return null;
            const hit = recipes.find(
                (row) =>
                    row.householdId === householdId &&
                    row.sourceUrl != null &&
                    keys.has(row.sourceUrl),
            );
            return hit ? cloneRecipe(hit) : null;
        },
        async listImports(householdId) {
            const out: RecipeImport[] = [];
            for (const row of imports.values()) {
                if (row.householdId !== householdId) continue;
                out.push({
                    ...row,
                    unresolvedLines: [...row.unresolvedLines],
                    problems: row.problems.map((p) => ({ ...p })),
                    dismissedMentions: [...row.dismissedMentions],
                });
            }
            return out;
        },
        async setFavourite(householdId, userId, recipeId, on) {
            const exists = recipes.some(
                (row) => row.householdId === householdId && row.id === recipeId,
            );
            if (!exists) return false;
            const at = favourites.findIndex(
                (row) =>
                    row.householdId === householdId &&
                    row.userId === userId &&
                    row.recipeId === recipeId,
            );
            if (on && at < 0) {
                favourites.push({ householdId, userId, recipeId });
            } else if (!on && at >= 0) {
                favourites.splice(at, 1);
            }
            return true;
        },
        async listFavourites(householdId, userId) {
            return favourites
                .filter(
                    (row) =>
                        row.householdId === householdId &&
                        row.userId === userId,
                )
                .map((row) => row.recipeId);
        },
    };
}

export async function listRecipes(
    store: RecipesStore,
    householdId: string,
): Promise<Recipe[]> {
    return store.listRecipes(householdId);
}

export async function createRecipe(
    store: RecipesStore,
    input: {
        householdId: string;
        creatorId: string;
        name: string;
        yieldPortions: number;
        instructions?: string | null;
        sourceUrl?: string | null;
        tags?: string[];
        notes?: string | null;
        prepMinutes?: number | null;
        cookMinutes?: number | null;
        verification?: RecipeVerification;
        /** A draft's expiry; imports set it, everything else leaves it null. */
        draftExpiresAt?: string | null;
    },
): Promise<Recipe> {
    const name = input.name.trim();
    if (!name) throw new RecipeInputError("Enter a recipe name.");
    const yieldPortions = parseYield(input.yieldPortions);
    const stamp = nowIso();
    return store.insertRecipe({
        id: newId(),
        householdId: input.householdId,
        creatorId: input.creatorId,
        name,
        yieldPortions,
        instructions: parseOptionalText(
            input.instructions,
            "Instructions",
            20_000,
        ),
        sourceUrl: parseSourceUrl(input.sourceUrl),
        tags: normalizeRecipeTags(input.tags ?? []),
        notes: parseOptionalText(input.notes, "Notes", 5_000),
        prepMinutes: parseOptionalMinutes(input.prepMinutes, "prep time"),
        cookMinutes: parseOptionalMinutes(input.cookMinutes, "cook time"),
        verification: input.verification ?? "verified",
        draftExpiresAt: input.draftExpiresAt ?? null,
        updatedAt: stamp,
    });
}

/**
 * Deletes a recipe. A removal (not an edit, not a new recipe) tells the
 * household through `deps.notify`, once the store has deleted it, with the
 * recipe's name as it stood. A draft's removal tells nobody: only the person
 * who imported it has seen it.
 */
export async function deleteRecipe(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
    actor: { userId: string; isOwner: boolean },
    deps: { notify?: Notify } = {},
): Promise<boolean> {
    const recipe = await store.getRecipe(householdId, recipeId);
    if (!recipe) return false;
    assertCanDeleteRecipe(recipe, actor);
    const deleted = await store.deleteRecipe(householdId, recipeId);
    if (deleted && !isRecipeDraft(recipe)) {
        await deps.notify?.({
            kind: "recipe_changes",
            subjectKind: "recipe",
            subjectId: recipe.id,
            payload: { recipeName: recipe.name },
        });
    }
    return deleted;
}

/** Only the creator or the household owner may delete a recipe. */
export function assertCanDeleteRecipe(
    recipe: Pick<Recipe, "creatorId">,
    actor: { userId: string; isOwner: boolean },
): void {
    if (recipe.creatorId !== actor.userId && !actor.isOwner) {
        throw new RecipeForbiddenError(
            "Only the creator or household owner can delete this recipe.",
        );
    }
}

/**
 * Runs one edit of a recipe under its edit lock (`withRecipeLock`): the
 * recipe is read inside it, so the guard and the write see what is there
 * now, and a draft's problems are recorded before the lock is let go.
 */
async function editUnderLock<T>(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
    edit: (recipe: Recipe) => Promise<T>,
): Promise<T> {
    return store.withRecipeLock(householdId, recipeId, async () => {
        const recipe = await requireRecipe(store, householdId, recipeId);
        const result = await edit(recipe);
        await recordDraftProblems(
            store,
            householdId,
            recipeId,
            isRecipeDraft(recipe),
        );
        return result;
    });
}

export async function updateRecipe(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
    patch: RecipePatch,
): Promise<Recipe> {
    await editUnderLock(store, householdId, recipeId, async (recipe) => {
        const next: Recipe = {
            ...recipe,
            name: patch.name === undefined ? recipe.name : patch.name.trim(),
            yieldPortions:
                patch.yieldPortions === undefined
                    ? recipe.yieldPortions
                    : parseYield(patch.yieldPortions),
            instructions:
                patch.instructions === undefined
                    ? recipe.instructions
                    : parseOptionalText(
                          patch.instructions,
                          "Instructions",
                          20_000,
                      ),
            sourceUrl:
                patch.sourceUrl === undefined
                    ? recipe.sourceUrl
                    : parseSourceUrl(patch.sourceUrl),
            tags:
                patch.tags === undefined
                    ? recipe.tags
                    : normalizeRecipeTags(patch.tags),
            notes:
                patch.notes === undefined
                    ? recipe.notes
                    : parseOptionalText(patch.notes, "Notes", 5_000),
            prepMinutes:
                patch.prepMinutes === undefined
                    ? recipe.prepMinutes
                    : parseOptionalMinutes(patch.prepMinutes, "prep time"),
            cookMinutes:
                patch.cookMinutes === undefined
                    ? recipe.cookMinutes
                    : parseOptionalMinutes(patch.cookMinutes, "cook time"),
        };
        if (!next.name) throw new RecipeInputError("Enter a recipe name.");
        await guardBaseEdit(store, recipe, (ingredients) => ({
            recipe: next,
            ingredients,
        }));
        const saved = await store.updateRecipe(next);
        if (!saved) throw new RecipeInputError("Unknown recipe.");
        return saved;
    });
    const after = await store.getRecipe(householdId, recipeId);
    if (!after) throw new RecipeInputError("Unknown recipe.");
    return after;
}

async function requireIngredient(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
    ingredientId: string,
): Promise<RecipeIngredient> {
    await requireRecipe(store, householdId, recipeId);
    const ingredients = await store.listIngredients(householdId, recipeId);
    const ingredient = ingredients.find((row) => row.id === ingredientId);
    if (!ingredient) throw new RecipeInputError("Unknown ingredient.");
    return ingredient;
}

export async function updateRecipeIngredient(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
    ingredientId: string,
    patch: RecipeIngredientPatch,
    foods?: FoodsStore,
): Promise<RecipeIngredient> {
    return editUnderLock(store, householdId, recipeId, async (recipe) => {
        const ingredient = await requireIngredient(
            store,
            householdId,
            recipeId,
            ingredientId,
        );
        const note =
            patch.note === undefined
                ? ingredient.note
                : parseOptionalText(patch.note, "Ingredient note", 500);
        // A blank unit (an untouched form field) means "not given", not grams.
        const unitIn = patch.unit?.trim() ? patch.unit : undefined;
        let quantity: RecipeIngredient["quantity"];
        if (patch.amount === null) {
            quantity = null;
        } else if (patch.amount === undefined) {
            if (ingredient.quantity == null) {
                quantity = null;
            } else {
                quantity = {
                    amount: ingredient.quantity.amount,
                    unit:
                        unitIn === undefined
                            ? ingredient.quantity.unit
                            : parseUnit(unitIn),
                };
            }
        } else {
            const amount = parseAmount(patch.amount);
            let unit;
            if (unitIn !== undefined) {
                unit = parseUnit(unitIn);
            } else if (ingredient.quantity?.unit) {
                unit = ingredient.quantity.unit;
            } else if (foods && ingredient.foodId) {
                const food = await foods.getFood(
                    householdId,
                    ingredient.foodId,
                );
                unit = parseUnit(
                    storedFoodUnit(undefined, food ?? { defaultUnit: "g" }),
                );
            } else {
                unit = parseUnit(undefined);
            }
            quantity = { amount, unit };
        }
        const proposed: RecipeIngredient = {
            ...ingredient,
            quantity,
            note: noteForUnmeasuredIngredient(quantity, note),
        };
        await guardBaseEdit(store, recipe, (ingredients) => ({
            ingredients: ingredients.map((row) =>
                row.id === proposed.id ? proposed : row,
            ),
        }));
        const saved = await store.updateIngredient(proposed);
        if (!saved) throw new RecipeInputError("Unknown ingredient.");
        return saved;
    });
}

export async function removeRecipeIngredient(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
    ingredientId: string,
): Promise<boolean> {
    return editUnderLock(store, householdId, recipeId, async (recipe) => {
        await requireIngredient(store, householdId, recipeId, ingredientId);
        await guardBaseEdit(store, recipe, (ingredients) => ({
            ingredients: ingredients.filter((row) => row.id !== ingredientId),
        }));
        return store.deleteIngredient(householdId, ingredientId);
    });
}

export async function reorderRecipeIngredients(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
    orderedIds: string[],
): Promise<RecipeIngredient[]> {
    return editUnderLock(store, householdId, recipeId, async () => {
        const ingredients = await store.listIngredients(householdId, recipeId);
        if (orderedIds.length !== ingredients.length) {
            throw new RecipeInputError(
                "Send every ingredient id exactly once to reorder.",
            );
        }
        const byId = new Map(ingredients.map((row) => [row.id, row]));
        const seen = new Set<string>();
        for (const id of orderedIds) {
            if (!byId.has(id) || seen.has(id)) {
                throw new RecipeInputError(
                    "Send every ingredient id exactly once to reorder.",
                );
            }
            seen.add(id);
        }
        const next: RecipeIngredient[] = [];
        for (const [index, id] of orderedIds.entries()) {
            const row = byId.get(id)!;
            const saved = await store.updateIngredient({
                ...row,
                sortOrder: index,
            });
            if (saved) next.push(saved);
        }
        return next;
    });
}

async function requireRecipe(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
): Promise<Recipe> {
    const recipe = await store.getRecipe(householdId, recipeId);
    if (!recipe) throw new RecipeInputError("Unknown recipe.");
    return recipe;
}

function wrapFoodsError(err: unknown): never {
    if (err instanceof FoodsInputError) {
        throw new RecipeInputError(err.message);
    }
    throw err;
}

/**
 * Adds a line for `food` after the recipe's last, under the recipe's edit
 * lock: a saved recipe's check is guarded first.
 */
async function appendIngredientUnderLock(
    store: RecipesStore,
    input: { householdId: string; recipeId: string },
    food: Food,
    quantity: RecipeIngredient["quantity"],
    note: string | null,
): Promise<RecipeIngredient> {
    return editUnderLock(
        store,
        input.householdId,
        input.recipeId,
        async (recipe) => {
            const existing = await store.listIngredients(
                input.householdId,
                recipe.id,
            );
            const proposed: RecipeIngredient = {
                id: newId(),
                householdId: input.householdId,
                recipeId: recipe.id,
                kind: "food",
                displayName: food.name,
                quantity,
                foodId: food.id,
                sortOrder: existing.length,
                note: noteForUnmeasuredIngredient(quantity, note),
            };
            await guardBaseEdit(store, recipe, (ingredients) => ({
                ingredients: [...ingredients, proposed],
            }));
            return store.insertIngredient(proposed);
        },
    );
}

export async function addRecipeIngredientById(
    store: RecipesStore,
    foods: FoodsStore,
    input: {
        householdId: string;
        recipeId: string;
        foodId: string;
        amount?: number | null;
        unit?: string;
        note?: string | null;
    },
): Promise<RecipeIngredient> {
    await requireRecipe(store, input.householdId, input.recipeId);
    let food: Food;
    let quantity: RecipeIngredient["quantity"];
    try {
        food = await findFoodById(foods, input.householdId, input.foodId);
        if (food.kind !== "food") {
            throw new RecipeInputError("That catalog item is a supply.");
        }
        quantity = quantityForNewIngredient(input.amount, input.unit, food);
    } catch (err) {
        wrapFoodsError(err);
    }
    return appendIngredientUnderLock(
        store,
        input,
        food,
        quantity,
        input.note ?? null,
    );
}

/**
 * Changes which food a base ingredient is, and how much: the line takes the
 * food's name, and its amount (none is "to taste") in the unit given or the
 * food's own. The same checks as adding a food: it must be in the catalog and
 * not a supply.
 */
export async function swapRecipeIngredientFood(
    store: RecipesStore,
    foods: FoodsStore,
    input: {
        householdId: string;
        recipeId: string;
        ingredientId: string;
        foodId: string;
        amount?: number | null;
        unit?: string;
        /** The line's note after the swap; absent keeps the line's own. */
        note?: string | null;
    },
): Promise<RecipeIngredient> {
    await requireIngredient(
        store,
        input.householdId,
        input.recipeId,
        input.ingredientId,
    );
    let food: Food;
    let quantity: RecipeIngredient["quantity"];
    try {
        food = await findFoodById(foods, input.householdId, input.foodId);
        if (food.kind !== "food") {
            throw new RecipeInputError("That catalog item is a supply.");
        }
        quantity = quantityForNewIngredient(input.amount, input.unit, food);
    } catch (err) {
        wrapFoodsError(err);
    }
    return editUnderLock(
        store,
        input.householdId,
        input.recipeId,
        async (recipe) => {
            const ingredient = await requireIngredient(
                store,
                input.householdId,
                recipe.id,
                input.ingredientId,
            );
            const note =
                input.note === undefined
                    ? ingredient.note
                    : parseOptionalText(input.note, "Ingredient note", 500);
            const proposed: RecipeIngredient = {
                ...ingredient,
                foodId: food.id,
                displayName: food.name,
                quantity,
                note: noteForUnmeasuredIngredient(quantity, note),
            };
            await guardBaseEdit(store, recipe, (ingredients) => ({
                ingredients: ingredients.map((row) =>
                    row.id === proposed.id ? proposed : row,
                ),
            }));
            const saved = await store.updateIngredient(proposed);
            if (!saved) throw new RecipeInputError("Unknown ingredient.");
            return saved;
        },
    );
}

export async function addRecipeIngredientByBarcode(
    store: RecipesStore,
    foods: FoodsStore,
    input: {
        householdId: string;
        recipeId: string;
        barcode: string;
        amount?: number | null;
        unit?: string;
    },
    opts: {
        lookup: (barcode: string) => Promise<FoodResult | null>;
    },
): Promise<RecipeIngredient> {
    await requireRecipe(store, input.householdId, input.recipeId);
    let food: Food;
    let quantity: RecipeIngredient["quantity"];
    try {
        food = await findOrCreateFoodByBarcode(
            foods,
            input.householdId,
            input.barcode,
            opts.lookup,
        );
        quantity = quantityForNewIngredient(input.amount, input.unit, food);
    } catch (err) {
        wrapFoodsError(err);
    }
    return appendIngredientUnderLock(store, input, food, quantity, null);
}

export async function addRecipeManualIngredient(
    store: RecipesStore,
    foods: FoodsStore,
    input: {
        householdId: string;
        recipeId: string;
        name: string;
        amount?: number | null;
        unit?: string;
        onSimilar?: OnSimilar;
    },
): Promise<RecipeIngredient> {
    await requireRecipe(store, input.householdId, input.recipeId);
    let food: Food;
    let quantity: RecipeIngredient["quantity"];
    try {
        food = await findOrCreateManualFood(
            foods,
            input.householdId,
            "food",
            input.name,
            { onSimilar: input.onSimilar },
        );
        quantity = quantityForNewIngredient(input.amount, input.unit, food);
    } catch (err) {
        wrapFoodsError(err);
    }
    return appendIngredientUnderLock(store, input, food, quantity, null);
}

/**
 * Which food a line should be: a catalog food by id (a pick), or a name the
 * person typed, resolved as an agent's `name` is (an exact food, else the
 * similar-foods question unless `onSimilar` is "create").
 */
export type RecipeLineFood =
    { foodId: string } | { name: string; onSimilar?: OnSimilar };

/**
 * The edit sheet's Save and the agent's `update_recipe_ingredient`: the line's
 * amount, unit and note, and its food when another is named. A new food, the
 * amount and the note go in as one write (`swapRecipeIngredientFood`), so a
 * saved recipe that the change would break is refused and the line stays as it
 * was. A name or id that is the line's own food (or none) changes only amount,
 * unit and note. `amount` null is "to taste"; absent keeps the line's amount
 * (and, on a swap, its unit unless one is given).
 */
export async function editRecipeIngredient(
    store: RecipesStore,
    foods: FoodsStore,
    input: {
        householdId: string;
        recipeId: string;
        ingredientId: string;
        amount?: number | null;
        unit?: string;
        note?: string | null;
        food?: RecipeLineFood;
    },
): Promise<RecipeIngredient> {
    const { householdId, recipeId, ingredientId } = input;
    return store.withRecipeLock(householdId, recipeId, async () => {
        const ingredient = await requireIngredient(
            store,
            householdId,
            recipeId,
            ingredientId,
        );
        let food: Food | null = null;
        if (input.food) {
            try {
                if ("foodId" in input.food) {
                    food = await findFoodById(
                        foods,
                        householdId,
                        input.food.foodId,
                    );
                } else if (input.food.name.trim()) {
                    const current = ingredient.foodId
                        ? await foods.getFood(householdId, ingredient.foodId)
                        : null;
                    const same =
                        current != null &&
                        normalizeFoodName(current.name) ===
                            normalizeFoodName(input.food.name);
                    if (!same) {
                        food = await findOrCreateManualFood(
                            foods,
                            householdId,
                            "food",
                            input.food.name,
                            { onSimilar: input.food.onSimilar },
                        );
                    }
                }
            } catch (err) {
                wrapFoodsError(err);
            }
        }
        if (food && food.id !== ingredient.foodId) {
            const keepAmount = input.amount === undefined;
            return swapRecipeIngredientFood(store, foods, {
                householdId,
                recipeId,
                ingredientId,
                foodId: food.id,
                amount: keepAmount
                    ? (ingredient.quantity?.amount ?? null)
                    : input.amount,
                unit: input.unit?.trim()
                    ? input.unit
                    : keepAmount
                      ? ingredient.quantity?.unit
                      : undefined,
                note: input.note,
            });
        }
        return updateRecipeIngredient(
            store,
            householdId,
            recipeId,
            ingredientId,
            { amount: input.amount, unit: input.unit, note: input.note },
            foods,
        );
    });
}

/**
 * An unreadable import line becomes an ingredient: the line is added as the
 * food the person names (`addRecipeIngredientById`, or
 * `addRecipeManualIngredient` for a name, which may answer with the
 * similar-foods question and writes nothing), then dropped from the import's
 * unresolved lines and the check run again. One lock holds both; a line that
 * is no longer unresolved is refused before anything is written.
 */
export async function resolveLineAsIngredient(
    store: RecipesStore,
    foods: FoodsStore,
    input: {
        householdId: string;
        recipeId: string;
        line: string;
        food: RecipeLineFood;
        amount?: number | null;
        unit?: string;
    },
): Promise<RecipeIngredient> {
    const { householdId, recipeId } = input;
    const line = input.line.trim();
    return store.withRecipeLock(householdId, recipeId, async () => {
        await requireRecipe(store, householdId, recipeId);
        const importRow = await store.getImport(householdId, recipeId);
        if (
            !line ||
            !importRow?.unresolvedLines.some((l) => l.trim() === line)
        ) {
            throw new RecipeInputError("That line is already handled.");
        }
        const ingredient =
            "foodId" in input.food
                ? await addRecipeIngredientById(store, foods, {
                      householdId,
                      recipeId,
                      foodId: input.food.foodId,
                      amount: input.amount,
                      unit: input.unit,
                  })
                : await addRecipeManualIngredient(store, foods, {
                      householdId,
                      recipeId,
                      name: input.food.name,
                      amount: input.amount,
                      unit: input.unit,
                      onSimilar: input.food.onSimilar,
                  });
        await resolveUnresolvedLines(store, householdId, recipeId, [line]);
        return ingredient;
    });
}

export async function setPersonPortion(
    store: RecipesStore,
    input: {
        householdId: string;
        recipeId: string;
        userId: string;
        portionCount: number;
    },
): Promise<RecipePortion> {
    await requireRecipe(store, input.householdId, input.recipeId);
    const portionCount = parseAmount(input.portionCount);
    return store.upsertPortion({
        recipeId: input.recipeId,
        householdId: input.householdId,
        userId: input.userId,
        portionCount,
    });
}

export async function getRecipeView(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
    userId: string,
    /** When given, the viewer's own version of the recipe is shown. */
    variants?: RecipeVariantsStore,
): Promise<RecipeView> {
    const recipe = await requireRecipe(store, householdId, recipeId);
    const [base, portion, overrides] = await Promise.all([
        store.listIngredients(householdId, recipeId),
        store.getPortion(householdId, recipeId, userId),
        variants
            ? variants.listOverrides(householdId, recipeId)
            : Promise.resolve([]),
    ]);
    const portionCount = portion?.portionCount ?? 1;
    const version = variantFor(
        { id: recipeId, ingredients: base },
        overrides,
        userId,
    );
    const hasVersion = version.overrideCount > 0;
    const lines = hasVersion
        ? version.ingredients
        : base.map((row) => ({ ...row, change: null }));
    return {
        ...recipe,
        portionCount,
        variant: hasVersion
            ? {
                  overrideCount: version.overrideCount,
                  removed: version.removed,
              }
            : null,
        ingredients: lines.map(({ change, ...ingredient }) => {
            const line: RecipeIngredient = {
                id: ingredient.id,
                householdId: ingredient.householdId,
                recipeId: ingredient.recipeId,
                kind: ingredient.kind,
                displayName: ingredient.displayName,
                quantity: ingredient.quantity,
                foodId: ingredient.foodId,
                sortOrder: ingredient.sortOrder,
                note: ingredient.note,
            };
            return {
                ...line,
                change,
                perPortionAmount:
                    line.quantity == null
                        ? null
                        : perPortionAmount(
                              line.quantity.amount,
                              recipe.yieldPortions,
                          ),
                personAmount:
                    line.quantity == null
                        ? null
                        : amountForPortion(
                              line.quantity.amount,
                              recipe.yieldPortions,
                              portionCount,
                          ),
            };
        }),
    };
}

/**
 * How many portions a cook or a grocery run is for. By default it is the sum
 * of the members' portions: one meal, nothing left over. `total` overrides it
 * for a whole batch (a loaf, a casserole) or for leftovers ("cook once, eat
 * twice"). It can exceed the members' sum, never fall below it: the extra is
 * cooked or bought but not logged as eaten.
 */
export function resolveTotalPortions(
    memberPortions: number,
    total?: number | null,
): number {
    if (total == null) {
        if (!(memberPortions > 0)) {
            throw new RecipeInputError(
                "Select who this is for, or enter total portions.",
            );
        }
        return memberPortions;
    }
    if (!Number.isFinite(total) || total <= 0) {
        throw new RecipeInputError("Enter total portions greater than zero.");
    }
    if (total < memberPortions) {
        throw new RecipeInputError(
            `Total portions (${total}) can't be less than the portions for people (${memberPortions}).`,
        );
    }
    return total;
}

export async function addRecipeToGrocery(opts: {
    recipes: RecipesStore;
    grocery: GroceryListStore;
    settings: SettingsStore;
    fridgeItems: LinkedNeed[];
    householdId: string;
    recipeId: string;
    storeId: string;
    portionCounts: number[];
    /** See resolveTotalPortions. */
    totalPortions?: number | null;
    /**
     * Who the portions are for. With `variants`, each member's portions are
     * shopped from that member's version of the recipe, and the portions
     * nobody is named for from the base.
     */
    members?: readonly MemberPortion[];
    variants?: RecipeVariantsStore;
    foodsById?: ReadonlyMap<string, Food>;
    foods?: FoodsStore;
}): Promise<{
    added: GroceryLine[];
    skipped: RecipeGroceryRemainderLine[];
    plan: RecipeGroceryRemainderLine[];
    totalPortions: number;
}> {
    const totalPortions = resolveTotalPortions(
        opts.portionCounts.reduce((sum, n) => sum + n, 0),
        opts.totalPortions,
    );
    const stores = await opts.settings.listStores(opts.householdId);
    if (!stores.some((store) => store.id === opts.storeId)) {
        throw new RecipeInputError("Unknown store.");
    }
    const recipe = await requireRecipe(
        opts.recipes,
        opts.householdId,
        opts.recipeId,
    );
    await assertRecipeVerified(opts.recipes, opts.householdId, opts.recipeId);
    const ingredients = await opts.recipes.listIngredients(
        opts.householdId,
        opts.recipeId,
    );
    if (ingredients.length === 0) {
        throw new RecipeInputError("Add an ingredient first.");
    }
    const overrides =
        opts.variants && (opts.members?.length ?? 0) > 0
            ? await opts.variants.listOverrides(opts.householdId, recipe.id)
            : [];
    // Always totalled through recipeNeeds, with versions or without: the lines
    // already hold the total each person's version needs, so they are scaled
    // by one (yield and total are the same number), and an ingredient the
    // recipe lists twice (flour 300 g and 0.2 kg) is one need, netted against
    // the stock once whoever has a version.
    const plan = recipeToGroceryRemainder({
        ingredients: recipeNeeds({
            ingredients,
            yieldPortions: recipe.yieldPortions,
            overrides,
            members: opts.members ?? [],
            totalPortions,
            recipeId: recipe.id,
            foodsById: opts.foodsById,
        }).map((ingredient) => ({
            displayName: ingredient.displayName,
            quantity: ingredient.quantity,
            foodId: ingredient.foodId,
        })),
        yieldPortions: totalPortions,
        portionCounts: opts.portionCounts,
        totalPortions,
        stock: opts.fridgeItems,
        foodsById: opts.foodsById,
    });
    const otherSectionId = await resolveGrocerySectionId(
        opts.settings,
        opts.storeId,
    );
    const allSections = (
        await Promise.all(
            stores.map((store) => opts.settings.listSections(store.id)),
        )
    ).flat();
    const storeSections = allSections.filter(
        (row) => row.storeId === opts.storeId,
    );
    const existingLines = await opts.grocery.listLines(opts.householdId);
    const foodsById = opts.foodsById ?? new Map<string, Food>();
    let familyById: Map<string, string>;
    if (opts.foods) {
        const listed = await opts.foods.listFoods(opts.householdId);
        familyById = new Map(listed.map((row) => [row.id, familyOf(row)]));
    } else {
        familyById = new Map(
            [...foodsById.values()].map((row) => [row.id, familyOf(row)]),
        );
    }
    function familyKey(foodId: string): string {
        return familyById.get(foodId) ?? foodId;
    }
    function listHasFoodFamily(foodId: string | null): boolean {
        if (!foodId) return false;
        const family = familyKey(foodId);
        return existingLines.some((row) => {
            if (!row.foodId) return false;
            return familyKey(row.foodId) === family;
        });
    }

    const added: GroceryLine[] = [];
    const skipped: RecipeGroceryRemainderLine[] = [];
    for (const line of plan) {
        if (line.unmeasured) {
            if (line.skipped || listHasFoodFamily(line.foodId ?? null)) {
                skipped.push(line);
                continue;
            }
            const lineFamily = line.foodId
                ? familyIdOf(line.foodId, foodsById)
                : null;
            const ingredient = ingredients.find(
                (row) =>
                    (lineFamily &&
                        row.foodId &&
                        familyIdOf(row.foodId, foodsById) === lineFamily) ||
                    row.displayName === line.displayName,
            );
            const kind = ingredient?.kind ?? "food";
            const foodId = line.foodId ?? ingredient?.foodId ?? null;
            if (!foodId) {
                skipped.push(line);
                continue;
            }
            const food = foodsById.get(foodId);
            // The amount sits under the "to taste" note: a placeholder 1, in a
            // unit that is not 1 g of salt.
            const placeholderUnit = placeholderAmountUnit({
                defaultUnit: food?.defaultUnit ?? "",
            });
            const section = suggestGrocerySection({
                sections: storeSections,
                allSections,
                lines: existingLines,
                kind,
                foodId,
                displayName: line.displayName,
                familyById,
            });
            const inserted = await opts.grocery.insertLine({
                id: newId(),
                householdId: opts.householdId,
                storeId: opts.storeId,
                sectionId: section?.id ?? otherSectionId,
                kind,
                displayName: line.displayName,
                quantity: { amount: 1, unit: placeholderUnit },
                foodId,
                checked: false,
                note: "to taste",
                source: "recipe",
                sourceFridgeItemId: null,
            });
            existingLines.push(inserted);
            added.push(inserted);
            continue;
        }
        if (line.skipped || line.remainder == null) {
            skipped.push(line);
            continue;
        }
        const lineFamily = line.foodId
            ? familyIdOf(line.foodId, foodsById)
            : null;
        const ingredient = ingredients.find(
            (row) =>
                (lineFamily &&
                    row.foodId &&
                    familyIdOf(row.foodId, foodsById) === lineFamily) ||
                row.displayName === line.displayName,
        );
        const kind = ingredient?.kind ?? "food";
        const foodId = line.foodId ?? ingredient?.foodId ?? null;
        const section = suggestGrocerySection({
            sections: storeSections,
            allSections,
            lines: existingLines,
            kind,
            foodId,
            displayName: line.displayName,
            familyById,
        });
        const inserted = await opts.grocery.insertLine({
            id: newId(),
            householdId: opts.householdId,
            storeId: opts.storeId,
            sectionId: section?.id ?? otherSectionId,
            kind,
            displayName: line.displayName,
            quantity: line.remainder,
            foodId,
            checked: false,
            source: "recipe",
            sourceFridgeItemId: null,
            note: null,
        });
        added.push(inserted);
    }
    return { added, skipped, plan, totalPortions };
}

export function ingredientGaps(
    ingredient: RecipeIngredient,
    food: Food | undefined,
): IngredientGapKind[] {
    const missing: IngredientGapKind[] = [];
    for (const gap of recipeIngredientGaps(ingredient, food)) {
        switch (gap.reason) {
            case "no_food":
            case "no_nutrition":
            case "partial_nutrition":
                if (!missing.includes("nutrition")) missing.push("nutrition");
                break;
            case "missing_grams_per_each":
                if (!missing.includes("grams_per_each")) {
                    missing.push("grams_per_each");
                }
                break;
            case "missing_grams_per_ml":
                if (!missing.includes("grams_per_ml")) {
                    missing.push("grams_per_ml");
                }
                break;
            case "no_amount":
                if (!missing.includes("amount")) missing.push("amount");
                break;
            default:
                break;
        }
    }
    return missing;
}

export function recipeCanMakeNow(
    recipe: Recipe,
    ingredients: RecipeIngredient[],
    fridgeStock: LinkedNeed[],
    foodsById: ReadonlyMap<string, Food> = new Map(),
): boolean {
    if (recipe.verification === "unverified") return false;
    if (ingredients.length === 0) return false;
    return ingredients.every((ingredient) => {
        const tag = alreadyHaveTag(
            {
                quantity: ingredient.quantity,
                foodId: ingredient.foodId,
            },
            fridgeStock,
            foodsById,
        );
        return tag?.cover === "full";
    });
}

/** Prep plus cook minutes when both are known; null when either is unknown. */
export function recipeTotalMinutes(recipe: Recipe): number | null {
    const { prepMinutes, cookMinutes } = recipe;
    if (prepMinutes == null || cookMinutes == null) return null;
    return prepMinutes + cookMinutes;
}

/** Card copy for partial or total time; empty when both are unknown. */
export function recipeTimeLabel(recipe: Recipe): string {
    const { prepMinutes, cookMinutes } = recipe;
    const total = recipeTotalMinutes(recipe);
    if (total != null) return `${total} min`;
    if (prepMinutes != null) return `Prep ${prepMinutes} min`;
    if (cookMinutes != null) return `Cook ${cookMinutes} min`;
    return "";
}

/** Per-portion protein is at least 25% of kcal (protein_g × 4 / kcal). */
export function recipeHighProtein(macrosPerPortion: RecipeMacros): boolean {
    const { calories, protein_g } = macrosPerPortion;
    if (calories == null || protein_g == null || calories <= 0) return false;
    return (protein_g * 4) / calories >= 0.25;
}

export function recipeMissingIngredientCount(
    ingredients: RecipeIngredient[],
    fridgeStock: LinkedNeed[],
    foodsById: ReadonlyMap<string, Food> = new Map(),
): number {
    if (ingredients.length === 0) return 0;
    let missing = 0;
    for (const ingredient of ingredients) {
        const tag = alreadyHaveTag(
            {
                quantity: ingredient.quantity,
                foodId: ingredient.foodId,
            },
            fridgeStock,
            foodsById,
        );
        if (tag?.cover !== "full") missing += 1;
    }
    return missing;
}

export type RecipeFilterFlags = {
    cookable: boolean;
    highProtein: boolean;
    quick: boolean;
    missingCount: number;
    hasIngredients: boolean;
};

export type RecipeFilterRow = {
    recipe: Recipe;
    ingredients: RecipeIngredient[];
    macrosPerPortion: RecipeMacros;
};

export function recipeFilterFlags(
    row: RecipeFilterRow,
    fridgeStock: LinkedNeed[],
    foodsById: ReadonlyMap<string, Food> = new Map(),
): RecipeFilterFlags {
    const totalMinutes = recipeTotalMinutes(row.recipe);
    const hasIngredients = row.ingredients.length > 0;
    return {
        cookable: hasIngredients
            ? recipeCanMakeNow(
                  row.recipe,
                  row.ingredients,
                  fridgeStock,
                  foodsById,
              )
            : false,
        highProtein: recipeHighProtein(row.macrosPerPortion),
        quick: totalMinutes != null && totalMinutes <= 30,
        missingCount: recipeMissingIngredientCount(
            row.ingredients,
            fridgeStock,
            foodsById,
        ),
        hasIngredients,
    };
}

/** Pure filter metadata for each recipe row (cookable, high protein, quick, missing count). */
export function recipeFilters(
    rows: RecipeFilterRow[],
    fridgeStock: LinkedNeed[],
    foodsById: ReadonlyMap<string, Food> = new Map(),
): RecipeFilterFlags[] {
    return rows.map((row) => recipeFilterFlags(row, fridgeStock, foodsById));
}

export function recipeIsSafeFor(
    ingredients: RecipeIngredient[],
    foodsById: ReadonlyMap<string, Food>,
    person: {
        allergens: MemberAllergen[];
        dislikes: { displayName: string }[];
    },
): boolean {
    const names = ingredients.map((row) => row.displayName);
    if (recipeDislikeNote(names, person.dislikes, "member") != null) {
        return false;
    }
    for (const ingredient of ingredients) {
        const food = ingredient.foodId
            ? foodsById.get(ingredient.foodId)
            : undefined;
        const allergens = food?.allergens ?? [];
        for (const row of person.allergens) {
            if (row.allergen === "other") {
                const label = row.otherLabel?.trim().toLowerCase();
                if (
                    allergens.some(
                        (code) => code.trim().toLowerCase() === "other",
                    ) ||
                    (label &&
                        ingredient.displayName.toLowerCase().includes(label))
                ) {
                    return false;
                }
                continue;
            }
            if (
                allergens.some(
                    (code) => code.trim().toLowerCase() === row.allergen,
                )
            ) {
                return false;
            }
        }
    }
    return true;
}

export function recipeMatchesFilter(
    recipe: Recipe,
    ingredients: RecipeIngredient[],
    foodsById: ReadonlyMap<string, Food>,
    fridgeStock: LinkedNeed[],
    filter: RecipeListFilter,
): boolean {
    if (filter.tag) {
        const tag = filter.tag.trim().toLowerCase();
        if (tag && !recipe.tags.includes(tag)) return false;
    }
    if (filter.verification && recipe.verification !== filter.verification) {
        return false;
    }
    if (
        filter.canMakeNow &&
        !recipeCanMakeNow(recipe, ingredients, fridgeStock, foodsById)
    ) {
        return false;
    }
    if (
        filter.safeFor &&
        !recipeIsSafeFor(ingredients, foodsById, filter.safeFor)
    ) {
        return false;
    }
    return true;
}

export async function listRecipesFiltered(
    store: RecipesStore,
    householdId: string,
    foodsById: ReadonlyMap<string, Food>,
    fridgeStock: LinkedNeed[],
    filter: RecipeListFilter,
): Promise<Recipe[]> {
    // Drafts are their own listing: asking for unverified recipes asks for
    // them, and every other filter only ever sees saved recipes.
    const recipes =
        filter.verification === "unverified"
            ? await store.listDraftRecipes(householdId)
            : await store.listRecipes(householdId);
    const matched: Recipe[] = [];
    const flags = new Map<string, RecipeFilterFlags>();
    const needFlags = (filter.filters?.length ?? 0) > 0;
    for (const recipe of recipes) {
        const ingredients = await store.listIngredients(householdId, recipe.id);
        if (
            !matchesRecipeQuery(recipe, filter.query ?? "") ||
            !recipeMatchesFilter(
                recipe,
                ingredients,
                foodsById,
                fridgeStock,
                filter,
            )
        ) {
            continue;
        }
        matched.push(recipe);
        if (!needFlags) continue;
        flags.set(
            recipe.id,
            recipeFilterFlags(
                {
                    recipe,
                    ingredients,
                    macrosPerPortion: macrosForPerson(
                        ingredients,
                        recipe.yieldPortions,
                        1,
                        foodsById,
                    ),
                },
                fridgeStock,
                foodsById,
            ),
        );
    }
    return applyFilters(matched, filter.filters ?? [], {
        flags,
        favouriteIds: filter.favouriteIds ?? new Set(),
    });
}

type ImportLineResolved = {
    index: number;
    line: RecipeImportIngredient;
    food: Food;
    quantity: RecipeIngredient["quantity"];
    note: string | null;
};

function validateImportLine(line: RecipeImportIngredient): {
    quantity: RecipeIngredient["quantity"];
    note: string | null;
} {
    const name = line.name?.trim() ?? "";
    if (!name) {
        throw new RecipeInputError("Each ingredient needs a name.");
    }
    const quantity =
        line.amount == null
            ? null
            : {
                  amount: parseAmount(line.amount),
                  unit: parseUnit(line.unit),
              };
    // No default note here: an import only counts as "not measured" when the
    // caller says so (note "to taste"), otherwise the check asks for an amount.
    const note = parseOptionalText(line.note, "Ingredient note", 500);
    return { quantity, note };
}

export async function importRecipeFromText(
    store: RecipesStore,
    foods: FoodsStore,
    input: {
        householdId: string;
        creatorId: string;
        text: string;
        instructions?: string | null;
        sourceUrl?: string | null;
        name?: string;
        yieldPortions?: number;
        ingredients?: RecipeImportIngredient[];
        tags?: string[];
        notes?: string | null;
        prepMinutes?: number | null;
        cookMinutes?: number | null;
        onSimilar?: OnSimilar;
    },
    opts: {
        lookup: (barcode: string) => Promise<FoodResult | null>;
        transaction?: <T>(fn: () => Promise<T>) => Promise<T>;
    },
): Promise<{
    recipe: Recipe;
    ingredients: RecipeIngredient[];
    gaps: IngredientGap[];
    verification: RecipeVerification;
    problems: RecipeProblem[];
}> {
    const rawText = parseOptionalText(input.text, "Recipe text", 20_000);
    if (!rawText) throw new RecipeInputError("Enter recipe text.");
    const extractedName = input.name?.trim() ?? "";
    const nameFromText =
        rawText
            .split(/\r?\n/)
            .map((line) => line.trim())
            .find((line) => line.length > 0) ?? "";
    const name = extractedName || nameFromText;
    if (!name) throw new RecipeInputError("Enter a recipe name.");

    const lines = input.ingredients ?? [];
    const validated = lines.map((line) => validateImportLine(line));

    const onSimilar = input.onSimilar ?? "create";
    if (onSimilar === "ask") {
        const namesToCheck: string[] = [];
        for (const line of lines) {
            if (line.foodId?.trim()) continue;
            if (line.barcode?.trim()) continue;
            if (line.newFood === true) continue;
            const n = line.name?.trim() ?? "";
            if (n) namesToCheck.push(n);
        }
        if (namesToCheck.length > 0) {
            const entries = await similarFoodsForNames(
                foods,
                input.householdId,
                "food",
                namesToCheck,
            );
            if (entries.length > 0) {
                throw new SimilarFoodsError(entries);
            }
        }
    }

    const barcodeHits = new Map<string, FoodResult>();
    for (const line of lines) {
        if (!line.barcode) continue;
        const normalized = normalizeBarcode(line.barcode);
        if (normalized && !barcodeHits.has(normalized)) {
            const hit = await opts.lookup(normalized);
            if (hit == null) {
                throw new RecipeInputError("Unknown barcode.");
            }
            barcodeHits.set(normalized, hit);
        }
    }

    const runTx = opts.transaction ?? ((fn) => fn());
    return runTx(async () => {
        const barcodeResolved: ImportLineResolved[] = [];
        for (const [index, line] of lines.entries()) {
            const { quantity, note } = validated[index]!;
            let food: Food;
            try {
                if (line.foodId) {
                    food = await findFoodById(
                        foods,
                        input.householdId,
                        line.foodId,
                    );
                    if (food.kind !== "food") {
                        throw new RecipeInputError(
                            "That catalog item is a supply.",
                        );
                    }
                } else if (line.barcode) {
                    const normalized = normalizeBarcode(line.barcode);
                    if (!normalized) {
                        throw new RecipeInputError("Enter a valid barcode.");
                    }
                    const hit = barcodeHits.get(normalized);
                    if (!hit) {
                        throw new RecipeInputError("Unknown barcode.");
                    }
                    food = (
                        await findOrCreateFoodByBarcodeFromHit(
                            foods,
                            input.householdId,
                            normalized,
                            hit,
                        )
                    ).food;
                } else {
                    food = await findOrCreateManualFoodForRecipeImport(
                        foods,
                        input.householdId,
                        "food",
                        line.name,
                        // Asked once above for every line; what is left is created.
                        { onSimilar: "create" },
                    );
                }
            } catch (err) {
                wrapFoodsError(err);
            }
            const storedQuantity =
                quantity == null
                    ? null
                    : {
                          amount: quantity.amount,
                          unit: storedFoodUnit(line.unit, food),
                      };
            barcodeResolved.push({
                index,
                line,
                food,
                quantity: storedQuantity,
                note,
            });
        }
        const instructionBody =
            input.instructions !== undefined
                ? parseOptionalText(input.instructions, "Instructions", 20_000)
                : null;
        const recipe = await createRecipe(store, {
            householdId: input.householdId,
            creatorId: input.creatorId,
            name,
            yieldPortions: input.yieldPortions ?? 1,
            instructions: instructionBody,
            sourceUrl: input.sourceUrl,
            tags: input.tags,
            notes: input.notes,
            prepMinutes: input.prepMinutes,
            cookMinutes: input.cookMinutes,
            verification: "unverified",
            draftExpiresAt: draftExpiryFrom(clockNow()),
        });
        const importedAt = nowIso();
        await store.upsertImport({
            recipeId: recipe.id,
            householdId: input.householdId,
            sourceKind: "text",
            sourceUrl: parseSourceUrl(input.sourceUrl),
            sourceText: rawText,
            sourceTextOrigin: "pasted",
            transcript: null,
            credit: null,
            unresolvedLines: [],
            problems: [],
            dismissedMentions: [],
            importedAt,
        });
        const imported: RecipeIngredient[] = [];
        for (const row of barcodeResolved) {
            imported.push(
                await store.insertIngredient({
                    id: newId(),
                    householdId: input.householdId,
                    recipeId: recipe.id,
                    kind: "food",
                    displayName: row.food.name,
                    quantity: row.quantity,
                    foodId: row.food.id,
                    sortOrder: row.index,
                    note: row.note,
                }),
            );
        }
        const catalog = await effectiveFoodsByIds(
            foods,
            input.householdId,
            imported.map((ingredient) => ingredient.foodId),
        );
        const gaps: IngredientGap[] = imported.map((ingredient) => ({
            ingredientId: ingredient.id,
            foodId: ingredient.foodId,
            displayName: ingredient.displayName,
            missing: ingredientGaps(
                ingredient,
                ingredient.foodId ? catalog.get(ingredient.foodId) : undefined,
            ),
        }));
        const checked = await recheckRecipe(
            store,
            input.householdId,
            recipe.id,
        );
        const saved =
            (await store.getRecipe(input.householdId, recipe.id)) ?? recipe;
        return {
            recipe: saved,
            ingredients: imported,
            gaps,
            verification: checked.verification,
            problems: checked.problems,
        };
    });
}

export function recipeDislikeNote(
    ingredientNames: string[],
    dislikes: { displayName: string }[],
    personName: string,
): string | null {
    const hits = dislikes.filter((row) => {
        const needle = row.displayName.toLowerCase();
        return ingredientNames.some((name) =>
            name.toLowerCase().includes(needle),
        );
    });
    if (hits.length === 0) return null;
    return `${personName} dislikes ${hits.map((row) => row.displayName).join(", ")}.`;
}

export function recipeFromRow(row: {
    id: unknown;
    household_id: unknown;
    creator_id: unknown;
    name: unknown;
    yield_portions: unknown;
    instructions?: unknown;
    source_url?: unknown;
    tags?: unknown;
    notes?: unknown;
    prep_minutes?: unknown;
    cook_minutes?: unknown;
    verification?: unknown;
    draft_expires_at?: unknown;
    updated_at?: unknown;
}): Recipe {
    return {
        id: String(row.id),
        householdId: String(row.household_id),
        creatorId: String(row.creator_id),
        name: String(row.name),
        yieldPortions: Number(row.yield_portions),
        instructions:
            row.instructions == null || row.instructions === ""
                ? null
                : String(row.instructions),
        sourceUrl:
            row.source_url == null || row.source_url === ""
                ? null
                : String(row.source_url),
        tags: Array.isArray(row.tags) ? row.tags.map((tag) => String(tag)) : [],
        notes: row.notes == null || row.notes === "" ? null : String(row.notes),
        prepMinutes:
            row.prep_minutes == null || row.prep_minutes === ""
                ? null
                : Number(row.prep_minutes),
        cookMinutes:
            row.cook_minutes == null || row.cook_minutes === ""
                ? null
                : Number(row.cook_minutes),
        verification:
            row.verification === "unverified" ? "unverified" : "verified",
        draftExpiresAt:
            row.draft_expires_at == null || row.draft_expires_at === ""
                ? null
                : new Date(row.draft_expires_at as string).toISOString(),
        updatedAt:
            row.updated_at == null || row.updated_at === ""
                ? clockNow().toISOString()
                : String(row.updated_at),
    };
}

export function recipeToRow(row: Recipe) {
    return {
        id: row.id,
        household_id: row.householdId,
        creator_id: row.creatorId,
        name: row.name,
        yield_portions: row.yieldPortions,
        instructions: row.instructions,
        source_url: row.sourceUrl,
        tags: row.tags,
        notes: row.notes,
        prep_minutes: row.prepMinutes,
        cook_minutes: row.cookMinutes,
        verification: row.verification,
        draft_expires_at: row.draftExpiresAt ?? null,
        updated_at: row.updatedAt,
    };
}

export function recipeIngredientFromRow(row: {
    id: unknown;
    household_id: unknown;
    recipe_id: unknown;
    kind: unknown;
    display_name: unknown;
    amount: unknown;
    unit: unknown;
    sort_order: unknown;
    food_id?: unknown;
    note?: unknown;
}): RecipeIngredient {
    return {
        id: String(row.id),
        householdId: String(row.household_id),
        recipeId: String(row.recipe_id),
        kind: "food",
        displayName: String(row.display_name),
        quantity:
            row.amount == null || row.unit == null || row.unit === ""
                ? null
                : {
                      amount: Number(row.amount),
                      unit: String(row.unit),
                  },
        foodId:
            row.food_id == null || row.food_id === ""
                ? null
                : String(row.food_id),
        sortOrder: Number(row.sort_order) || 0,
        note: row.note == null || row.note === "" ? null : String(row.note),
    };
}

export function recipeIngredientToRow(row: RecipeIngredient) {
    return {
        id: row.id,
        household_id: row.householdId,
        recipe_id: row.recipeId,
        kind: row.kind,
        display_name: row.displayName,
        amount: row.quantity?.amount ?? null,
        unit: row.quantity?.unit ?? null,
        food_id: row.foodId,
        sort_order: row.sortOrder,
        note: row.note,
    };
}

export function recipePortionFromRow(row: {
    recipe_id: unknown;
    household_id: unknown;
    user_id: unknown;
    portion_count: unknown;
}): RecipePortion {
    return {
        recipeId: String(row.recipe_id),
        householdId: String(row.household_id),
        userId: String(row.user_id),
        portionCount: Number(row.portion_count),
    };
}

export function recipePortionToRow(row: RecipePortion) {
    return {
        recipe_id: row.recipeId,
        household_id: row.householdId,
        user_id: row.userId,
        portion_count: row.portionCount,
    };
}
