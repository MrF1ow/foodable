import {
    formatMissingNutrientList,
    noticeSentence,
} from "../../copy/notices.js";
import type { Notice, NoticeCode, NoticeRelated } from "./notices.js";
import { NOTICE_SEVERITY } from "./notices.js";
import { type EffectiveFood, type Food } from "./foods.js";
import { isNotMeasuredNote } from "./not-measured.js";
import {
    missingNutritionScaleGap,
    nutritionScaleAmount,
} from "./food-quantity.js";
import { alreadyHaveTag, type LinkedNeed } from "./linking.js";
import {
    type RecipeImport,
    type RecipeProblem,
    type RecipeVerification,
} from "./recipe-import.js";
import { isRecipeDraft } from "./recipe-import.js";
import { variantFor, type VariantReads } from "./recipe-variants.js";

export type { RecipeVerification, RecipeImport, RecipeProblem };
export {
    isRecipeDraft,
    RECIPE_DRAFT_REFUSAL,
    RecipeUnverifiedError,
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

/** The recipes reads the pure functions here make: the web answers them from the api's rows (`view/recipes.ts`), never from a database. */
export type RecipeReads = {
    /** The household's saved recipes, by name. Drafts are left out. */
    listRecipes(householdId: string): Promise<Recipe[]>;
    /** The household's drafts (unsaved imports), by name. */
    listDraftRecipes(householdId: string): Promise<Recipe[]>;
    /** Any recipe of the household, a draft included. */
    getRecipe(householdId: string, id: string): Promise<Recipe | null>;
    listIngredients(
        householdId: string,
        recipeId: string,
    ): Promise<RecipeIngredient[]>;
    listIngredientsForHousehold(
        householdId: string,
    ): Promise<RecipeIngredient[]>;
    getPortion(
        householdId: string,
        recipeId: string,
        userId: string,
    ): Promise<RecipePortion | null>;
    getImport(
        householdId: string,
        recipeId: string,
    ): Promise<RecipeImport | null>;
    listImports(householdId: string): Promise<RecipeImport[]>;
    /** The ids of the recipes this member has starred, oldest star first. */
    listFavourites(householdId: string, userId: string): Promise<string[]>;
};
export class RecipeInputError extends Error {
    readonly code = "recipe_input" as const;

    constructor(message: string) {
        super(message);
        this.name = "RecipeInputError";
    }
}
function roundAmount(amount: number): number {
    return Math.round(amount * 10) / 10;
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
    // One gap per reason: a food with no numbers at all is already a gap of
    // no nutrition, which a weight line of it would only say again.
    const alreadyGap =
        gramsGap != null && gaps.some((gap) => gap.reason === gramsGap.reason);
    if (gramsGap && !alreadyGap) {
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
export async function listRecipes(
    store: RecipeReads,
    householdId: string,
): Promise<Recipe[]> {
    return store.listRecipes(householdId);
}
async function requireRecipe(
    store: RecipeReads,
    householdId: string,
    recipeId: string,
): Promise<Recipe> {
    const recipe = await store.getRecipe(householdId, recipeId);
    if (!recipe) throw new RecipeInputError("Unknown recipe.");
    return recipe;
}
export async function getRecipeView(
    store: RecipeReads,
    householdId: string,
    recipeId: string,
    userId: string,
    /** When given, the viewer's own version of the recipe is shown. */
    variants?: VariantReads,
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
