// Import a recipe another Foodable shared: paste its share link or its JSON on
// Recipes. Members only, and only while `mcp-share-links` is on (the route is a
// 404 otherwise), and the household is always the session's. The api reads,
// matches and writes it (`/api/v1/recipes/imports/shared`, the agent tool's
// rules); the web only words the answer.
//
// Success is a 303 to the new recipe with a toast. A refusal re-renders Recipes
// in place (422) with the import panel open, the reason beside the paste box
// and what was pasted still in it. Nothing about the pasted link is logged.

import { Hono, type Context } from "hono";
import { ApiCallError, unwrap, webApi } from "../api.js";
import { gatedRoute } from "../gated.js";
import { formText } from "../form.js";
import { renderRecipesListPage } from "../loaders.js";
import { requireMember } from "../middleware.js";

export const sharedRecipeImportRoutes = new Hono();

/**
 * How much of a refused paste goes back into the box. A share link or a
 * document of a normal recipe fits well inside; a megabyte of something else
 * is not worth sending back to the browser, so the box comes back empty.
 */
export const SHARED_IMPORT_ECHO_LIMIT = 4096;

/**
 * The refusal as the error card shows it. The one the person can act on, a
 * link that no longer resolves, gets the design's headline and reason; every
 * other refusal is its message as the headline.
 */
function sharedImportErrorParts(failure: { code: string; message: string }): {
    error: string;
    reason?: string;
} {
    if (failure.code === "not_found") {
        return {
            error: "That share link doesn't work any more",
            reason: "Revoked, expired, or not a recipe link",
        };
    }
    return { error: failure.message };
}

/**
 * Imports `input` for the signed-in member and answers the request: a 303 to
 * the new recipe, or the Recipes page with the reason shown once: beside the
 * paste box when the form was used, in the search field when the link came
 * through it.
 */
export async function answerSharedRecipeImport(
    c: Context,
    input: string,
    /** Where the input came from: the search field (a pasted link) or the shared-recipe form. */
    via: "field" | "form" = "form",
): Promise<Response> {
    try {
        // A paste that opens with "{" is the recipe's JSON; anything else is
        // read as a link (the api's parse refuses what is neither, an empty
        // paste included, in the words the card shows).
        const pasted = input.replace(/^\uFEFF/, "").trim();
        const result = await unwrap(
            webApi(c).POST("/api/v1/recipes/imports/shared", {
                body:
                    pasted === ""
                        ? {}
                        : pasted.startsWith("{")
                          ? { document: input }
                          : { url: input },
            }),
        );
        // toast: none
        return c.redirect(`/recipes/${result.recipe.id}`, 303);
    } catch (err) {
        const failure = sharedImportFailureOf(err);
        if (!failure) throw err;
        const page = await renderRecipesListPage(c, {
            sharedImport: {
                ...sharedImportErrorParts(failure),
                input: input.length <= SHARED_IMPORT_ECHO_LIMIT ? input : "",
                via,
            },
        });
        return c.html(page.html, page.status === 200 ? 422 : page.status);
    }
}

/** The api's refusal as the error card reads it: its kind (`reason`) and words. */
function sharedImportFailureOf(
    err: unknown,
): { code: string; message: string } | null {
    if (!(err instanceof ApiCallError) || err.status !== 422) return null;
    const reason = (err.problem as { reason?: unknown } | null)?.reason;
    return {
        code: typeof reason === "string" ? reason : "not_recipe",
        message: err.detail ?? "That recipe couldn't be imported.",
    };
}

sharedRecipeImportRoutes.post(
    "/recipes/import-shared",
    requireMember,
    gatedRoute("mcp-share-links", { notFound: true }),
    async (c) => {
        const body = await c.req.parseBody();
        return answerSharedRecipeImport(c, formText(body, "shared"));
    },
);
