import { now as clockNow } from "./clock.js";
import { newId } from "./ids.js";
import {
    IMPORT_MESSAGES,
    type ImportMessage,
    type ImportMessageKey,
} from "../copy/recipe-import.js";
import { TOASTS } from "../copy/toasts.js";
import type { FetchFailure } from "../fetch-safe.js";
import type { SafeFetcher } from "../fetch-safe.js";
import {
    findOrCreateManualFoodForRecipeImport,
    FoodsInputError,
    type FoodsStore,
} from "./foods.js";
import { storedFoodUnit } from "./food-quantity.js";
import { parseIngredientLines } from "./ingredient-lines.js";
import {
    cleanRecipeLink,
    recipeSource,
    validateRecipeLink,
} from "./recipe-link.js";
import {
    deadLinkHash,
    normalizeMemoryHost,
    type DeadLinkRow,
    type DeadLinkStatus,
    type FetchMemoryStore,
    type HostRefusalRow,
    type RefusalStatus,
} from "./fetch-memory.js";
import { readRecipeJsonLd } from "./recipe-jsonld.js";
import { parseRecipeText } from "./recipe-text.js";
import {
    readerFailureSentence,
    readerNoRecipeSentence,
} from "../copy/social-readers.js";
import {
    readFacebook,
    readTikTok,
    type ReaderFailure,
    type SocialReaderId,
    type SocialReaderStatusStore,
} from "./social-readers.js";
export { NOT_MEASURED_PHRASES, isNotMeasuredNote } from "./not-measured.js";
import { isNotMeasuredNote } from "./not-measured.js";
import type { Recipe, RecipeIngredient, RecipesStore } from "./recipes.js";
import { createRecipe, RecipeInputError, recipeSteps } from "./recipes.js";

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

export type RecipeProblem = {
    code: RecipeProblemCode;
    message: string;
    ingredientId: string | null;
    line: string | null;
};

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

/** How long an imported recipe stays a draft before the sweep deletes it. */
export const RECIPE_DRAFT_DAYS = 7;

/** When a draft imported at `now` expires. */
export function draftExpiryFrom(now: Date): string {
    return new Date(
        now.getTime() + RECIPE_DRAFT_DAYS * 24 * 60 * 60 * 1000,
    ).toISOString();
}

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
        for (const line of importRow.unresolvedLines) {
            const trimmed = line.trim();
            if (!trimmed) continue;
            problems.push({
                code: "unresolved_lines",
                message: `"${trimmed}" couldn't be read as an ingredient.`,
                ingredientId: null,
                line: trimmed,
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

/**
 * Mark import lines the parser couldn't read as handled (the person added
 * them as ingredients, or they aren't needed), then run the check again.
 * Only the given lines are removed; every other unresolved line stays, so
 * the check keeps asking about them.
 */
export async function resolveUnresolvedLines(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
    lines: string[],
): Promise<{
    verified: boolean;
    problems: RecipeProblem[];
    verification: RecipeVerification;
    removed: number;
}> {
    return store.withRecipeLock(householdId, recipeId, async () => {
        const importRow = await store.getImport(householdId, recipeId);
        let removed = 0;
        if (importRow) {
            const done = new Set(
                lines.map((line) => line.trim()).filter(Boolean),
            );
            const remaining = importRow.unresolvedLines.filter(
                (line) => !done.has(line.trim()),
            );
            removed = importRow.unresolvedLines.length - remaining.length;
            if (removed > 0) {
                await store.upsertImport({
                    ...importRow,
                    unresolvedLines: remaining,
                });
            }
        }
        const checked = await recheckRecipe(store, householdId, recipeId);
        return { ...checked, removed };
    });
}

/**
 * Runs the check and records the problems it found. It never writes whether
 * the recipe is a draft: only Save (`saveRecipeDraft`) promotes one, and an
 * edit that would break a saved recipe is refused before it is written
 * (`assertEditKeepsCheck`). It holds the recipe's edit lock, so what it
 * records is what the recipe is.
 */
export async function recheckRecipe(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
): Promise<{
    verified: boolean;
    problems: RecipeProblem[];
    verification: RecipeVerification;
}> {
    return store.withRecipeLock(householdId, recipeId, async () => {
        const recipe = await store.getRecipe(householdId, recipeId);
        if (!recipe) {
            throw new RecipeInputError("Unknown recipe.");
        }
        const ingredients = await store.listIngredients(householdId, recipeId);
        const importRow = await store.getImport(householdId, recipeId);
        const result = verifyRecipe(recipe, ingredients, importRow);
        // A recipe with no import row was made by a person and has nowhere to
        // keep problems; the check still reports what it found.
        if (importRow) {
            await store.recordProblems(householdId, recipeId, result.problems);
        }
        return { ...result, verification: recipe.verification };
    });
}

export type SaveRecipeResult = {
    /** True when the recipe is saved now (or already was). */
    saved: boolean;
    /** True when it was saved before this call: nothing changed. */
    alreadySaved: boolean;
    /** What is left to fix when the check refused the save. */
    problems: RecipeProblem[];
    recipe: Recipe;
};

/**
 * Save: the one way a draft becomes a recipe. It runs the check; when it
 * passes the recipe is verified and its expiry cleared, otherwise nothing
 * changes but the recorded problems, which come back. A recipe that is
 * already saved is a no-op success. The check and the promotion run under the
 * recipe's edit lock, so no edit lands between them; a recipe that is gone
 * (discarded or swept) is "Unknown recipe."
 */
export async function saveRecipeDraft(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
): Promise<SaveRecipeResult> {
    return store.withRecipeLock(householdId, recipeId, async () => {
        const recipe = await store.getRecipe(householdId, recipeId);
        if (!recipe) throw new RecipeInputError("Unknown recipe.");
        if (!isRecipeDraft(recipe)) {
            return { saved: true, alreadySaved: true, problems: [], recipe };
        }
        const ingredients = await store.listIngredients(householdId, recipeId);
        const importRow = await store.getImport(householdId, recipeId);
        const { problems } = verifyRecipe(recipe, ingredients, importRow);
        if (problems.length > 0) {
            if (importRow) {
                await store.recordProblems(householdId, recipeId, problems);
            }
            return { saved: false, alreadySaved: false, problems, recipe };
        }
        if (!(await store.promoteDraft(householdId, recipeId))) {
            throw new RecipeInputError("Unknown recipe.");
        }
        if (importRow) await store.recordProblems(householdId, recipeId, []);
        const saved = (await store.getRecipe(householdId, recipeId)) ?? {
            ...recipe,
            verification: "verified" as const,
            draftExpiresAt: null,
        };
        return {
            saved: true,
            alreadySaved: false,
            problems: [],
            recipe: saved,
        };
    });
}

/** Refuses a draft (`RecipeUnverifiedError`); a saved recipe passes. */
export async function assertRecipeVerified(
    store: RecipesStore,
    householdId: string,
    recipeId: string,
): Promise<void> {
    const recipe = await store.getRecipe(householdId, recipeId);
    if (!recipe || !isRecipeDraft(recipe)) return;
    throw new RecipeUnverifiedError(recipe.name);
}

export function recipeImportFromRow(row: {
    recipe_id: unknown;
    household_id: unknown;
    source_kind: unknown;
    source_url?: unknown;
    source_text?: unknown;
    source_text_origin?: unknown;
    transcript?: unknown;
    credit?: unknown;
    unresolved_lines?: unknown;
    problems?: unknown;
    dismissed_mentions?: unknown;
    imported_at: unknown;
}): RecipeImport {
    return {
        recipeId: String(row.recipe_id),
        householdId: String(row.household_id),
        sourceKind: String(row.source_kind) as RecipeSourceKind,
        sourceUrl:
            row.source_url == null || row.source_url === ""
                ? null
                : String(row.source_url),
        sourceText:
            row.source_text == null || row.source_text === ""
                ? null
                : String(row.source_text),
        sourceTextOrigin:
            row.source_text_origin == null || row.source_text_origin === ""
                ? null
                : (String(row.source_text_origin) as RecipeTextOrigin),
        transcript:
            row.transcript == null || row.transcript === ""
                ? null
                : String(row.transcript),
        credit:
            row.credit == null || row.credit === "" ? null : String(row.credit),
        unresolvedLines: parseStringArray(row.unresolved_lines),
        problems: parseProblems(row.problems),
        dismissedMentions: parseStringArray(row.dismissed_mentions),
        importedAt: String(row.imported_at),
    };
}

export function recipeImportToRow(row: RecipeImport) {
    return {
        recipe_id: row.recipeId,
        household_id: row.householdId,
        source_kind: row.sourceKind,
        source_url: row.sourceUrl,
        source_text: row.sourceText,
        source_text_origin: row.sourceTextOrigin,
        transcript: row.transcript,
        credit: row.credit,
        unresolved_lines: row.unresolvedLines,
        problems: row.problems,
        dismissed_mentions: row.dismissedMentions,
        imported_at: row.importedAt,
    };
}

function parseStringArray(value: unknown): string[] {
    if (!Array.isArray(value)) return [];
    return value.map((item) => String(item));
}

function parseProblems(value: unknown): RecipeProblem[] {
    if (!Array.isArray(value)) return [];
    const out: RecipeProblem[] = [];
    for (const item of value) {
        if (!item || typeof item !== "object") continue;
        const row = item as Record<string, unknown>;
        if (typeof row.code !== "string" || typeof row.message !== "string") {
            continue;
        }
        out.push({
            code: row.code as RecipeProblemCode,
            message: row.message,
            ingredientId:
                row.ingredientId == null && row.ingredient_id == null
                    ? null
                    : String(row.ingredientId ?? row.ingredient_id),
            line: row.line == null || row.line === "" ? null : String(row.line),
        });
    }
    return out;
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

export function outcomeFromFetchFailure(
    reason: FetchFailure,
): RecipeImportStatus {
    switch (reason) {
        case "robots_disallowed":
            return "robots_disallowed";
        case "site_refused":
            return "site_refused";
        case "not_found":
            return "not_found";
        case "timeout":
        case "network_error":
            return "timeout";
        case "invalid_link":
        case "blocked_address":
        case "host_not_allowed":
            return "invalid_link";
        case "too_large":
        case "bad_content_type":
            return "no_recipe_on_page";
        case "http_error":
        case "too_many_redirects":
            return "site_refused";
    }
}

function emptyOutcome(
    status: RecipeImportStatus,
    partial: Partial<RecipeImportOutcome> = {},
): RecipeImportOutcome {
    return {
        status,
        recipeId: null,
        recipeName: null,
        verification: null,
        draftExpiresAt: null,
        problems: [],
        source: null,
        unresolvedLines: [],
        readerFailure: null,
        fromMemory: false,
        rememberedUntil: null,
        ...partial,
    };
}

async function safeFetchMemory<T>(
    label: string,
    fn: () => Promise<T>,
): Promise<void> {
    try {
        await fn();
    } catch (err) {
        console.error(
            `[fetch-memory] ${label}:`,
            err instanceof Error ? err.message : String(err),
        );
    }
}

function sourceFromInfo(
    info: ReturnType<typeof recipeSource>,
    url: string | null,
): RecipeImportOutcome["source"] {
    return { kind: info.kind, url, label: info.label };
}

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

export function importRecipeFromUrlAnalyticsOutcome(
    status: RecipeImportStatus | undefined,
): { success: true } | { success: false; errorCategory: "recipe_import" } {
    const ok =
        status === "imported" ||
        status === "unverified_needs_review" ||
        status === "duplicate" ||
        status === "paste_needed" ||
        status === "no_recipe_in_text";
    return ok
        ? { success: true }
        : { success: false, errorCategory: "recipe_import" };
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

const SOCIAL_KINDS = new Set<RecipeSourceKind>([
    "instagram",
    "facebook",
    "threads",
    "tiktok",
    "pinterest",
    "youtube",
]);

function isSocialSource(kind: RecipeSourceKind): boolean {
    return SOCIAL_KINDS.has(kind);
}

/**
 * A stored source link as a safe web URL, or null. Only http(s) ever comes
 * back, so a saved `javascript:` or `data:` link can never become an href;
 * a bare `example.com/soup` (allowed by the recipe editor) reads as https.
 */
export function safeSourceUrl(raw: string | null | undefined): URL | null {
    const text = raw?.trim();
    if (!text) return null;
    // Any other scheme (javascript:, data:, mailto:) is refused outright;
    // "host:port/…" is still a bare link.
    if (
        !/^[a-z][a-z0-9+.-]*:\/\//i.test(text) &&
        /^[a-z][a-z0-9+.-]*:(?!\d)/i.test(text)
    ) {
        return null;
    }
    const candidates = /^[a-z][a-z0-9+.-]*:\/\//i.test(text)
        ? [text]
        : [text, `https://${text}`];
    for (const candidate of candidates) {
        try {
            const url = new URL(candidate);
            if (url.protocol === "https:" || url.protocol === "http:") {
                return url.hostname ? url : null;
            }
        } catch {
            // try the next form
        }
    }
    return null;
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

function normalizeImportText(text: string | null | undefined): string | null {
    const trimmed = text?.trim() ?? "";
    if (!trimmed) return null;
    return clip(trimmed, IMPORT_LIMITS.sourceText);
}

function normalizeImportCredit(
    credit: string | null | undefined,
): string | null {
    const trimmed = credit?.trim() ?? "";
    if (!trimmed) return null;
    return clip(trimmed, IMPORT_LIMITS.credit);
}

async function saveImportedRecipe(
    deps: {
        recipes: RecipesStore;
        foods: FoodsStore;
        transaction?: <T>(fn: () => Promise<T>) => Promise<T>;
    },
    input: { householdId: string; creatorId: string },
    prepared: ReturnType<typeof prepareImportedRecipe>,
    meta: {
        sourceKind: RecipeSourceKind;
        sourceUrl: string | null;
        sourceText: string | null;
        sourceTextOrigin: RecipeTextOrigin | null;
        transcript: string | null;
        credit: string | null;
    },
    sourceForOutcome: RecipeImportOutcome["source"],
): Promise<RecipeImportOutcome> {
    const parsed = prepared.parsed;
    const runTx = deps.transaction ?? ((fn) => fn());

    try {
        return await runTx(async () => {
            const resolved: {
                item: (typeof parsed.items)[number];
                food: Awaited<
                    ReturnType<typeof findOrCreateManualFoodForRecipeImport>
                >;
            }[] = [];

            for (const item of parsed.items) {
                const food = await findOrCreateManualFoodForRecipeImport(
                    deps.foods,
                    input.householdId,
                    "food",
                    item.name,
                );
                resolved.push({ item, food });
            }

            const recipe = await createRecipe(deps.recipes, {
                householdId: input.householdId,
                creatorId: input.creatorId,
                name: prepared.name,
                yieldPortions: prepared.yieldPortions,
                instructions: prepared.instructions,
                sourceUrl: meta.sourceUrl,
                prepMinutes: prepared.prepMinutes,
                cookMinutes: prepared.cookMinutes,
                verification: "unverified",
                draftExpiresAt: draftExpiryFrom(clockNow()),
            });

            const importedAt = clockNow().toISOString();
            await deps.recipes.upsertImport({
                recipeId: recipe.id,
                householdId: input.householdId,
                sourceKind: meta.sourceKind,
                sourceUrl: meta.sourceUrl,
                sourceText: meta.sourceText,
                sourceTextOrigin: meta.sourceTextOrigin,
                transcript: meta.transcript,
                credit: meta.credit,
                unresolvedLines: parsed.unresolved,
                problems: [],
                dismissedMentions: [],
                importedAt,
            });

            for (const [index, row] of resolved.entries()) {
                const storedQuantity =
                    row.item.quantity == null
                        ? null
                        : {
                              amount: row.item.quantity.amount,
                              unit: storedFoodUnit(
                                  row.item.quantity.unit,
                                  row.food,
                              ),
                          };
                await deps.recipes.insertIngredient({
                    id: newId(),
                    householdId: input.householdId,
                    recipeId: recipe.id,
                    kind: "food",
                    displayName: row.food.name,
                    quantity: storedQuantity,
                    foodId: row.food.id,
                    sortOrder: index,
                    note: row.item.note,
                });
            }

            const checked = await recheckRecipe(
                deps.recipes,
                input.householdId,
                recipe.id,
            );

            const status: RecipeImportStatus = checked.verified
                ? "imported"
                : "unverified_needs_review";

            return emptyOutcome(status, {
                recipeId: recipe.id,
                recipeName: recipe.name,
                verification: checked.verification,
                draftExpiresAt: recipe.draftExpiresAt ?? null,
                problems: checked.problems,
                source: sourceForOutcome,
                unresolvedLines: parsed.unresolved,
            });
        });
    } catch (err) {
        if (err instanceof RecipeInputError || err instanceof FoodsInputError) {
            return emptyOutcome("no_recipe_on_page", {
                source: sourceForOutcome,
            });
        }
        throw err;
    }
}

function parseCaptionForImport(
    sourceText: string,
    transcript: string | null,
    fallbackName: string,
) {
    let parsed = parseRecipeText(sourceText, { fallbackName });
    if (!parsed.hasRecipe && transcript?.trim()) {
        parsed = parseRecipeText(transcript, { fallbackName });
    }
    return parsed;
}

async function importFromParsedCaption(
    deps: {
        recipes: RecipesStore;
        foods: FoodsStore;
        fetcher: SafeFetcher;
        transaction?: <T>(fn: () => Promise<T>) => Promise<T>;
    },
    input: {
        householdId: string;
        creatorId: string;
        cleaned: string;
        sourceInfo: ReturnType<typeof recipeSource>;
        sourceText: string;
        sourceTextOrigin: RecipeTextOrigin;
        transcript?: string | null;
        credit: string | null;
    },
): Promise<RecipeImportOutcome> {
    const fallbackName = `${input.sourceInfo.label} recipe`;
    const parsedCaption = parseCaptionForImport(
        input.sourceText,
        input.transcript ?? null,
        fallbackName,
    );
    if (!parsedCaption.hasRecipe) {
        return emptyOutcome("no_recipe_in_text", {
            source: sourceFromInfo(input.sourceInfo, input.cleaned),
        });
    }

    const prepared = prepareImportedRecipe({
        name: parsedCaption.name,
        fallbackName,
        yieldPortions: parsedCaption.yieldPortions,
        steps: parsedCaption.steps,
        prepMinutes: null,
        cookMinutes: null,
        parsed: {
            items: parsedCaption.ingredients,
            unresolved: parsedCaption.unresolved,
        },
    });

    return saveImportedRecipe(
        deps,
        {
            householdId: input.householdId,
            creatorId: input.creatorId,
        },
        prepared,
        {
            sourceKind: input.sourceInfo.kind,
            sourceUrl: input.cleaned,
            sourceText: input.sourceText,
            sourceTextOrigin: input.sourceTextOrigin,
            transcript: input.transcript ?? null,
            credit: input.credit,
        },
        sourceFromInfo(input.sourceInfo, input.cleaned),
    );
}

const READER_BY_KIND: Partial<Record<RecipeSourceKind, SocialReaderId>> = {
    tiktok: "tiktok",
    facebook: "facebook",
};

async function trySocialReader(
    deps: {
        recipes: RecipesStore;
        foods: FoodsStore;
        fetcher: SafeFetcher;
        transaction?: <T>(fn: () => Promise<T>) => Promise<T>;
        readers: { tiktok: boolean; facebook: boolean };
        readerStatus?: SocialReaderStatusStore;
        now?: () => Date;
    },
    input: {
        householdId: string;
        creatorId: string;
        cleaned: string;
        sourceInfo: ReturnType<typeof recipeSource>;
        credit: string | null;
    },
): Promise<
    | { kind: "imported"; outcome: RecipeImportOutcome }
    | { kind: "paste"; readerFailure: string | null }
> {
    const readerId = READER_BY_KIND[input.sourceInfo.kind];
    if (!readerId || !deps.readers[readerId]) {
        return { kind: "paste", readerFailure: null };
    }

    const read =
        readerId === "tiktok"
            ? () => readTikTok(deps.fetcher, input.cleaned)
            : () => readFacebook(deps.fetcher, input.cleaned);
    const result = await read();
    const now = deps.now?.() ?? clockNow();

    if (!result.ok) {
        await deps.readerStatus?.recordFailure(
            input.householdId,
            readerId,
            now,
            result.reason,
        );
        return {
            kind: "paste",
            readerFailure: readerFailureSentence(readerId, result.reason),
        };
    }

    const caption = result.text.trim();
    const transcript = result.transcript?.trim() ?? null;
    if (!caption && !transcript) {
        const reason: ReaderFailure = "empty";
        await deps.readerStatus?.recordFailure(
            input.householdId,
            readerId,
            now,
            reason,
        );
        return {
            kind: "paste",
            readerFailure: readerFailureSentence(readerId, reason),
        };
    }

    await deps.readerStatus?.recordSuccess(input.householdId, readerId, now);

    // The read worked. If neither the caption nor the subtitles hold a
    // recipe, saving an empty unverified recipe helps nobody: offer the paste
    // step instead (the recipe is usually in the photos).
    if (!parseCaptionForImport(caption, transcript, "recipe").hasRecipe) {
        return {
            kind: "paste",
            readerFailure: readerNoRecipeSentence(readerId),
        };
    }

    const outcome = await importFromParsedCaption(deps, {
        householdId: input.householdId,
        creatorId: input.creatorId,
        cleaned: input.cleaned,
        sourceInfo: input.sourceInfo,
        sourceText: caption || transcript || "",
        sourceTextOrigin: "read",
        transcript,
        credit: input.credit,
    });
    return { kind: "imported", outcome };
}

export async function importRecipeFromUrl(
    deps: {
        recipes: RecipesStore;
        foods: FoodsStore;
        fetcher: SafeFetcher;
        transaction?: <T>(fn: () => Promise<T>) => Promise<T>;
        pasteOnlySites?: readonly string[];
        readers?: { tiktok: boolean; facebook: boolean };
        readerStatus?: SocialReaderStatusStore;
        memory?: FetchMemoryStore;
        now?: () => Date;
    },
    input: {
        householdId: string;
        creatorId: string;
        url: string;
        text?: string | null;
        credit?: string | null;
        textOrigin?: RecipeTextOrigin;
        retry?: boolean;
    },
): Promise<RecipeImportOutcome> {
    const validated = validateRecipeLink(input.url);
    if (!validated.ok) {
        return emptyOutcome("invalid_link");
    }

    const cleaned = cleanRecipeLink(validated.url);
    const nowDate = deps.now?.() ?? clockNow();
    const rawTrimmed = input.url.trim();
    const duplicate = await deps.recipes.findRecipeBySourceUrl(
        input.householdId,
        [cleaned, rawTrimmed],
    );
    if (duplicate) {
        // A draft's readiness comes from the check, so a duplicate of one
        // carries what is left to fix (a saved recipe has nothing left).
        const draftProblems = isRecipeDraft(duplicate)
            ? verifyRecipe(
                  duplicate,
                  await deps.recipes.listIngredients(
                      input.householdId,
                      duplicate.id,
                  ),
                  await deps.recipes.getImport(input.householdId, duplicate.id),
              ).problems
            : [];
        return emptyOutcome("duplicate", {
            problems: draftProblems,
            recipeId: duplicate.id,
            recipeName: duplicate.name,
            // The recipe already there may be someone's draft.
            verification: duplicate.verification,
            draftExpiresAt: isRecipeDraft(duplicate)
                ? (duplicate.draftExpiresAt ?? null)
                : null,
            // A stored source can be a bare host or any text the editor
            // accepted; never let it throw here.
            source: (() => {
                const url = safeSourceUrl(duplicate.sourceUrl);
                return url ? sourceFromInfo(recipeSource(url), url.href) : null;
            })(),
        });
    }

    const sourceInfo = recipeSource(validated.url);
    const pasteOnlyList = deps.pasteOnlySites ?? [];
    const pasteOnlyHost =
        sourceInfo.pasteOnly ||
        pasteOnlyList.some((entry) => {
            const host = validated.url.hostname.toLowerCase();
            const e = entry.toLowerCase();
            return host === e || host.endsWith(`.${e}`);
        });

    const sourceText = normalizeImportText(input.text);
    const credit = normalizeImportCredit(input.credit);
    const textOrigin: RecipeTextOrigin = input.textOrigin ?? "pasted";
    const sourceOutcome = sourceFromInfo(sourceInfo, cleaned);
    const websiteOnlyImport =
        !isSocialSource(sourceInfo.kind) && !pasteOnlyHost;

    if (sourceText) {
        const deferWebsiteTextForRetry =
            Boolean(input.retry) && websiteOnlyImport;
        if (!deferWebsiteTextForRetry) {
            if (isSocialSource(sourceInfo.kind) || pasteOnlyHost) {
                return importFromParsedCaption(deps, {
                    householdId: input.householdId,
                    creatorId: input.creatorId,
                    cleaned,
                    sourceInfo,
                    sourceText,
                    sourceTextOrigin: textOrigin,
                    credit,
                });
            }

            const parsedCaption = parseRecipeText(sourceText, {
                fallbackName: sourceInfo.label,
            });
            if (!parsedCaption.hasRecipe) {
                return emptyOutcome("no_recipe_in_text", {
                    source: sourceOutcome,
                });
            }
            const preparedFromText = prepareImportedRecipe({
                name: parsedCaption.name,
                fallbackName: sourceInfo.label,
                yieldPortions: parsedCaption.yieldPortions,
                steps: parsedCaption.steps,
                prepMinutes: null,
                cookMinutes: null,
                parsed: {
                    items: parsedCaption.ingredients,
                    unresolved: parsedCaption.unresolved,
                },
            });
            return saveImportedRecipe(
                deps,
                {
                    householdId: input.householdId,
                    creatorId: input.creatorId,
                },
                preparedFromText,
                {
                    sourceKind: "website",
                    sourceUrl: cleaned,
                    sourceText,
                    sourceTextOrigin: textOrigin,
                    transcript: null,
                    credit,
                },
                sourceOutcome,
            );
        }
    }

    if (isSocialSource(sourceInfo.kind) || pasteOnlyHost) {
        const readers = deps.readers ?? { tiktok: false, facebook: false };
        const socialAttempt = await trySocialReader(
            { ...deps, readers },
            {
                householdId: input.householdId,
                creatorId: input.creatorId,
                cleaned,
                sourceInfo,
                credit,
            },
        );
        if (socialAttempt.kind === "imported") {
            return socialAttempt.outcome;
        }
        return emptyOutcome("paste_needed", {
            source: sourceOutcome,
            readerFailure: socialAttempt.readerFailure,
        });
    }

    const memory = deps.memory;
    const memoryHost = normalizeMemoryHost(new URL(cleaned).hostname);
    const urlHash = deadLinkHash(cleaned);

    async function importWebsiteFromFetch(): Promise<RecipeImportOutcome> {
        if (memory && !input.retry) {
            let refusal: HostRefusalRow | null | undefined;
            await safeFetchMemory("get refusal", async () => {
                refusal = await memory.getRefusal(
                    input.householdId,
                    memoryHost,
                    nowDate,
                );
            });
            if (refusal) {
                return emptyOutcome("site_refused", {
                    source: sourceFromInfo(sourceInfo, cleaned),
                    fromMemory: true,
                    rememberedUntil: refusal.expiresAt,
                });
            }
            let dead: DeadLinkRow | null | undefined;
            await safeFetchMemory("get dead link", async () => {
                dead = await memory.getDeadLink(
                    input.householdId,
                    urlHash,
                    nowDate,
                );
            });
            if (dead) {
                return emptyOutcome("not_found", {
                    source: sourceFromInfo(sourceInfo, cleaned),
                    fromMemory: true,
                    rememberedUntil: dead.expiresAt,
                });
            }
        }

        const allowed = await deps.fetcher.robotsAllows(cleaned);
        if (!allowed) {
            return emptyOutcome("robots_disallowed", {
                source: sourceFromInfo(sourceInfo, cleaned),
            });
        }

        const fetched = await deps.fetcher.fetchPage(cleaned, {
            accept: ["text/html", "application/xhtml+xml"],
        });
        if (!fetched.ok) {
            const startHost = memoryHost;
            if (memory && fetched.reason === "site_refused") {
                const st = fetched.status;
                if (st === 401 || st === 403 || st === 429) {
                    const finalHost =
                        fetched.host ??
                        normalizeMemoryHost(new URL(cleaned).hostname);
                    await safeFetchMemory("record refusal", async () => {
                        const refusalStatus = st as RefusalStatus;
                        await memory.recordRefusal(
                            input.householdId,
                            finalHost,
                            refusalStatus,
                            nowDate,
                        );
                        if (finalHost !== startHost) {
                            await memory.recordRefusal(
                                input.householdId,
                                startHost,
                                refusalStatus,
                                nowDate,
                            );
                        }
                    });
                }
            }
            if (memory && fetched.reason === "not_found") {
                const st = fetched.status;
                if (st === 404 || st === 410) {
                    await safeFetchMemory("record dead link", async () => {
                        await memory.recordDeadLink(
                            input.householdId,
                            urlHash,
                            cleaned,
                            st as DeadLinkStatus,
                            nowDate,
                        );
                    });
                }
            }
            return emptyOutcome(outcomeFromFetchFailure(fetched.reason), {
                source: sourceFromInfo(sourceInfo, cleaned),
            });
        }

        // A retry that got through shows the redirect host serves us again;
        // forget its refusal too, not just the link's own host.
        if (memory && input.retry) {
            const finalHost = normalizeMemoryHost(
                new URL(fetched.url).hostname,
            );
            if (finalHost !== memoryHost) {
                await safeFetchMemory("clear redirect host", async () => {
                    await memory.clearRefusal(input.householdId, finalHost);
                });
            }
        }

        const jsonld = readRecipeJsonLd(fetched.body);
        if (!jsonld) {
            return emptyOutcome("no_recipe_on_page", {
                source: sourceFromInfo(sourceInfo, cleaned),
            });
        }

        const prepared = prepareImportedRecipe({
            name: jsonld.name,
            fallbackName: sourceInfo.label,
            yieldPortions: jsonld.yieldPortions,
            steps: jsonld.instructions,
            prepMinutes: jsonld.prepMinutes,
            cookMinutes: jsonld.cookMinutes,
            parsed: parseIngredientLines(jsonld.ingredients),
        });

        return saveImportedRecipe(
            deps,
            {
                householdId: input.householdId,
                creatorId: input.creatorId,
            },
            prepared,
            {
                sourceKind: "website",
                sourceUrl: cleaned,
                sourceText: null,
                sourceTextOrigin: null,
                transcript: null,
                credit,
            },
            sourceOutcome,
        );
    }

    if (memory && input.retry) {
        await safeFetchMemory("clear on retry", async () => {
            await memory.clearRefusal(input.householdId, memoryHost);
            await memory.clearDeadLink(input.householdId, urlHash);
        });
    }

    const fetchOutcome = await importWebsiteFromFetch();
    if (
        !sourceText ||
        !input.retry ||
        fetchOutcome.status === "imported" ||
        fetchOutcome.status === "unverified_needs_review" ||
        fetchOutcome.status === "duplicate"
    ) {
        return fetchOutcome;
    }

    const parsedCaption = parseRecipeText(sourceText, {
        fallbackName: sourceInfo.label,
    });
    if (!parsedCaption.hasRecipe) {
        return emptyOutcome("no_recipe_in_text", {
            source: sourceOutcome,
        });
    }
    const preparedFromText = prepareImportedRecipe({
        name: parsedCaption.name,
        fallbackName: sourceInfo.label,
        yieldPortions: parsedCaption.yieldPortions,
        steps: parsedCaption.steps,
        prepMinutes: null,
        cookMinutes: null,
        parsed: {
            items: parsedCaption.ingredients,
            unresolved: parsedCaption.unresolved,
        },
    });
    return saveImportedRecipe(
        deps,
        {
            householdId: input.householdId,
            creatorId: input.creatorId,
        },
        preparedFromText,
        {
            sourceKind: "website",
            sourceUrl: cleaned,
            sourceText,
            sourceTextOrigin: textOrigin,
            transcript: null,
            credit,
        },
        sourceOutcome,
    );
}

export async function importRecipeFromSharedText(
    deps: {
        recipes: RecipesStore;
        foods: FoodsStore;
        fetcher: SafeFetcher;
        transaction?: <T>(fn: () => Promise<T>) => Promise<T>;
    },
    input: {
        householdId: string;
        creatorId: string;
        text: string;
        credit?: string | null;
        textOrigin?: RecipeTextOrigin;
    },
): Promise<RecipeImportOutcome> {
    const sourceText = normalizeImportText(input.text);
    const credit = normalizeImportCredit(input.credit);
    const textOrigin: RecipeTextOrigin = input.textOrigin ?? "shared";
    if (!sourceText) {
        return emptyOutcome("no_recipe_in_text");
    }

    const parsed = parseRecipeText(sourceText, {
        fallbackName: "Shared recipe",
    });
    if (!parsed.hasRecipe) {
        return emptyOutcome("no_recipe_in_text");
    }

    const prepared = prepareImportedRecipe({
        name: parsed.name,
        fallbackName: "Shared recipe",
        yieldPortions: parsed.yieldPortions,
        steps: parsed.steps,
        prepMinutes: null,
        cookMinutes: null,
        parsed: {
            items: parsed.ingredients,
            unresolved: parsed.unresolved,
        },
    });

    return saveImportedRecipe(
        deps,
        {
            householdId: input.householdId,
            creatorId: input.creatorId,
        },
        prepared,
        {
            sourceKind: "text",
            sourceUrl: null,
            sourceText,
            sourceTextOrigin: textOrigin,
            transcript: null,
            credit,
        },
        {
            kind: "text",
            url: null,
            label: "Recipe text",
        },
    );
}

/** Limits shared with the editors, so an imported recipe can always be
 *  edited and saved as it came in. */
export const IMPORT_LIMITS = {
    recipeName: 80,
    foodName: 120,
    note: 500,
    instructions: 20_000,
    sourceText: 20_000,
    credit: 120,
    maxYield: 1000,
    maxMinutes: 10_080,
} as const;

function clip(text: string, max: number): string {
    return text.length <= max ? text : `${text.slice(0, max - 1).trimEnd()}…`;
}

function hasLetterOrDigit(text: string | null | undefined): boolean {
    return /[\p{L}\p{N}]/u.test(text ?? "");
}

function boundedMinutes(value: number | null): number | null {
    if (value == null || !Number.isFinite(value)) return null;
    const minutes = Math.round(value);
    return minutes >= 0 && minutes <= IMPORT_LIMITS.maxMinutes ? minutes : null;
}

/**
 * Clamp what a page or caption gave us to what the recipe editors and the
 * database accept: a yield of 0 or a billion becomes 1, an absurd duration
 * is dropped, long text is clipped, a line whose name is blank and a line
 * with a non-positive amount go to unresolved instead of creating a food or
 * breaking the amount > 0 check. Pure.
 */
export function prepareImportedRecipe(input: {
    name: string | null;
    fallbackName: string;
    yieldPortions: number | null;
    steps: string[];
    prepMinutes: number | null;
    cookMinutes: number | null;
    parsed: ReturnType<typeof parseIngredientLines>;
}): {
    name: string;
    yieldPortions: number;
    instructions: string | null;
    prepMinutes: number | null;
    cookMinutes: number | null;
    parsed: ReturnType<typeof parseIngredientLines>;
} {
    const rawName = input.name?.trim() ?? "";
    const name = clip(
        hasLetterOrDigit(rawName) ? rawName : input.fallbackName,
        IMPORT_LIMITS.recipeName,
    );
    const yieldRaw = input.yieldPortions;
    const yieldPortions =
        yieldRaw != null &&
        Number.isFinite(yieldRaw) &&
        yieldRaw >= 1 &&
        yieldRaw <= IMPORT_LIMITS.maxYield
            ? Math.round(yieldRaw)
            : 1;
    const joined = input.steps
        .map((step) => step.trim())
        .filter((step) => step.length > 0)
        .join("\n");
    const instructions = joined
        ? clip(joined, IMPORT_LIMITS.instructions)
        : null;
    const unresolved = [...input.parsed.unresolved];
    const items: typeof input.parsed.items = [];
    for (const item of input.parsed.items) {
        const itemName = item.name.trim();
        if (
            !hasLetterOrDigit(itemName) ||
            (item.quantity != null && !(item.quantity.amount > 0))
        ) {
            unresolved.push(item.line);
            continue;
        }
        items.push({
            ...item,
            name: clip(itemName, IMPORT_LIMITS.foodName),
            note:
                item.note == null ? null : clip(item.note, IMPORT_LIMITS.note),
        });
    }
    return {
        name,
        yieldPortions,
        instructions,
        prepMinutes: boundedMinutes(input.prepMinutes),
        cookMinutes: boundedMinutes(input.cookMinutes),
        parsed: { items, unresolved },
    };
}

/**
 * Deletes every draft whose expiry has passed, household by household, each
 * through the store's `deleteDraftRecipe` (which takes the align lock, cleans
 * up dismissals and leaves alone a draft saved since it was listed). Silent:
 * nobody is told, since only the importer had seen it. A delete that fails is
 * logged and the sweep goes on. Returns how many went.
 */
export async function sweepExpiredDrafts(opts: {
    householdIds: string[];
    recipes: Pick<RecipesStore, "listExpiredDrafts" | "deleteDraftRecipe">;
    now: Date;
}): Promise<number> {
    let deleted = 0;
    for (const householdId of opts.householdIds) {
        const expired = await opts.recipes.listExpiredDrafts(
            householdId,
            opts.now,
        );
        for (const recipe of expired) {
            // One draft that cannot be deleted is logged and left for the
            // next run; the rest still go.
            try {
                if (
                    await opts.recipes.deleteDraftRecipe(householdId, recipe.id)
                ) {
                    deleted += 1;
                }
            } catch (err) {
                console.error(
                    "[draft-sweep]",
                    `recipe ${recipe.id}:`,
                    err instanceof Error ? err.message : String(err),
                );
            }
        }
    }
    return deleted;
}

const SWEEP_INTERVAL_MS = 24 * 60 * 60 * 1000;

// Per instance by design: overlap guard; each delete is its own transaction.
let draftSweepRunning = false;

/** The draft sweep: once shortly after boot, then daily. */
export function startDraftSweep(
    loadHouseholdIds: () => Promise<string[]>,
    recipes: Pick<RecipesStore, "listExpiredDrafts" | "deleteDraftRecipe">,
): void {
    const sweep = () => {
        if (draftSweepRunning) return;
        draftSweepRunning = true;
        loadHouseholdIds()
            .then((householdIds) =>
                sweepExpiredDrafts({ householdIds, recipes, now: clockNow() }),
            )
            .catch((err) => {
                console.error(
                    "[draft-sweep]",
                    err instanceof Error ? err.message : String(err),
                );
            })
            .finally(() => {
                draftSweepRunning = false;
            });
    };
    setTimeout(sweep, 60_000).unref?.();
    setInterval(sweep, SWEEP_INTERVAL_MS);
}

// Per instance by design: overlap guard; fetch-memory expiry deletes are safe concurrently in Postgres.
let fetchMemorySweepRunning = false;

/** Daily sweep of expired fetch memory rows (refusals and 404 dead links). */
export function startFetchMemorySweep(memory: FetchMemoryStore): void {
    const sweep = () => {
        if (fetchMemorySweepRunning) return;
        fetchMemorySweepRunning = true;
        const now = clockNow();
        memory
            .sweepExpired(now, 500)
            .catch((err) => {
                console.error(
                    "[fetch-memory] sweep:",
                    err instanceof Error ? err.message : String(err),
                );
            })
            .finally(() => {
                fetchMemorySweepRunning = false;
            });
    };
    // Once shortly after boot (a server that restarts often would otherwise
    // never sweep), then daily. Reads already ignore expired rows.
    setTimeout(sweep, 60_000).unref?.();
    setInterval(sweep, SWEEP_INTERVAL_MS);
}
