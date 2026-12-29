import {
    IMPORT_MESSAGES,
    type ImportMessage,
    type ImportMessageKey,
} from "../../copy/recipe-import.js";
import { TOASTS } from "../../copy/toasts.js";
export { NOT_MEASURED_PHRASES, isNotMeasuredNote } from "./not-measured.js";
import { isNotMeasuredNote } from "./not-measured.js";
import type { Recipe, RecipeIngredient, RecipeReads } from "./recipes.js";
import { recipeSteps } from "./recipes.js";

export type RecipeVerification = "verified" | "unverified";

export type RecipeSourceKind =
    | "website"
    | "instagram"
    | "facebook"
    | "threads"
    | "tiktok"
    | "pinterest"
    | "youtube"
    | "text";

export type RecipeTextOrigin = "pasted" | "shared" | "read";

export type RecipeProblemCode =
    | "no_name"
    | "no_ingredients"
    | "ingredient_no_food"
    | "ingredient_no_amount"
    | "unresolved_lines"
    | "no_instructions";

/**
 * What the api read from an import line the check could not settle. `reason`
 * is `"not_found"` when the line was read but no food in the catalog fits it:
 * `name`, `amount`, `unit` and `note` are then what was read. No `reason` is a
 * line that could not be read (every draft from before the api said which).
 * Tell the two apart by `reason`, never by the message.
 */
export type RecipeLineRead = {
    reason?: "not_found";
    name?: string;
    amount?: number;
    unit?: string;
    note?: string;
};

/** The wire's optional read fields of a problem, kept only where the api set them. */
export function lineReadOf(wire: {
    reason?: "not_found" | null;
    name?: string | null;
    amount?: number | null;
    unit?: string | null;
    note?: string | null;
}): RecipeLineRead {
    return {
        ...(wire.reason ? { reason: wire.reason } : {}),
        ...(wire.name != null ? { name: wire.name } : {}),
        ...(wire.amount != null ? { amount: wire.amount } : {}),
        ...(wire.unit != null ? { unit: wire.unit } : {}),
        ...(wire.note != null ? { note: wire.note } : {}),
    };
}

export type RecipeProblem = {
    code: RecipeProblemCode;
    message: string;
    ingredientId: string | null;
    line: string | null;
} & RecipeLineRead;

export type RecipeImport = {
    recipeId: string;
    householdId: string;
    sourceKind: RecipeSourceKind;
    sourceUrl: string | null;
    sourceText: string | null;
    sourceTextOrigin: RecipeTextOrigin | null;
    transcript: string | null;
    credit: string | null;
    unresolvedLines: string[];
    problems: RecipeProblem[];
    /** Mention warning keys the household chose not to act on. */
    dismissedMentions: string[];
    importedAt: string;
};

/** What planning, cooking, shopping, logging or sharing a draft answers. */
export const RECIPE_DRAFT_REFUSAL = "That recipe is a draft; save it first.";
/**
 * A draft is an imported recipe nobody has saved yet: its verification is
 * still `unverified`. Only Save (`saveRecipeDraft`) makes it a recipe.
 */
export function isRecipeDraft(recipe: Pick<Recipe, "verification">): boolean {
    return recipe.verification === "unverified";
}

/**
 * Refuses a draft where only a saved recipe may go: the plan, a cook, the
 * grocery list, a logged portion, a share link.
 */
export class RecipeUnverifiedError extends Error {
    readonly code = "recipe_unverified" as const;
    readonly recipeName: string;

    constructor(recipeName: string) {
        super(RECIPE_DRAFT_REFUSAL);
        this.name = "RecipeUnverifiedError";
        this.recipeName = recipeName;
    }
}

function ingredientAmountOk(ingredient: RecipeIngredient): boolean {
    if (ingredient.quantity != null) return true;
    return isNotMeasuredNote(ingredient.note);
}

export function verifyRecipe(
    recipe: Recipe,
    ingredients: RecipeIngredient[],
    importRow: RecipeImport | null,
): { verified: boolean; problems: RecipeProblem[] } {
    const problems: RecipeProblem[] = [];

    if (!recipe.name.trim()) {
        problems.push({
            code: "no_name",
            message: "Add a recipe name.",
            ingredientId: null,
            line: null,
        });
    }

    if (ingredients.length === 0) {
        problems.push({
            code: "no_ingredients",
            message: "Add at least one ingredient.",
            ingredientId: null,
            line: null,
        });
    }

    for (const ingredient of ingredients) {
        if (!ingredient.foodId) {
            problems.push({
                code: "ingredient_no_food",
                message: `${ingredient.displayName} is not linked to a food.`,
                ingredientId: ingredient.id,
                line: null,
            });
        }
        if (!ingredientAmountOk(ingredient)) {
            problems.push({
                code: "ingredient_no_amount",
                message: `${ingredient.displayName} has no amount. Add one, or note "to taste".`,
                ingredientId: ingredient.id,
                line: null,
            });
        }
    }

    if (importRow) {
        // What the api kept about each line, in order: two lines with the same
        // words each take their own read.
        const kept = new Map<string, RecipeProblem[]>();
        for (const stored of importRow.problems) {
            if (stored.code !== "unresolved_lines" || stored.line == null) {
                continue;
            }
            const key = stored.line.trim();
            kept.set(key, [...(kept.get(key) ?? []), stored]);
        }
        for (const line of importRow.unresolvedLines) {
            const trimmed = line.trim();
            if (!trimmed) continue;
            const stored = kept.get(trimmed)?.shift();
            const notFound = stored?.reason === "not_found";
            problems.push({
                code: "unresolved_lines",
                message: notFound
                    ? `"${trimmed}" was not found. Pick a food for it, or add one.`
                    : `"${trimmed}" couldn't be read as an ingredient.`,
                ingredientId: null,
                line: trimmed,
                ...(stored && notFound ? lineReadOf(stored) : {}),
            });
        }
    }

    if (recipeSteps(recipe.instructions).length === 0) {
        problems.push({
            code: "no_instructions",
            message: "Add the steps.",
            ingredientId: null,
            line: null,
        });
    }

    return { verified: problems.length === 0, problems };
}
/** Refuses a draft (`RecipeUnverifiedError`); a saved recipe passes. */
export async function assertRecipeVerified(
    store: RecipeReads,
    householdId: string,
    recipeId: string,
): Promise<void> {
    const recipe = await store.getRecipe(householdId, recipeId);
    if (!recipe || !isRecipeDraft(recipe)) return;
    throw new RecipeUnverifiedError(recipe.name);
}
export type RecipeImportStatus =
    | "imported"
    | "unverified_needs_review"
    | "paste_needed"
    | "no_recipe_in_text"
    | "no_recipe_on_page"
    | "robots_disallowed"
    | "site_refused"
    | "not_found"
    | "timeout"
    | "duplicate"
    | "invalid_link";

export type RecipeImportOutcome = {
    status: RecipeImportStatus;
    recipeId: string | null;
    recipeName: string | null;
    verification: RecipeVerification | null;
    /** When the imported draft expires unless it is saved; null otherwise. */
    draftExpiresAt?: string | null;
    problems: RecipeProblem[];
    source: {
        kind: RecipeSourceKind;
        url: string | null;
        label: string;
    } | null;
    unresolvedLines: string[];
    readerFailure: string | null;
    /** True when fetch was skipped or messages come from fetch memory. */
    fromMemory: boolean;
    /** Expiry of the remembered refusal or dead link, or null when permanent (410). */
    rememberedUntil: string | null;
};
export function importReviewCount(problems: RecipeProblem[]): string {
    const ingredientIds = new Set<string>();
    let looseIngredients = 0;
    for (const problem of problems) {
        if (
            problem.code === "ingredient_no_food" ||
            problem.code === "ingredient_no_amount"
        ) {
            if (problem.ingredientId) ingredientIds.add(problem.ingredientId);
            else looseIngredients += 1;
        }
    }
    const ingredientTotal = ingredientIds.size + looseIngredients;
    if (ingredientTotal > 0) {
        return ingredientTotal === 1
            ? "1 ingredient"
            : `${ingredientTotal} ingredients`;
    }
    const lineCount = problems.filter(
        (p) => p.code === "unresolved_lines",
    ).length;
    if (lineCount > 0) {
        return lineCount === 1 ? "1 line" : `${lineCount} lines`;
    }
    if (problems.some((p) => p.code === "no_instructions")) return "the steps";
    if (problems.some((p) => p.code === "no_name")) return "the name";
    if (problems.some((p) => p.code === "no_ingredients")) {
        return "the ingredients";
    }
    const n = problems.length;
    return n === 1 ? "1 problem" : `${n} problems`;
}

function importReviewUsesSingularVerb(countPhrase: string): boolean {
    return (
        countPhrase === "1 ingredient" ||
        countPhrase === "1 line" ||
        countPhrase === "the name" ||
        countPhrase === "1 problem"
    );
}

function fillMessageTemplate(
    template: string,
    params: Record<string, string>,
): string {
    return template.replace(
        /\{([a-z_][a-z0-9_]*)\}/gi,
        (match, name: string) => params[name] ?? match,
    );
}

/**
 * Which message an outcome reads: a key of `IMPORT_MESSAGES`, or `duplicate`,
 * the one outcome whose text is a toast (`recipes.import.duplicate`).
 */
export function importOutcomeMessageKey(
    outcome: RecipeImportOutcome,
): ImportMessageKey | "duplicate" {
    if (outcome.fromMemory && outcome.status === "site_refused") {
        return "site_refused_recent";
    }
    if (outcome.fromMemory && outcome.status === "not_found") {
        return "not_found_recent";
    }
    if (outcome.status === "unverified_needs_review") {
        const count = importReviewCount(outcome.problems);
        return importReviewUsesSingularVerb(count)
            ? "unverified_needs_review_one"
            : "unverified_needs_review";
    }
    if (outcome.status === "paste_needed") {
        if (outcome.readerFailure) {
            return "paste_needed_reader";
        }
        if (outcome.source?.kind === "website") {
            return "paste_needed_site";
        }
    }
    return outcome.status;
}
/**
 * An outcome's text in two parts: the headline, and the reason or next step
 * when it has one. The web import sheet shows them as two lines; the MCP
 * `message` is `importOutcomeMessage`, the same two parts as one sentence.
 */
export function importOutcomeParts(outcome: RecipeImportOutcome): {
    headline: string;
    reason?: string;
} {
    const key = importOutcomeMessageKey(outcome);
    const template: ImportMessage =
        key === "duplicate"
            ? { headline: TOASTS["recipes.import.duplicate"].text }
            : IMPORT_MESSAGES[key];
    const params: Record<string, string> = {};
    if (outcome.recipeName) params.name = outcome.recipeName;
    if (outcome.source?.label) {
        params.site = outcome.source.label;
        params.platform = outcome.source.label;
    }
    if (outcome.status === "unverified_needs_review") {
        params.count = importReviewCount(outcome.problems);
    }
    if (outcome.readerFailure) params.reason = outcome.readerFailure;
    const headline = fillMessageTemplate(template.headline, params);
    const reason = template.reason
        ? fillMessageTemplate(template.reason, params)
        : "";
    return reason ? { headline, reason } : { headline };
}

export function importOutcomeMessage(outcome: RecipeImportOutcome): string {
    const { headline, reason } = importOutcomeParts(outcome);
    return reason ? `${headline} ${reason}` : headline;
}
const PASTE_STEP_STATUSES = new Set<RecipeImportStatus>([
    "paste_needed",
    "no_recipe_in_text",
    "no_recipe_on_page",
    "robots_disallowed",
    "site_refused",
]);

export function importOutcomeShowsPasteStep(
    status: RecipeImportStatus,
): boolean {
    return PASTE_STEP_STATUSES.has(status);
}
