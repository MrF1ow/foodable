// Share links from inside the app: a signed-in member makes a link to a recipe
// or the grocery list, sees its address once, and revokes it from Settings.
// The public page a link opens is share-links.ts.
//
// Signed-in members only, and only while `mcp-share-links` is on (a link opens
// a public page that needs no sign-in, so it stays off unless asked for; the
// sheets and the Settings list are left out with it). The household always
// comes from the session, never from the form.
//
// The address is the one thing here that must not leak. It is in the 200 page
// the create handlers answer with, and nowhere else: not a redirect (a
// Location is logged and kept in history), not a toast cookie, not a log line,
// not analytics. The response is no-store. A failure answers without it.

import { Hono, type Context } from "hono";
import { shareLinkUrl } from "../../view/lib/sharing.js";
import { getBaseUrl } from "../../view/lib/url.js";
import {
    ApiCallError,
    firstErrorMessage,
    unwrap,
    unwrapEmpty,
    webApi,
} from "../api.js";
import { startShell, viewerChromeWithAttention } from "../attention.js";
import { formText } from "../form.js";
import { gatedRoute } from "../gated.js";
import { rowId } from "../kitchen-api.js";
import {
    renderSharedLinksRoute,
    renderGroceryListPage,
    renderRecipeDetailRoute,
    renderRecipesListPage,
} from "../loaders.js";
import { memberOf, requireMember, resolveSiteViewer } from "../middleware.js";
import { apiProfile } from "../settings-api.js";
import { SHARED_LINKS_PATH } from "../pages/v2/settings-household-shared-links.js";
import {
    GROCERY_SHARE_SHEET_ID,
    parseShareExpiry,
    RECIPE_SHARE_SHEET_ID,
    renderShareCreatedPage,
} from "../pages/v2/share-sheet.js";

const UUID_RE =
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const BAD_EXPIRY = "Choose how long the link should work.";

export const shareLinkManageRoutes = new Hono();

/** A link the api made: when it stops working, and its token (in `url`, shown once). */
type Made = { expiresAt: string | null; token: string };

/**
 * Makes a link through the api. The address shown is built on this site's own
 * origin (`getBaseUrl`, as TS's was), from the token in the api's `url`.
 */
async function makeLink(
    c: Context,
    body: {
        kind: "recipe" | "grocery_list";
        recipe_id?: string;
        expires_in_days?: number | null;
    },
): Promise<Made> {
    const made = await unwrap(
        webApi(c).POST("/api/v1/recipes/share-links", { body }),
    );
    const token = made.url.slice(made.url.lastIndexOf("/s/") + 3);
    return { expiresAt: made.link.expires_at ?? null, token };
}

async function createdPage(
    c: Context,
    made: Made,
    shown: {
        what: string;
        name: string | null;
        backHref: string;
        active: "recipes" | "grocery";
    },
): Promise<string> {
    startShell(c);
    const viewer = await resolveSiteViewer(c);
    const member = viewer ? memberOf(viewer) : null;
    if (!member) throw new Error("share link: no member on a member route");
    const chrome = await viewerChromeWithAttention(
        c,
        await apiProfile(c),
        member,
    );
    return renderShareCreatedPage({
        chrome,
        url: shareLinkUrl(getBaseUrl(c), made.token),
        what: shown.what,
        name: shown.name,
        expiresAt: made.expiresAt,
        backHref: shown.backHref,
        active: shown.active,
    });
}

shareLinkManageRoutes.post(
    "/recipes/:id/share",
    requireMember,
    gatedRoute("mcp-share-links", { notFound: true }),
    async (c) => {
        const recipeId = c.req.param("id");
        const notFound = async () => {
            const page = await renderRecipesListPage(c, {
                error: "That recipe is not in your household.",
            });
            return c.html(page.html, 404);
        };
        if (!UUID_RE.test(recipeId)) return notFound();
        const body = await c.req.parseBody();
        const expiry = parseShareExpiry(formText(body, "expires"));
        if (!expiry.ok) {
            const page = await renderRecipeDetailRoute(c, recipeId, {
                error: BAD_EXPIRY,
                openModalId: RECIPE_SHARE_SHEET_ID,
            });
            return c.html(page.html, page.status === 200 ? 400 : page.status);
        }
        let made: Made;
        try {
            made = await makeLink(c, {
                kind: "recipe",
                recipe_id: recipeId,
                expires_in_days: expiry.days,
            });
        } catch (err) {
            // A recipe the household does not hold, or a draft (no link).
            if (
                err instanceof ApiCallError &&
                (err.status === 404 || err.status === 422)
            ) {
                return notFound();
            }
            throw err;
        }
        const rows = await unwrap(
            webApi(c).GET("/api/v1/recipes/recipe-rows", {
                params: { query: { recipe_id: recipeId, ingredients: false } },
            }),
        );
        c.header("Cache-Control", "no-store");
        return c.html(
            await createdPage(c, made, {
                what: "recipe",
                name: rows.recipes[0]?.name ?? null,
                backHref: `/recipes/${recipeId}`,
                active: "recipes",
            }),
        );
    },
);

shareLinkManageRoutes.post(
    "/kitchen/groceries/share",
    requireMember,
    gatedRoute("mcp-share-links", { notFound: true }),
    async (c) => {
        const body = await c.req.parseBody();
        const expiry = parseShareExpiry(formText(body, "expires"));
        if (!expiry.ok) {
            const page = await renderGroceryListPage(c, {
                error: BAD_EXPIRY,
                openModalId: GROCERY_SHARE_SHEET_ID,
            });
            return c.html(page.html, page.status === 200 ? 400 : page.status);
        }
        let made: Made;
        try {
            made = await makeLink(c, {
                kind: "grocery_list",
                expires_in_days: expiry.days,
            });
        } catch (err) {
            if (err instanceof ApiCallError && err.status === 422) {
                const page = await renderGroceryListPage(c, {
                    error:
                        err.detail ??
                        firstErrorMessage(err) ??
                        "Could not make the link.",
                    openModalId: GROCERY_SHARE_SHEET_ID,
                });
                return c.html(page.html, 400);
            }
            throw err;
        }
        c.header("Cache-Control", "no-store");
        return c.html(
            await createdPage(c, made, {
                what: "grocery list",
                name: null,
                backHref: "/kitchen/groceries",
                active: "grocery",
            }),
        );
    },
);

// The household's active links, with Revoke on each (members only, flag on).
shareLinkManageRoutes.get(
    SHARED_LINKS_PATH,
    requireMember,
    gatedRoute("mcp-share-links", { notFound: true }),
    async (c) => {
        const page = await renderSharedLinksRoute(c);
        return c.html(page.html, page.status);
    },
);

// Revoking is idempotent: a link already revoked answers like a fresh one. A
// link of another household, an unknown id and a non-uuid are the same 404
// (the api scopes the revoke to the session's household).
shareLinkManageRoutes.post(
    `${SHARED_LINKS_PATH}/:id/revoke`,
    requireMember,
    gatedRoute("mcp-share-links", { notFound: true }),
    async (c) => {
        try {
            await unwrapEmpty(
                webApi(c).DELETE("/api/v1/recipes/share-links/{link_id}", {
                    params: { path: { link_id: rowId(c.req.param("id")) } },
                }),
            );
        } catch (err) {
            if (!(err instanceof ApiCallError && err.status === 404)) throw err;
            const page = await renderSharedLinksRoute(c, {
                error: "That link was not found.",
            });
            return c.html(page.html, page.status === 200 ? 404 : page.status);
        }
        // toast: none
        return c.redirect(SHARED_LINKS_PATH, 303);
    },
);
