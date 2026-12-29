import { Hono, type Context } from "hono";
import { deleteCookie, getCookie, setCookie } from "hono/cookie";
import type { ApiProblem, ApiSchemas } from "@foodable/contract";
import {
    renderDashboardPage,
    renderRecipeCompareRoute,
    renderRecipeDetailRoute,
    renderRecipesListPage,
} from "../loaders.js";
import {
    cookRowsOf,
    loadCookPreview,
    recipePageView,
    type RecipeDetailOpts,
} from "../loaders-recipes.js";
import {
    compactFormFields,
    formAmount,
    formOptionalNumber,
    formText,
    manualOnSimilar,
} from "../form.js";
import { requireMember, requireSiteUser, siteMember } from "../middleware.js";
import {
    ApiCallError,
    firstErrorMessage,
    unwrap,
    unwrapEmpty,
    webApi,
} from "../api.js";
import { resolveSiteViewer, viewerMay } from "../middleware.js";
import { rowId, similarFoodsErrorOf } from "../kitchen-api.js";
// Pure: the sheet's words and checks, no store.
import {
    RecipeInputError,
    measuredNote,
    toTasteNote,
} from "../../view/lib/recipes.js";
import {
    VARIANT_ACTIONS,
    type VariantAction,
} from "../../view/lib/recipe-variants.js";
import {
    COOK_SHEET_ID,
    cookPreviewChanges,
    parseExpectedCook,
    renderCookPreviewRegion,
} from "../pages/v2/recipes-page-cook.js";
import { buildDidYouMeanModal } from "../components/did-you-mean.js";
import { cookSheetToastFlash } from "../components/toast-flash.js";
import { redirectWithToast, requestSecure } from "../components/toast.js";
import { safeReturnPath } from "../usual-products-path.js";
import { truncateToastParam } from "../truncate-toast-param.js";
import {
    decodeGroceryPick,
    GROCERY_PICKS_MAX,
    decodeGroceryOutcome,
    encodeGroceryOutcome,
    groceryOutcomeOf,
    type GroceryPick,
} from "../../view/recipes.js";
import {
    importOutcomeMessage,
    importOutcomeParts,
    importOutcomeShowsPasteStep,
    lineReadOf,
    RECIPE_DRAFT_REFUSAL,
    type RecipeImportOutcome,
    type RecipeImportStatus,
    type RecipeProblemCode,
    type RecipeSourceKind,
} from "../../view/lib/recipe-import.js";
import {
    cleanRecipeLink,
    recipeSource,
    validateRecipeLink,
} from "../../view/lib/recipe-link.js";
import { looksLikeSharedRecipeLink } from "../../view/lib/sharing-source.js";
import { parseFilterParam } from "../../view/lib/recipe-filters.js";
import { answerSharedRecipeImport } from "./recipes-shared-import.js";
import { recipesListV2Href } from "../pages/v2/recipes-list.js";
import {
    INGREDIENT_ADD_SHEET_ID,
    ingredientSheetId,
    recipeViewHref,
    resolveSheetId,
} from "../pages/v2/recipes-page-ingredients.js";

export const recipesRoutes = new Hono();

/** The import sheet's error card: the outcome's headline and, if it has one, its reason. */
function importErrorOf(outcome: Parameters<typeof importOutcomeParts>[0]): {
    importError: string;
    importErrorReason?: string;
} {
    const { headline, reason } = importOutcomeParts(outcome);
    return reason
        ? { importError: headline, importErrorReason: reason }
        : { importError: headline };
}

function importOriginPrefill(origin: "shared" | "pasted") {
    return origin === "shared"
        ? ({ importTextOrigin: "shared" as const } as const)
        : {};
}

/** What the api says when the link reader is paused (`recipe-link-reader` off). */
const READER_PAUSED =
    "Recipe link reading is paused. Paste the recipe instead.";

/** The api's import outcome as the import sheet reads it. */
function importOutcomeOf(
    wire: ApiSchemas["ImportOutcomeOut"],
): RecipeImportOutcome {
    return {
        status: wire.status as RecipeImportStatus,
        recipeId: wire.recipe_id ?? null,
        recipeName: wire.recipe_name ?? null,
        verification: wire.verification ?? null,
        problems: wire.problems.map((p) => ({
            code: p.code as RecipeProblemCode,
            message: p.message,
            ingredientId: p.ingredient_id ?? null,
            line: p.line ?? null,
            ...lineReadOf(p),
        })),
        source: wire.source
            ? {
                  kind: wire.source.kind as RecipeSourceKind,
                  url: wire.source.url ?? null,
                  label: wire.source.label,
              }
            : null,
        unresolvedLines: wire.unresolved_lines,
        readerFailure: wire.reader_failure ?? null,
        fromMemory: wire.from_memory,
        rememberedUntil: wire.remembered_until ?? null,
    };
}

/** Import from a link (or its caption) through the api. */
async function importFromUrl(
    c: Context,
    input: {
        url: string;
        text?: string;
        credit?: string;
        textOrigin: "shared" | "pasted";
        retry?: boolean;
        /** What the pause check reads, when it is not `text` (the caption beside a website link). */
        pausedText?: string;
    },
): Promise<{ outcome: RecipeImportOutcome; paused: boolean }> {
    const wire = await unwrap(
        webApi(c).POST("/api/v1/recipes/imports/url", {
            body: {
                url: input.url,
                text: input.text,
                credit: input.credit,
                text_origin: input.textOrigin,
                retry: input.retry === true,
                paused_text: input.pausedText,
            },
        }),
    );
    return {
        outcome: importOutcomeOf(wire),
        paused:
            wire.status === "paste_needed" && wire.message === READER_PAUSED,
    };
}

/**
 * An api refusal as a recipe form answers it: the api's words and the status
 * TS gave (403 for a refusal by role, 400 for the rest). A recipe or line that
 * is gone reads "Unknown recipe." as TS's did. A food that needs its numbers
 * (`needs_macros`, 400) keeps its sentence for the sheet. Signed out, a gate or a failure
 * of the api is the app's (`api-failure.ts`).
 */
export function refusalOf(err: unknown): {
    message: string;
    status: 400 | 403;
} {
    if (err instanceof ApiCallError) {
        // A food that lacks its numbers: the api's sentence, in the sheet.
        if (err.status === 400 && err.code === "needs_macros") {
            return {
                message:
                    err.detail ?? "The food needs its calories and macros.",
                status: 400,
            };
        }
        if (err.status === 404) {
            return { message: err.detail ?? "Unknown recipe.", status: 400 };
        }
        if (err.status === 403) {
            return {
                message: err.detail ?? "You can't do that.",
                status: 403,
            };
        }
        if (err.status === 409 || err.status === 422) {
            return {
                message:
                    err.detail ??
                    firstErrorMessage(err) ??
                    "Could not update the recipe.",
                status: 400,
            };
        }
    }
    throw err;
}

const COOK_FAILED = "Could not cook that. Try again.";

/** A draft refused where only a saved recipe may go (cook, log, list). */
function isDraftRefusal(err: unknown): boolean {
    return (
        err instanceof ApiCallError &&
        (err.status === 409 || err.status === 422) &&
        err.detail === RECIPE_DRAFT_REFUSAL
    );
}

function redirectIfUnverified(
    c: Parameters<typeof redirectWithToast>[0],
    recipeId: string,
    err: unknown,
) {
    if (isDraftRefusal(err)) {
        return redirectWithToast(
            c,
            `/recipes/${recipeId}`,
            "recipes.unverified.blocked",
        );
    }
    return null;
}

async function recipeFormError(
    c: Context,
    recipeId: string,
    err: unknown,
    opts: {
        openModalId?: string;
        servings?: number;
        /** The member whose version the page shows again (a cook that failed). */
        version?: string;
        /** What a refused cook confirm had on its sheet. */
        cookForm?: RecipeDetailOpts["cookForm"];
        /** What a refused log had on its sheet. */
        log?: RecipeDetailOpts["log"];
        /** The days of a refused Add to groceries: the sheet opens on them. */
        logged?: RecipeDetailOpts["logged"];
        /** A refused Save on the importer's landing keeps the leave guard. */
        imported?: boolean;
    } = {},
) {
    const { message, status } = refusalOf(err);
    const page = await renderRecipeDetailRoute(c, recipeId, {
        error: message,
        openModalId: opts.openModalId,
        cookServings: opts.servings,
        cookForm: opts.cookForm,
        log: opts.log,
        logged: opts.logged,
        member: opts.version,
        imported: opts.imported,
    });
    return { html: page.html, status };
}

recipesRoutes.get("/recipes", requireSiteUser, async (c) => {
    const page = await renderRecipesListPage(c, {
        q: c.req.query("q") ?? "",
        filter: c.req.query("filter") ?? "",
    });
    return c.html(page.html, page.status);
});

recipesRoutes.post("/recipes/import", requireMember, async (c) => {
    const body = await c.req.parseBody();
    const pasteStep = formText(body, "import_step") === "paste";
    const textOnly = formText(body, "text_only") === "1";
    const pinOrPageUrl = formText(body, "url");
    const websiteUrl = formText(body, "website_url").trim();
    const text = formText(body, "text");
    const credit = formText(body, "credit");
    const textOrigin =
        formText(body, "text_origin") === "shared" ? "shared" : "pasted";
    const retry = formText(body, "retry") === "1";
    const pinValidated = validateRecipeLink(pinOrPageUrl);
    const cleanedPinUrl = pinValidated.ok
        ? cleanRecipeLink(pinValidated.url)
        : pinOrPageUrl.trim();

    if (pasteStep && websiteUrl !== "") {
        const webValidated = validateRecipeLink(websiteUrl);
        if (!webValidated.ok) {
            const pinKind = pinValidated.ok
                ? recipeSource(pinValidated.url).kind
                : null;
            if (pinKind === "pinterest") {
                const page = await renderRecipesListPage(c, {
                    importUrl: cleanedPinUrl,
                    importPasteStep: true,
                    importPasteText: text,
                    importCredit: credit,
                    importWebsiteError: "That doesn't look like a web link.",
                    importSourceKind: "pinterest",
                    importSourceLabel: "Pinterest",
                    ...importOriginPrefill(textOrigin),
                });
                return c.html(page.html, 422);
            }
        }
    }

    const importUrl = websiteUrl || pinOrPageUrl;

    // A link to a recipe another Foodable shared is that deploy's document,
    // not a recipe website: the household app reads it with the shared-recipe
    // importer while `mcp-share-links` is on. With the flag off, a pasted share
    // link is read as any other URL.
    if (!pasteStep && looksLikeSharedRecipeLink(importUrl)) {
        const viewer = await resolveSiteViewer(c);
        if (viewer?.flags.mcpShareLinks) {
            return answerSharedRecipeImport(c, importUrl, "field");
        }
    }

    if (pasteStep && websiteUrl === "" && text.trim() === "") {
        const pinValidated = validateRecipeLink(pinOrPageUrl);
        const pinKind = pinValidated.ok
            ? recipeSource(pinValidated.url).kind
            : null;
        if (pinKind === "pinterest") {
            const page = await renderRecipesListPage(c, {
                importUrl: cleanedPinUrl,
                importError: "Paste the recipe website link or the recipe.",
                importPasteStep: true,
                importSourceKind: "pinterest",
                importSourceLabel: "Pinterest",
                ...importOriginPrefill(textOrigin),
            });
            return c.html(page.html, 422);
        }
    }

    if (
        pasteStep &&
        textOnly &&
        pinOrPageUrl.trim() === "" &&
        text.trim() !== ""
    ) {
        const outcome = importOutcomeOf(
            await unwrap(
                webApi(c).POST("/api/v1/recipes/imports/text", {
                    body: {
                        text,
                        credit: credit.trim() || undefined,
                        text_origin: textOrigin,
                    },
                }),
            ),
        );
        if (
            outcome.status === "imported" ||
            outcome.status === "unverified_needs_review"
        ) {
            // toast: none — the recipe page shows what came in
            return c.redirect(`/recipes/${outcome.recipeId!}?imported=1`, 303);
        }
        const page = await renderRecipesListPage(c, {
            ...importErrorOf(outcome),
            importPasteStep: true,
            importPasteText: text,
            importTextOnly: true,
            importShowRetry: outcome.fromMemory,
            ...importOriginPrefill(textOrigin),
            importSourceKind: "text",
            importSourceLabel: "Recipe text",
        });
        return c.html(page.html, 422);
    }

    const first = await importFromUrl(c, {
        url: importUrl,
        text: websiteUrl ? undefined : text,
        credit: credit.trim() || undefined,
        textOrigin,
        retry,
        pausedText: text,
    });
    if (first.paused) {
        // The link reader is off and there is no caption to read instead.
        const page = await renderRecipesListPage(c, {
            importUrl: first.outcome.source?.url ?? pinOrPageUrl,
            importError: READER_PAUSED,
            importPasteStep: true,
            importPasteText: text.trim() !== "" ? text : undefined,
            importCredit: credit,
            importSourceKind: first.outcome.source?.kind,
            importSourceLabel: first.outcome.source?.label,
            ...importOriginPrefill(textOrigin),
        });
        return c.html(page.html, 422);
    }
    let outcome = first.outcome;
    const onPinStep =
        pasteStep &&
        websiteUrl !== "" &&
        pinValidated.ok &&
        recipeSource(pinValidated.url).kind === "pinterest";
    if (
        onPinStep &&
        outcome.status !== "imported" &&
        outcome.status !== "unverified_needs_review" &&
        outcome.status !== "duplicate"
    ) {
        // The recipe website could not be read. Fall back to the caption the
        // person pasted on the same step, under the pin's link; otherwise stay
        // on the Pinterest step with their text and creator kept.
        const websiteError = importOutcomeMessage(outcome);
        if (text.trim() !== "") {
            outcome = (
                await importFromUrl(c, {
                    url: cleanedPinUrl,
                    text,
                    credit: credit.trim() || undefined,
                    textOrigin,
                })
            ).outcome;
        }
        if (
            outcome.status !== "imported" &&
            outcome.status !== "unverified_needs_review" &&
            outcome.status !== "duplicate"
        ) {
            const page = await renderRecipesListPage(c, {
                importUrl: cleanedPinUrl,
                importPasteStep: true,
                importPasteText: text,
                importCredit: credit,
                importWebsiteError: websiteError,
                importWebsiteUrl: websiteUrl,
                ...(text.trim() !== "" ? importErrorOf(outcome) : {}),
                importShowRetry: outcome.fromMemory,
                importSourceKind: "pinterest",
                importSourceLabel: "Pinterest",
                ...importOriginPrefill(textOrigin),
            });
            return c.html(page.html, 422);
        }
    }
    if (
        outcome.status === "imported" ||
        outcome.status === "unverified_needs_review"
    ) {
        // toast: none — the recipe page shows what came in
        return c.redirect(`/recipes/${outcome.recipeId!}?imported=1`, 303);
    }
    if (outcome.status === "duplicate") {
        const page = await renderRecipesListPage(c, {
            importUrl: pinOrPageUrl,
            importDuplicateRecipeId: outcome.recipeId ?? undefined,
        });
        return c.html(page.html, 409);
    }
    // Text the person pasted (or shared) is never thrown away: when the link
    // beside it fails (invalid, 404, timeout), stay on a paste step with it.
    if (
        pasteStep &&
        text.trim() !== "" &&
        !importOutcomeShowsPasteStep(outcome.status)
    ) {
        const page = await renderRecipesListPage(c, {
            importUrl: textOnly ? pinOrPageUrl : cleanedPinUrl,
            ...importErrorOf(outcome),
            importPasteStep: true,
            importPasteText: text,
            importCredit: credit,
            importTextOnly: textOnly || !pinValidated.ok,
            importShowRetry: outcome.fromMemory,
            importSourceKind: textOnly ? "text" : outcome.source?.kind,
            importSourceLabel: textOnly ? "Recipe text" : outcome.source?.label,
            ...importOriginPrefill(textOrigin),
        });
        return c.html(page.html, 422);
    }
    const pasteRender = importOutcomeShowsPasteStep(outcome.status);
    const pasteLinkUrl = outcome.source?.url ?? cleanedPinUrl;
    const page = await renderRecipesListPage(c, {
        importUrl: pasteRender ? pasteLinkUrl : pinOrPageUrl,
        ...importErrorOf(outcome),
        importPasteStep: pasteRender,
        importPasteText: pasteRender ? text : undefined,
        importCredit: pasteRender ? credit : undefined,
        importShowRetry: outcome.fromMemory,
        importRetryDisabled: retry,
        importSourceKind: outcome.source?.kind,
        importSourceLabel: outcome.source?.label,
        ...importOriginPrefill(textOrigin),
    });
    return c.html(page.html, 422);
});

/** What the sheet's add did, for the page it goes back to: shown once. */
const GROCERY_OUTCOME_COOKIE = "foodable_grocery_outcome";

recipesRoutes.get("/recipes/:id", requireSiteUser, async (c) => {
    const outcome = getCookie(c, GROCERY_OUTCOME_COOKIE);
    if (outcome !== undefined) {
        deleteCookie(c, GROCERY_OUTCOME_COOKIE, { path: c.req.path });
    }
    const page = await renderRecipeDetailRoute(c, c.req.param("id"), {
        member: c.req.query("member"),
        openCook: c.req.query("cook") === "1",
        // Today's ⋯ Cooked it: the meal the cook started from (`log=0`: it is
        // already logged, so the sheet only cooks).
        cookMeal:
            c.req.query("meal_date") !== undefined
                ? {
                      date: c.req.query("meal_date") ?? "",
                      mealType: c.req.query("meal_type"),
                      logOnly: c.req.query("log") === "0",
                      mealId: uuidOrUndefined(c.req.query("meal_id")),
                  }
                : undefined,
        // The days a Log just wrote: what they still lack is offered on the page.
        logged:
            c.req.query("logged") !== undefined
                ? {
                      from: c.req.query("logged") ?? "",
                      to:
                          c.req.query("logged_through") ??
                          c.req.query("logged") ??
                          "",
                      logKey: cleanKey(c.req.query("log_key")),
                      outcome: decodeGroceryOutcome(outcome),
                  }
                : undefined,
        imported: c.req.query("imported") === "1",
        openIngredient: c.req.query("ingredient"),
        openAdd: c.req.query("add") === "1",
        log: { open: c.req.query("log") === "1" },
    });
    return c.html(page.html, page.status);
});

/** Compare versions: the owner's and admins' page. A member is refused on the recipe. */
recipesRoutes.get("/recipes/:id/compare", requireSiteUser, async (c) => {
    const page = await renderRecipeCompareRoute(c, c.req.param("id"), {
        openFor: c.req.query("make"),
    });
    return c.html(page.html, page.status);
});

/** The most servings the cook sheet takes in one go. */
const COOK_SERVINGS_MAX = 999;

/**
 * The member whose version a cook is for, from the sheet's `version` field or
 * the preview's address. A person who is not in the household names no
 * version, so the base is cooked.
 */
function cookVersionOf(
    page: RecipePage | null,
    raw: string,
): string | undefined {
    const id = raw.trim().toLowerCase();
    if (!page || !UUID_SHAPE.test(id)) return undefined;
    return page.members.members.find((m) => m.user_id.toLowerCase() === id)
        ?.user_id;
}

type RecipePage = NonNullable<ApiSchemas["RecipePageView"]["page"]>;

async function cookPreviewResponse(c: Context, versionRaw: string) {
    const servings = Number(c.req.query("servings") ?? "");
    c.header("Cache-Control", "no-store");
    if (!Number.isFinite(servings) || servings <= 0) {
        return c.html(
            renderCookPreviewRegion(null, "Enter servings greater than zero."),
            400,
        );
    }
    if (servings > COOK_SERVINGS_MAX) {
        return c.html(
            renderCookPreviewRegion(
                null,
                `Keep it to ${COOK_SERVINGS_MAX} servings or fewer.`,
            ),
            400,
        );
    }
    const recipeId = c.req.param("id") ?? "";
    const { page } = await recipePageView(c, recipeId);
    const { preview, error, places } = page
        ? await loadCookPreview(
              cookRowsOf(siteMember(c).householdId, page),
              recipeId,
              servings,
              cookVersionOf(page, versionRaw),
          )
        : { preview: null, error: undefined, places: undefined };
    return c.html(
        renderCookPreviewRegion(preview, error, places),
        preview ? 200 : 400,
    );
}

recipesRoutes.get("/recipes/:id/cook/preview", requireMember, (c) =>
    cookPreviewResponse(c, ""),
);

/** The same preview for one member's version: the sheet's address carries who. */
recipesRoutes.get("/recipes/:id/cook/preview/:version", requireMember, (c) =>
    cookPreviewResponse(c, c.req.param("version") ?? ""),
);

/**
 * The ticked people of a sheet: each `person` field with its `portions_<id>`.
 * A portions box left blank or typed as junk is sent as 0, which the api refuses
 * in words; the web decides nothing about who may be logged or at what.
 */
function peopleOfForm(
    body: Record<string, string | File | (string | File)[]>,
): { memberId: string; portions: number }[] {
    return formTextList(body, "person").map((memberId) => {
        const portions = formAmount(body, `portions_${memberId}`);
        return {
            memberId,
            portions: Number.isFinite(portions) ? portions : 0,
        };
    });
}

/**
 * The cook sheet's two buttons. Cooked it (`log_meals=0`) takes the stock for
 * `servings` portions and logs nothing; Ate it (`log_meals=1`) also logs each
 * ticked person a meal now, under the sheet's meal. The api does both in one
 * transaction, and `submit_key` (one submit of the sheet) claims it, so of two
 * requests carrying the same sheet only one cooks and the other is answered as
 * a repeat. A failed cook leaves neither a logged meal nor a taken ingredient,
 * and a retry from the re-rendered sheet starts clean.
 */
recipesRoutes.post("/recipes/:id/cook/confirm", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    const body = await c.req.parseBody({ all: true });
    const servings = formAmount(body, "servings");
    const ticked = peopleOfForm(body);
    // Legacy, remove after the next release: a sheet loaded before the people rows posts
    // `log_serving=1` and neither people nor `log_meals`; it is Ate it for the
    // person cooking at one portion, as it was.
    const legacyServing =
        formText(body, "log_serving") === "1" &&
        ticked.length === 0 &&
        !("log_meals" in body);
    const logMeals = legacyServing || formText(body, "log_meals") === "1";
    const people = legacyServing
        ? [{ memberId: siteMember(c).userId, portions: 1 }]
        : ticked;
    const mealType = formText(body, "meal_type");
    // The meal Today's Cooked it started from rides in the sheet: only Cooked it
    // names it, as Ate it logs its own meals.
    const mealId = logMeals
        ? undefined
        : uuidOrUndefined(formText(body, "meal_id"));
    const submitKey = formText(body, "submit_key")
        .trim()
        .replace(/[^A-Za-z0-9_-]/g, "")
        .slice(0, 64);
    // The version the sheet cooked, and so the one the page shows again: the
    // person it named, or the base when it named nobody.
    const { page } = await recipePageView(c, recipeId);
    const version = cookVersionOf(page, formText(body, "version"));
    const backTo = `/recipes/${recipeId}?member=${encodeURIComponent(version ?? "base")}`;
    try {
        if (!Number.isFinite(servings) || servings <= 0) {
            throw localRefusal(
                new RecipeInputError("Enter servings greater than zero."),
            );
        }
        if (servings > COOK_SERVINGS_MAX) {
            throw localRefusal(
                new RecipeInputError(
                    `Keep it to ${COOK_SERVINGS_MAX} servings or fewer.`,
                ),
            );
        }
        // What this cook is about to take, to compare with what the sheet
        // showed. A recipe it cannot cook fails in the cook below.
        const { preview } = page
            ? await loadCookPreview(
                  cookRowsOf(siteMember(c).householdId, page),
                  recipeId,
                  servings,
                  version,
              )
            : { preview: null };
        const changedNames = preview
            ? cookPreviewChanges(
                  parseExpectedCook(formText(body, "expected")),
                  preview,
              )
            : [];
        const cooked = await unwrap(
            webApi(c).POST("/api/v1/recipes/recipes/{recipe_id}/cook", {
                params: { path: { recipe_id: rowId(recipeId) } },
                body: {
                    total_portions: servings,
                    deduct_stock: true,
                    version,
                    submit_key: submitKey || undefined,
                    log_meals: logMeals,
                    people: people.map((p) => ({
                        member_id: p.memberId,
                        portions: p.portions,
                    })),
                    meal_type: logMeals ? mealType || undefined : undefined,
                    meal_id: mealId,
                },
            }),
        );
        if (cooked.already_cooked) {
            // toast: none
            return c.redirect(backTo, 303);
        }
        const flash = cookSheetToastFlash({
            shortNames: cooked.shortfalls.map((row) => row.display_name),
            unmeasuredNames: cooked.unmeasured.map((row) => row.display_name),
            changedNames,
        });
        if (flash) {
            return redirectWithToast(c, backTo, flash.key, flash.params);
        }
        // toast: none — the recipe page and Today show what was cooked
        return c.redirect(backTo, 303);
    } catch (err) {
        const blocked = redirectIfUnverified(c, recipeId, err);
        if (blocked) return blocked;
        // The api's own failure has no words for the person: the cook and its
        // meals were rolled back together, so the sheet opens again to retry.
        const failure =
            err instanceof ApiCallError && err.status >= 500
                ? (console.error("cook failed", err),
                  localRefusal(new RecipeInputError(COOK_FAILED)))
                : err;
        const failed = await recipeFormError(c, recipeId, failure, {
            openModalId: COOK_SHEET_ID,
            servings: Number.isFinite(servings) ? servings : undefined,
            cookForm: {
                people,
                mealType: mealType || undefined,
                logOnly: formText(body, "log_only") === "1",
                mealDate: formText(body, "meal_date") || undefined,
                mealId,
            },
            // The base stays the base: a resubmit cooks what was chosen.
            version: version ?? "base",
        });
        return c.html(failed.html, failed.status);
    }
});

/**
 * The Log sheet's Log button: the recipe on `date` (through `through`, blank is
 * the one day) for the ticked people, each an ordinary meal at their own version.
 * The api validates the days, the meal and who may be logged, and `submit_key`
 * makes a double submit write once; a refusal re-renders the page in place with
 * the sheet open and the api's words. On success the page shows what the logged
 * days still lack, with the button that puts it on the grocery list.
 */
recipesRoutes.post("/recipes/:id/log", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    const body = await c.req.parseBody({ all: true });
    const date = formText(body, "date").trim();
    const through = formText(body, "through").trim();
    const mealType = formText(body, "meal_type");
    const people = peopleOfForm(body);
    const submitKey = formText(body, "submit_key")
        .trim()
        .replace(/[^A-Za-z0-9_-]/g, "")
        .slice(0, 64);
    try {
        await unwrap(
            webApi(c).POST("/api/v1/recipes/recipes/{recipe_id}/log", {
                params: { path: { recipe_id: rowId(recipeId) } },
                body: {
                    date,
                    through: through || undefined,
                    meal_type: mealType,
                    people: people.map((p) => ({
                        member_id: p.memberId,
                        portions: p.portions,
                    })),
                    submit_key: submitKey || undefined,
                },
            }),
        );
    } catch (err) {
        const blocked = redirectIfUnverified(c, recipeId, err);
        if (blocked) return blocked;
        const failure =
            err instanceof ApiCallError && err.status >= 500
                ? (console.error("recipe log failed", err),
                  localRefusal(
                      new RecipeInputError("Could not log that. Try again."),
                  ))
                : err;
        const failed = await recipeFormError(c, recipeId, failure, {
            log: {
                open: true,
                date,
                through,
                slot: mealType,
                people,
            },
        });
        return c.html(failed.html, failed.status);
    }
    const days = `logged=${encodeURIComponent(date)}${through ? `&logged_through=${encodeURIComponent(through)}` : ""}${submitKey ? `&log_key=${encodeURIComponent(submitKey)}` : ""}`;
    // toast: none — the page shows the days logged and what they lack
    return c.redirect(`/recipes/${recipeId}?${days}`, 303);
});

/** A key from the address or a form: letters, digits, `_` and `-`, at most 64. */
function cleanKey(raw: string | undefined): string {
    return (raw ?? "")
        .trim()
        .replace(/[^A-Za-z0-9_-]/g, "")
        .slice(0, 64);
}

const ADD_DAY_SHAPE = /^\d{4}-\d{2}-\d{2}$/;

/**
 * Where the Log result is: the recipe's page with the days and the log's key,
 * built here from the form's fields and never from an address in it. Days that
 * are not dates leave the page plain.
 */
function loggedAddress(
    recipeId: string,
    from: string,
    to: string,
    logKey: string,
): string {
    if (!ADD_DAY_SHAPE.test(from) || !ADD_DAY_SHAPE.test(to)) {
        return `/recipes/${recipeId}`;
    }
    const through =
        to !== from ? `&logged_through=${encodeURIComponent(to)}` : "";
    const key = logKey ? `&log_key=${encodeURIComponent(logKey)}` : "";
    return `/recipes/${recipeId}?logged=${encodeURIComponent(from)}${through}${key}`;
}

/**
 * "Add to groceries" on the Log result. A post with a `submit_key` is the
 * sheet's: one `pick` per ticked row, sent to the api with the key, which takes
 * a key once, so the same sheet sent twice adds once and says so. The page
 * comes back with the same days and log key, a fresh sheet and the outcome. A
 * post without a key is an old open page's: the foods it names, as before.
 */
recipesRoutes.post("/recipes/:id/log/add-missing", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    const body = await c.req.parseBody({ all: true });
    const submitKey = cleanKey(formText(body, "submit_key"));
    if (submitKey !== "") return addFromSheet(c, recipeId, body, submitKey);
    const back = `/recipes/${recipeId}`;
    let result: ApiSchemas["PlanMissingAdded"];
    try {
        result = await unwrap(
            webApi(c).POST("/api/v1/recipes/missing-foods/grocery", {
                body: {
                    from: formText(body, "from").trim(),
                    to: formText(body, "to").trim(),
                    food_ids: formTextList(body, "food_ids[]").filter((id) =>
                        UUID_SHAPE.test(id),
                    ),
                },
            }),
        );
    } catch (err) {
        const { message } = refusalOf(err);
        return redirectWithToast(c, back, "missing.notice", { message });
    }
    if (result.added.length === 0 && result.on_list.length > 0) {
        return redirectWithToast(c, back, "fridge.item.already-on-grocery");
    }
    if (result.unknown.length > 0) {
        return redirectWithToast(c, back, "missing.added.unknown", {
            count: result.added.length,
            names: truncateToastParam(
                result.unknown.map((entry) => entry.display_name).join(", "),
            ),
        });
    }
    // toast: none — the ingredients show they are on the list
    return c.redirect(back, 303);
});

/** The sheet's add (see the route above). */
async function addFromSheet(
    c: Context,
    recipeId: string,
    body: Record<string, string | File | (string | File)[]>,
    submitKey: string,
) {
    const from = formText(body, "from").trim();
    const to = formText(body, "to").trim();
    const logKey = cleanKey(formText(body, "log_key"));
    const back = loggedAddress(recipeId, from, to, logKey);
    const raws = [...new Set(formTextList(body, "pick"))];
    if (raws.length === 0) {
        return redirectWithToast(c, back, "missing.sheet.none");
    }
    const picks = raws.map(decodeGroceryPick);
    const ok = picks.filter((pick): pick is GroceryPick => pick !== null);
    if (ok.length !== picks.length || ok.length > GROCERY_PICKS_MAX) {
        // A value the sheet could not have made: refused where the person is.
        const failed = await recipeFormError(
            c,
            recipeId,
            localRefusal(
                new RecipeInputError(
                    "That list is out of date. Open Add to groceries again.",
                ),
            ),
            { logged: { from, to, logKey, open: true } },
        );
        return c.html(failed.html, failed.status);
    }
    let result: ApiSchemas["PlanMissingAdded"];
    try {
        result = await unwrap(
            webApi(c).POST("/api/v1/recipes/missing-foods/grocery", {
                body: {
                    from,
                    to,
                    // An api that does not know `picks` adds only these foods.
                    food_ids: [...new Set(ok.map((pick) => pick.foodId))],
                    recipe_id: recipeId,
                    submit_key: submitKey,
                    picks: ok.map((pick) => ({
                        food_id: pick.foodId,
                        amount: pick.amount,
                        unit: pick.unit,
                        // A row that came ticked adds what is still missing;
                        // one the person ticked adds what it shows.
                        more: !pick.ticked,
                    })),
                },
            }),
        );
    } catch (err) {
        const { message } = refusalOf(err);
        return redirectWithToast(c, back, "missing.notice", { message });
    }
    const outcome = groceryOutcomeOf(result, ok);
    if (outcome) {
        setCookie(c, GROCERY_OUTCOME_COOKIE, encodeGroceryOutcome(outcome), {
            path: `/recipes/${recipeId}`,
            httpOnly: true,
            sameSite: "Lax",
            secure: requestSecure(c),
            maxAge: 60,
        });
    }
    // toast: none — the Logged line says it
    return c.redirect(back, 303);
}

const UUID_SHAPE =
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** An id as a form or address carries it, or nothing when it is not shaped like one. */
function uuidOrUndefined(value: string | undefined): string | undefined {
    return value !== undefined && UUID_SHAPE.test(value) ? value : undefined;
}

/**
 * The star on a recipe card or page. The form says which state to move to
 * (`on`), so a double submit cannot flip it back; the viewer's own favourites
 * are all it ever touches. The way back is built here from the search and
 * filter the list was showing, never from an address in the form.
 */
recipesRoutes.post("/recipes/:id/favourite", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    const body = await c.req.parseBody();
    try {
        await unwrapEmpty(
            webApi(c).PUT("/api/v1/recipes/recipes/{recipe_id}/favourites/me", {
                params: { path: { recipe_id: recipeId } },
                body: { on: formText(body, "on") === "1" },
            }),
        );
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 404) {
            return c.text("Not found", 404);
        }
        // A draft is not in the list yet: Save it first.
        if (isDraftRefusal(err)) return c.text(RECIPE_DRAFT_REFUSAL, 409);
        throw err;
    }
    if (formText(body, "back") === "list") {
        const list = recipesListV2Href({
            q: formText(body, "q"),
            filters: parseFilterParam(formText(body, "filter")),
        });
        // toast: none (the star shows the new state)
        return c.redirect(`${list}#recipe-${recipeId}`, 303);
    }
    // toast: none (the star shows the new state)
    return c.redirect(`/recipes/${recipeId}`, 303);
});

/**
 * An ingredient's Add to grocery list, from its ⋯ on the recipe page: the
 * food goes on the list as `add_grocery_line` with only its `food_id` would
 * (its usual amount and store, folded into an unticked line for the food),
 * and the person stays on the recipe. A draft
 * cannot be put on the list; a food that is not one of the recipe's
 * ingredients is a 404.
 */
recipesRoutes.post(
    "/recipes/:id/ingredients/:foodId/add-to-grocery",
    requireMember,
    async (c) => {
        const recipeId = c.req.param("id");
        const foodId = c.req.param("foodId");
        if (!UUID_SHAPE.test(recipeId) || !UUID_SHAPE.test(foodId)) {
            return c.text("Not found", 404);
        }
        try {
            await unwrap(
                webApi(c).POST(
                    "/api/v1/recipes/recipes/{recipe_id}/foods/{food_id}/grocery",
                    {
                        params: {
                            path: { recipe_id: recipeId, food_id: foodId },
                        },
                    },
                ),
            );
        } catch (err) {
            if (err instanceof ApiCallError && err.status === 404) {
                return c.text("Not found", 404);
            }
            // A draft is not on the list yet: Save it first.
            if (isDraftRefusal(err)) return c.text(RECIPE_DRAFT_REFUSAL, 409);
            const page = await recipeFormError(c, recipeId, err);
            return c.html(page.html, page.status);
        }
        // Back on the view it was posted from (the base, or the viewer's own
        // version).
        const body = await c.req.parseBody();
        // toast: none (the row reads "On the list")
        return c.redirect(recipeViewHref(recipeId, sheetMember(body)), 303);
    },
);

/** The start of a refusal of an edit that would make a saved recipe fail its check. */
const BREAKS_CHECK = "That change would break this saved recipe:";

/**
 * Add the food a warning names to the recipe, with the amount and note its step
 * gave, at once. A food that is no longer flagged (added, dismissed, or on a
 * recipe nobody checks) goes back to the page with a toast saying so.
 */
recipesRoutes.post("/recipes/:id/mentions/add", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    const body = await c.req.parseBody();
    try {
        await unwrap(
            webApi(c).POST(
                "/api/v1/recipes/recipes/{recipe_id}/mention-ingredients",
                {
                    params: { path: { recipe_id: recipeId } },
                    body: { key: formText(body, "key") },
                },
            ),
        );
        // toast: none
        return c.redirect(`/recipes/${recipeId}`, 303);
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 404) {
            return c.text("Not found", 404);
        }
        const { message } = refusalOf(err);
        // A saved recipe that the line would break: answer in place with
        // what it would break, like every other refused edit.
        if (message.startsWith(BREAKS_CHECK)) {
            const page = await recipeFormError(c, recipeId, err);
            return c.html(page.html, page.status);
        }
        return redirectWithToast(
            c,
            `/recipes/${recipeId}`,
            "recipes.mention.error",
            { message: truncateToastParam(message) },
        );
    }
});

/** Stop warning about a food on this recipe. It never touches the ingredients. */
recipesRoutes.post(
    "/recipes/:id/mentions/dismiss",
    requireMember,
    async (c) => {
        const recipeId = c.req.param("id");
        if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
        const body = await c.req.parseBody();
        try {
            await unwrapEmpty(
                webApi(c).POST(
                    "/api/v1/recipes/recipes/{recipe_id}/mention-dismissals",
                    {
                        params: { path: { recipe_id: recipeId } },
                        body: { key: formText(body, "key") },
                    },
                ),
            );
        } catch (err) {
            if (err instanceof ApiCallError && err.status === 404) {
                return c.text("Not found", 404);
            }
            const { message } = refusalOf(err);
            return redirectWithToast(
                c,
                `/recipes/${recipeId}`,
                "recipes.mention.error",
                { message: truncateToastParam(message) },
            );
        }
        // toast: none (the card is gone)
        return c.redirect(`/recipes/${recipeId}`, 303);
    },
);

/**
 * A sheet's amount: blank or 0 is "to taste" (no amount), a figure above zero
 * is the amount, anything else is refused.
 */
function sheetAmount(body: Record<string, string | File>): number | null {
    const raw = formText(body, "amount").trim();
    if (raw === "") return null;
    const amount = Number(raw);
    if (!Number.isFinite(amount) || amount < 0) {
        throw new RecipeInputError("Enter an amount of 0 or more.");
    }
    return amount === 0 ? null : amount;
}

/**
 * The food a sheet names, as the api takes it: the one picked from the similar
 * foods (`food_id`, through `rowId`), else the typed name with whether a new
 * food may be made. Null when it names none.
 */
function sheetFood(
    body: Record<string, string | File>,
):
    | { food_id: string; new_food: false }
    | { name: string; new_food: boolean }
    | null {
    const foodId = formText(body, "food_id").trim();
    if (foodId) return { food_id: rowId(foodId), new_food: false };
    const name = formText(body, "food_name").trim();
    return name ? { name, new_food: manualOnSimilar(body) === "create" } : null;
}

/** The name typed, to keep as an alias of the food picked (the similar-foods question's "remember"). */
function rememberAliasOf(
    body: Record<string, string | File>,
): string | undefined {
    if (formText(body, "remember_alias") !== "1") return undefined;
    return formText(body, "alias_name") || undefined;
}

/** What a sheet posted, kept to show again and to post again after a similar-foods question. */
function sheetFields(
    body: Record<string, string | File>,
): Record<string, string> {
    return compactFormFields({
        amount: formText(body, "amount").trim() || undefined,
        unit: formText(body, "unit") || undefined,
        note: formText(body, "note") || undefined,
        food_name: formText(body, "food_name").trim() || undefined,
        line: formText(body, "line") || undefined,
        member: sheetMember(body),
    });
}

/**
 * The member view a sheet was opened from (`base`, or a member's id), posted
 * back with it: the redirect and a refused write's page return to that view,
 * not to the viewer's own version. Anything else is no view.
 */
function sheetMember(body: Record<string, string | File>): string | undefined {
    const member = formText(body, "member").trim();
    return /^[A-Za-z0-9_-]{1,64}$/.test(member) ? member : undefined;
}

/** A recipe or line that is gone: the sheet's form answers 404. */
function isGoneRefusal(err: unknown): boolean {
    return (
        err instanceof ApiCallError &&
        (err.status === 404 ||
            (err.status === 422 &&
                (err.detail === "Unknown recipe." ||
                    err.detail === "Unknown ingredient.")))
    );
}

/**
 * A refused ingredient write answers in place: the recipe page again, on the
 * view it was posted from, with the sheet that was posted open on load, holding
 * the refusal (or the similar-foods question) and what was typed.
 */
async function ingredientSheetAnswer(
    c: Context,
    recipeId: string,
    sheetId: string,
    action: string,
    err: unknown,
    body: Record<string, string | File>,
) {
    const typed = sheetFields(body);
    const member = sheetMember(body);
    const similar = similarFoodsErrorOf(err);
    if (similar) {
        const didYouMean = buildDidYouMeanModal(
            similar,
            typed,
            sheetId,
            action,
        );
        if (didYouMean) {
            const page = await renderRecipeDetailRoute(c, recipeId, {
                edit: { open: sheetId, typed, didYouMean },
                member,
            });
            return c.html(page.html, page.status === 200 ? 409 : page.status);
        }
    }
    if (isGoneRefusal(err)) return c.text("Not found", 404);
    // The sheet's own checks (an amount, a name) are TS's words still.
    const { message, status } =
        err instanceof RecipeInputError
            ? { message: err.message, status: 400 as const }
            : refusalOf(err);
    const page = await renderRecipeDetailRoute(c, recipeId, {
        edit: { open: sheetId, error: message, typed },
        member,
    });
    return c.html(page.html, page.status === 200 ? status : page.status);
}

/**
 * An ingredient sheet's Save: amount, unit, note and, when the name differs,
 * the food (`update_recipe_ingredient` and a swap). On a saved recipe an edit
 * that would make it fail the check is refused with what it would break, and
 * the sheet reopens with that.
 */
recipesRoutes.post(
    "/recipes/:id/ingredients/:ingredientId",
    requireMember,
    async (c) => {
        const recipeId = c.req.param("id");
        const ingredientId = c.req.param("ingredientId");
        if (!UUID_SHAPE.test(recipeId) || !UUID_SHAPE.test(ingredientId)) {
            return c.text("Not found", 404);
        }
        const body = await c.req.parseBody();
        try {
            const amount = sheetAmount(body);
            const note = formText(body, "note").trim();
            const food = sheetFood(body);
            await unwrap(
                webApi(c).PATCH(
                    "/api/v1/recipes/recipes/{recipe_id}/ingredients/{ingredient_id}",
                    {
                        params: {
                            path: {
                                recipe_id: recipeId,
                                ingredient_id: ingredientId,
                            },
                        },
                        body: {
                            amount,
                            unit: formText(body, "unit"),
                            // "0 is to taste" (the sheet says so): the person's
                            // note stays and says it, so the check accepts the
                            // line; an amount again takes the added "to taste"
                            // back off.
                            note:
                                amount === null
                                    ? toTasteNote(note)
                                    : measuredNote(note),
                            ...(food === null
                                ? { new_food: false }
                                : "food_id" in food
                                  ? { food_id: food.food_id, new_food: false }
                                  : {
                                        food_name: food.name,
                                        new_food: food.new_food,
                                    }),
                            remember_alias: rememberAliasOf(body),
                        },
                    },
                ),
            );
        } catch (err) {
            return ingredientSheetAnswer(
                c,
                recipeId,
                ingredientSheetId(ingredientId),
                `/recipes/${recipeId}/ingredients/${ingredientId}`,
                err,
                body,
            );
        }
        // toast: none (the row shows the new words)
        return c.redirect(recipeViewHref(recipeId, sheetMember(body)), 303);
    },
);

/**
 * Remove ingredient, from its sheet's ⋯ (`remove_recipe_ingredient`). A saved
 * recipe that would fail the check without it keeps the line and says why; a
 * line already gone is the same answer as a removal.
 */
recipesRoutes.post(
    "/recipes/:id/ingredients/:ingredientId/remove",
    requireMember,
    async (c) => {
        const recipeId = c.req.param("id");
        const ingredientId = c.req.param("ingredientId");
        if (!UUID_SHAPE.test(recipeId) || !UUID_SHAPE.test(ingredientId)) {
            return c.text("Not found", 404);
        }
        const body = await c.req.parseBody();
        try {
            await unwrapEmpty(
                webApi(c).DELETE(
                    "/api/v1/recipes/recipes/{recipe_id}/ingredients/{ingredient_id}",
                    {
                        params: {
                            path: {
                                recipe_id: recipeId,
                                ingredient_id: ingredientId,
                            },
                        },
                    },
                ),
            );
        } catch (err) {
            if (
                err instanceof ApiCallError &&
                err.detail === "Unknown ingredient."
            ) {
                // toast: none (it is already gone)
                return c.redirect(
                    recipeViewHref(recipeId, sheetMember(body)),
                    303,
                );
            }
            return ingredientSheetAnswer(
                c,
                recipeId,
                ingredientSheetId(ingredientId),
                `/recipes/${recipeId}/ingredients/${ingredientId}`,
                err,
                body,
            );
        }
        // toast: none (the row is gone)
        return c.redirect(recipeViewHref(recipeId, sheetMember(body)), 303);
    },
);

/**
 * Add ingredient: a catalog food by id (picked from the similar foods) or by
 * the name typed, with an amount and unit (`add_recipe_ingredient`). A name
 * that looks like a food already in the catalog asks which one first, and
 * writes nothing.
 */
recipesRoutes.post("/recipes/:id/ingredients", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    const body = await c.req.parseBody();
    try {
        const food = sheetFood(body);
        if (!food) throw new RecipeInputError("Enter a food name.");
        await unwrap(
            webApi(c).POST("/api/v1/recipes/recipes/{recipe_id}/ingredients", {
                params: { path: { recipe_id: recipeId } },
                body: {
                    ...("food_id" in food
                        ? { food_id: food.food_id, new_food: false }
                        : { name: food.name, new_food: food.new_food }),
                    amount: sheetAmount(body),
                    unit: formText(body, "unit") || undefined,
                    remember_alias: rememberAliasOf(body),
                },
            }),
        );
    } catch (err) {
        return ingredientSheetAnswer(
            c,
            recipeId,
            INGREDIENT_ADD_SHEET_ID,
            `/recipes/${recipeId}/ingredients`,
            err,
            body,
        );
    }
    // toast: none (the row is on the list)
    return c.redirect(recipeViewHref(recipeId, sheetMember(body)), 303);
});

/**
 * An import line that still needs a food (one the api could not read, or one
 * it read but found no food for) becomes an ingredient: it is added as the food
 * named, then the line is cleared and the check run again
 * (`resolveLineAsIngredient`). A refusal keeps the line, and Drop stays.
 */
recipesRoutes.post(
    "/recipes/:id/unresolved/resolve",
    requireMember,
    async (c) => {
        const recipeId = c.req.param("id");
        if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
        const body = await c.req.parseBody();
        const line = formText(body, "line").trim();
        try {
            const food = sheetFood(body);
            if (!food) throw new RecipeInputError("Enter a food name.");
            await unwrap(
                webApi(c).POST(
                    "/api/v1/recipes/recipes/{recipe_id}/unresolved-lines/resolve",
                    {
                        params: { path: { recipe_id: recipeId } },
                        body: {
                            line,
                            ...("food_id" in food
                                ? { food_id: food.food_id, new_food: false }
                                : { name: food.name, new_food: food.new_food }),
                            amount: sheetAmount(body),
                            unit: formText(body, "unit") || undefined,
                            remember_alias: rememberAliasOf(body),
                        },
                    },
                ),
            );
        } catch (err) {
            // The page numbers the lines the check names: the non-blank ones.
            const page = await recipePageView(c, recipeId);
            const lines = (
                page.page?.recipes.imports.find(
                    (row) => row.recipe_id === recipeId,
                )?.unresolved_lines ?? []
            )
                .map((l) => l.trim())
                .filter(Boolean);
            const index = lines.indexOf(line);
            if (
                index < 0 &&
                err instanceof ApiCallError &&
                err.detail === "That line is already handled."
            ) {
                // toast: none (the page shows what is left)
                return c.redirect(
                    recipeViewHref(recipeId, sheetMember(body)),
                    303,
                );
            }
            return ingredientSheetAnswer(
                c,
                recipeId,
                index >= 0 ? resolveSheetId(index) : INGREDIENT_ADD_SHEET_ID,
                `/recipes/${recipeId}/unresolved/resolve`,
                err,
                body,
            );
        }
        // toast: none (the ingredient is on the list)
        return c.redirect(recipeViewHref(recipeId, sheetMember(body)), 303);
    },
);

/** Drop an unreadable line: the check stops asking about it. */
recipesRoutes.post("/recipes/:id/unresolved/drop", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    const body = await c.req.parseBody();
    try {
        await unwrapEmpty(
            webApi(c).POST(
                "/api/v1/recipes/recipes/{recipe_id}/unresolved-lines/drop",
                {
                    params: { path: { recipe_id: recipeId } },
                    body: { line: formText(body, "line") },
                },
            ),
        );
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 404) {
            return c.text("Not found", 404);
        }
        const page = await recipeFormError(c, recipeId, err, {
            version: sheetMember(body),
        });
        return c.html(page.html, page.status);
    }
    // toast: none (the line is gone)
    return c.redirect(recipeViewHref(recipeId, sheetMember(body)), 303);
});

/**
 * Every value of a repeated form field as numbers; junk stays NaN for the
 * caller to refuse. A blank value is not a number (`Number("")` is 0), so it is
 * dropped.
 */
function formNumberList(
    body: Record<string, string | File | (string | File)[]>,
    key: string,
): number[] {
    const value = body[key];
    const all = Array.isArray(value)
        ? value
        : value === undefined
          ? []
          : [value];
    return all
        .filter(
            (item): item is string =>
                typeof item === "string" && item.trim() !== "",
        )
        .map((item) => Number(item));
}

/** Every non-blank value of a repeated form field. */
function formTextList(
    body: Record<string, string | File | (string | File)[]>,
    key: string,
): string[] {
    const value = body[key];
    const all = Array.isArray(value)
        ? value
        : value === undefined
          ? []
          : [value];
    return all
        .filter(
            (item): item is string =>
                typeof item === "string" && item.trim() !== "",
        )
        .map((item) => item.trim());
}

/**
 * A form figure as the api takes it. JSON has no NaN: a figure that is not a
 * number goes as 0, which every check it reaches (an amount) refuses with the
 * words TS gave the bad figure.
 */
function apiFigure(value: number | undefined): number | undefined {
    if (value === undefined) return undefined;
    return Number.isFinite(value) ? value : 0;
}

/**
 * Change the signed-in person's own version of a recipe, one ingredient at a
 * time (`action`: remove, amount, food or add). It is always their own: the
 * form names no person. The base recipe is not touched. A change that does not
 * check re-renders the recipe page with the reason.
 */
recipesRoutes.post("/recipes/:id/variant", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    const body = await c.req.parseBody();
    const action = formText(body, "action");
    try {
        if (!(VARIANT_ACTIONS as readonly string[]).includes(action)) {
            throw new RecipeInputError(
                `Pick what to change: ${VARIANT_ACTIONS.join(", ")}.`,
            );
        }
        const ingredientId = formText(body, "ingredient_id");
        const foodId = formText(body, "food_id");
        await unwrap(
            webApi(c).POST(
                "/api/v1/recipes/recipes/{recipe_id}/variants/me/changes",
                {
                    params: { path: { recipe_id: recipeId } },
                    body: {
                        action: action as VariantAction,
                        ingredient_id: ingredientId
                            ? rowId(ingredientId)
                            : undefined,
                        amount: apiFigure(formOptionalNumber(body, "amount")),
                        unit: formText(body, "unit") || undefined,
                        food_id: foodId ? rowId(foodId) : undefined,
                    },
                },
            ),
        );
    } catch (err) {
        const page = await recipeFormError(
            c,
            recipeId,
            err instanceof RecipeInputError ? localRefusal(err) : err,
        );
        return c.html(page.html, page.status);
    }
    // toast: none — the page reloads on the recipe, now with the change saved
    return c.redirect(`/recipes/${recipeId}`, 303);
});

/**
 * Take back the signed-in person's own changes to a recipe: all of them, or
 * one ingredient's (`ingredient_id`). Another person's version is never
 * reached from here.
 */
recipesRoutes.post("/recipes/:id/variant/clear", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    const body = await c.req.parseBody();
    try {
        await unwrap(
            webApi(c).DELETE(
                "/api/v1/recipes/recipes/{recipe_id}/variants/me",
                {
                    params: {
                        path: { recipe_id: recipeId },
                        // Left out clears the whole version; present but blank is
                        // an ingredient that names nothing, which is refused, as
                        // it is over MCP.
                        query:
                            "ingredient_id" in body
                                ? {
                                      ingredient_id: formText(
                                          body,
                                          "ingredient_id",
                                      ),
                                  }
                                : {},
                    },
                },
            ),
        );
    } catch (err) {
        const page = await recipeFormError(c, recipeId, err);
        return c.html(page.html, page.status);
    }
    // toast: none — the page reloads on the recipe, the changes taken back
    return c.redirect(`/recipes/${recipeId}`, 303);
});

/**
 * A refusal the web makes itself, before the api is asked (a form's own
 * shape), as an api refusal would read: 422 with TS's words.
 */
function localRefusal(err: RecipeInputError): ApiCallError {
    return new ApiCallError(422, {
        type: "about:blank",
        title: "Invalid input",
        status: 422,
        code: "invalid_input",
        detail: err.message,
    } as ApiProblem);
}

/** Admin and owner only: a member is refused before anything is read or written. */
const ALIGN_REFUSAL = "Only the household owner or an admin can do that.";

/** The align refusal for this viewer, or null (`household.align_recipe_versions`). */
async function alignRefusal(c: Context): Promise<ApiCallError | null> {
    const viewer = await resolveSiteViewer(c);
    if (viewer && viewerMay(viewer, "household.align_recipe_versions")) {
        return null;
    }
    return new ApiCallError(403, {
        type: "about:blank",
        title: "Forbidden",
        status: 403,
        code: "forbidden",
        detail: ALIGN_REFUSAL,
    } as ApiProblem);
}

/**
 * Where an align or reset came from: the Compare versions page says so with
 * `back=compare`, and the answer lands there. A field, never an address.
 */
function fromComparePage(body: Parameters<typeof formText>[0]): boolean {
    return formText(body, "back") === "compare";
}

/** A refusal shown in place on the Compare versions page. */
async function compareFormError(c: Context, recipeId: string, err: unknown) {
    const { message, status } = refusalOf(err);
    const page = await renderRecipeCompareRoute(c, recipeId, {
        error: message,
    });
    return {
        html: page.html,
        status: (page.status === 200 ? status : page.status) as 400 | 403 | 404,
    };
}

/** A line's amount as TS's compare read gave it. */
function lineQuantityOf(
    q: ApiSchemas["QuantityOut"] | null | undefined,
): { amount: number; unit: string } | null {
    return q ? { amount: q.amount, unit: q.unit } : null;
}

/** One difference as TS's compare read gave it (its keys per kind). */
function differenceOf(d: ApiSchemas["VersionDifferenceOut"]) {
    const head = {
        kind: d.kind,
        ref: d.ref,
        rowKey: d.row_key,
        ingredientId: d.ingredient_id ?? null,
        displayName: d.display_name,
    };
    switch (d.kind) {
        case "removed":
            return { ...head, base: lineQuantityOf(d.base) };
        case "amount":
            return {
                ...head,
                base: lineQuantityOf(d.base),
                version: lineQuantityOf(d.version),
            };
        case "swapped":
            return {
                ...head,
                foodId: d.food_id ?? null,
                foodName: d.food_name ?? "",
                base: lineQuantityOf(d.base),
                version: lineQuantityOf(d.version),
            };
        default:
            return {
                ...head,
                foodId: d.food_id ?? null,
                version: lineQuantityOf(d.version),
            };
    }
}

/**
 * The compare view as data for the admin's screen: the base lines, each
 * member's differences from them (with the `ref` that names a change to
 * align) and who uses the base. JSON, no page: the screen reads it.
 */
recipesRoutes.get("/recipes/:id/versions", requireMember, async (c) => {
    const refusal = await alignRefusal(c);
    if (refusal) return c.json({ error: refusal.detail }, 403);
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) {
        return c.json({ error: "Not found" }, 404);
    }
    let compare: ApiSchemas["VersionsCompareOut"];
    try {
        compare = await unwrap(
            webApi(c).GET("/api/v1/recipes/recipes/{recipe_id}/versions", {
                params: { path: { recipe_id: recipeId } },
            }),
        );
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 404) {
            return c.json({ error: "Not found" }, 404);
        }
        if (err instanceof ApiCallError && err.status === 403) {
            return c.json({ error: err.detail ?? ALIGN_REFUSAL }, 403);
        }
        throw err;
    }
    return c.json({
        recipeId: compare.recipe_id,
        base: compare.base.map((row) => ({
            ingredientId: row.id,
            displayName: row.display_name,
            foodId: row.food_id ?? null,
            quantity: lineQuantityOf(row.quantity),
        })),
        versions: compare.versions.map((v) => ({
            userId: v.user_id,
            overrideCount: v.override_count,
            differences: v.differences.map(differenceOf),
            displayName: v.display_name,
        })),
        usingBase: compare.using_base.map((u) => ({
            userId: u.user_id,
            displayName: u.display_name,
        })),
    });
});

/**
 * Push one person's change to one ingredient into the base recipe, for
 * everyone (`user_id`, `ingredient_id`: the base ingredient, or the id of an
 * added line, as the compare read names it) and `row_key`, the `rowKey` the
 * compare read gave that change: when the person has saved it again since, it
 * is a 400 and nothing changes. The base edit and the clean-up
 * of the rows it makes redundant are one transaction. A change that no longer
 * exists, or would break the recipe's check, is a 400 and changes nothing.
 */
recipesRoutes.post("/recipes/:id/versions/align", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    const body = await c.req.parseBody();
    try {
        const refusal = await alignRefusal(c);
        if (refusal) throw refusal;
        const who = formText(body, "user_id");
        if (!UUID_SHAPE.test(who)) {
            throw localRefusal(
                new RecipeInputError("Pick whose change to use."),
            );
        }
        await unwrap(
            webApi(c).POST(
                "/api/v1/recipes/recipes/{recipe_id}/versions/align",
                {
                    params: { path: { recipe_id: recipeId } },
                    body: {
                        user_id: who,
                        ref: formText(body, "ingredient_id"),
                        row_key: formText(body, "row_key"),
                    },
                },
            ),
        );
    } catch (err) {
        if (fromComparePage(body)) {
            const page = await compareFormError(c, recipeId, err);
            return c.html(page.html, page.status);
        }
        const page = await recipeFormError(c, recipeId, err);
        return c.html(page.html, page.status);
    }
    if (fromComparePage(body)) {
        // Back on Compare versions, that person's sheet open again when more
        // of their changes remain.
        // toast: none
        return c.redirect(
            `/recipes/${recipeId}/compare?make=${encodeURIComponent(formText(body, "user_id"))}`,
            303,
        );
    }
    // toast: none — the page reloads on the recipe, the base now changed
    return c.redirect(`/recipes/${recipeId}`, 303);
});

/**
 * Reset one person's version of a recipe to the base (`user_id`). It asks
 * first: without `confirm=1` nothing changes and the answer says what would
 * go (`confirmRequired`, the row count and the differences), which the screen
 * shows as the confirm in place, with `rowKeys` naming the rows it showed.
 * The confirm posts those back as `row_keys`, and exactly those rows go, and
 * no one else's: when the person's rows are no longer the ones shown (one
 * added or saved again since), nothing goes and the answer is a 400.
 */
recipesRoutes.post("/recipes/:id/versions/reset", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    const body = await c.req.parseBody({ all: true });
    // Without confirm the answer is JSON, errors included; the confirmed
    // form post answers with the recipe page, as the other forms do.
    const confirmed = formText(body, "confirm") === "1";
    if (!UUID_SHAPE.test(recipeId)) {
        return confirmed
            ? c.text("Not found", 404)
            : c.json({ error: "Not found" }, 404);
    }
    const who = formText(body, "user_id");
    try {
        const refusal = await alignRefusal(c);
        if (refusal) throw refusal;
        if (!UUID_SHAPE.test(who)) {
            throw localRefusal(
                new RecipeInputError("Pick whose version to reset."),
            );
        }
        const path = { recipe_id: recipeId, user_id: who };
        if (!confirmed) {
            const preview = await unwrap(
                webApi(c).GET(
                    "/api/v1/recipes/recipes/{recipe_id}/versions/{user_id}/reset",
                    { params: { path } },
                ),
            );
            return c.json({
                confirmRequired: true,
                recipeId,
                userId: preview.user_id,
                overrideCount: preview.override_count,
                rowKeys: preview.row_keys,
                differences: preview.differences.map(differenceOf),
            });
        }
        // The rows the admin was shown, handed back by the confirm.
        const rowKeys = [body["row_keys"] ?? []]
            .flat()
            .filter((key): key is string => typeof key === "string");
        await unwrap(
            webApi(c).POST(
                "/api/v1/recipes/recipes/{recipe_id}/versions/{user_id}/reset",
                { params: { path }, body: { row_keys: rowKeys } },
            ),
        );
    } catch (err) {
        if (!confirmed) {
            const { message, status } = refusalOf(err);
            return c.json({ error: message }, status);
        }
        if (fromComparePage(body)) {
            const page = await compareFormError(c, recipeId, err);
            return c.html(page.html, page.status);
        }
        const page = await recipeFormError(c, recipeId, err);
        return c.html(page.html, page.status);
    }
    if (fromComparePage(body)) {
        // toast: none — back on Compare versions
        return c.redirect(`/recipes/${recipeId}/compare`, 303);
    }
    // toast: none — the page reloads on the recipe, the person back on the base
    return c.redirect(`/recipes/${recipeId}`, 303);
});

/**
 * Save: the one way an imported draft becomes a recipe. It runs the check;
 * when it passes the draft is saved and the page reloads (303), otherwise the
 * recipe page answers in place (422) with what is left to fix. Saving a
 * recipe that is already saved changes nothing.
 */
recipesRoutes.post("/recipes/:id/save", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    // The importer's landing carries its marker through a refused Save.
    const imported = formText(await c.req.parseBody(), "imported") === "1";
    try {
        const result = await unwrap(
            webApi(c).POST("/api/v1/recipes/recipes/{recipe_id}/save", {
                params: { path: { recipe_id: recipeId } },
            }),
        );
        if (!result.saved) {
            const page = await renderRecipeDetailRoute(c, recipeId, {
                imported,
                // The draft card lists what is left; the banner only says so.
                error: "Not saved yet. Fix what is listed below, then save it again.",
            });
            return c.html(page.html, 422);
        }
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 404) {
            return c.text("Not found", 404);
        }
        const page = await recipeFormError(c, recipeId, err, { imported });
        return c.html(page.html, page.status);
    }
    // toast: none — the page reloads as a saved recipe
    return c.redirect(`/recipes/${recipeId}`, 303);
});

/**
 * Discard draft: deletes the recipe only while it is still a draft
 * (`deleteDraftRecipe`), with the permission `discard_recipe_draft` uses:
 * whoever imported it, or the owner. A draft saved since the page was drawn
 * is kept and the page answers in place (409); nobody is notified, since a
 * draft is only its importer's.
 */
recipesRoutes.post("/recipes/:id/discard", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    if (!UUID_SHAPE.test(recipeId)) return c.text("Not found", 404);
    try {
        await unwrapEmpty(
            webApi(c).DELETE("/api/v1/recipes/recipes/{recipe_id}/draft", {
                params: { path: { recipe_id: recipeId } },
            }),
        );
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 404) {
            return c.text("Not found", 404);
        }
        const page = await recipeFormError(c, recipeId, err);
        return c.html(page.html, page.status === 403 ? 403 : 409);
    }
    // toast: none
    return c.redirect("/recipes", 303);
});

recipesRoutes.post("/recipes/:id/delete", requireMember, async (c) => {
    const recipeId = c.req.param("id");
    const body = await c.req.parseBody();
    const from = formText(body, "from");
    // Settings paths are not generic back targets; the Saved page is the one
    // place besides Recipes that deletes a recipe.
    const returnTo =
        from === "/settings/saved"
            ? "/settings/saved"
            : safeReturnPath(from, "/recipes");
    try {
        await unwrapEmpty(
            webApi(c).DELETE("/api/v1/recipes/recipes/{recipe_id}", {
                params: { path: { recipe_id: rowId(recipeId) } },
            }),
        );
    } catch (err) {
        // A recipe already gone is deleted: the same answer as a delete.
        if (!(err instanceof ApiCallError && err.status === 404)) {
            const page = await recipeFormError(c, recipeId, err, {
                openModalId: `recipe-delete-${recipeId}`,
            });
            return c.html(page.html, page.status);
        }
    }
    // toast: none
    return c.redirect(returnTo, 303);
});
