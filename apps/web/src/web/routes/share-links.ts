// GET /s/:token: the public page for a share link. No sign-in, no cookie
// read, no account chrome. The token names one recipe or the grocery list of
// one household and grants nothing else.
//
// GET /s/:token.json: the same link as a portable recipe document (see
// domain/sharing-document.ts) for another deploy's importer. Recipe links
// only. No credentials are involved and the token is a bearer secret, so the
// global CORS policy (src/index.ts) is harmless here. It goes through the same
// rate limit, token check, flag check and 404 as the page.
//
// Every refusal is the same 404 (same status, body and headers): an unknown,
// malformed, expired or revoked token, a recipe that was deleted, a link whose
// object cannot be loaded, and a deploy where the pages are not switched on.
// A visitor cannot tell them apart, so they cannot probe which tokens exist.
//
// The api answers for the link (Q16, Q17, I7, F154): its share view holds the
// per-IP budget, the token's life, `mcp-share-links` as Settings › Flags set it
// (the one flag value the agent's sharing tools also follow) and the object,
// read as the link's household. The web asks it with the visitor's address and
// no cookie, and only renders what it answers.
//
// Not exempted anywhere, by where it is mounted (src/index.ts): it comes
// before the flash-toast and legacy-redirect middleware, so neither touches
// it, and the page has no toast region for a visitor's own cookie to paint
// onto anyway. There is no CSRF layer to exempt (the page is GET only, with no
// form), and the Turbo login reload meta only lives on the login template.

import { Hono } from "hono";
import type { Context, MiddlewareHandler } from "hono";
import type { ApiSchemas } from "@foodable/contract";
import type { ShareView } from "../../view/lib/sharing.js";
import { renderShareViewPage } from "../pages/share-view.js";
import { anonymousApi, ApiCallError } from "../api.js";

/** One body for every refusal, so a caller cannot tell the causes apart. */
export const SHARE_NOT_FOUND_BODY = "Not found";

/**
 * Sent on every /s/* response. The page is a credential in a URL: it must not
 * be indexed, must not leak the URL through Referer, and must not sit in a
 * cache (a revoked link has to stop working at once). The CSP is tighter than
 * the app's: the page has no script, no form and nothing to connect to.
 */
const SHARE_HEADERS = {
    "X-Robots-Tag": "noindex",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy":
        "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
} as const;

/** The api's answer for a token: what it shows, the one 404, or the visitor is over budget. */
export type ShareRead =
    | { open: true; view: ShareView }
    | { open: true; document: unknown }
    | { open: false }
    | { open: false; retryAfterSeconds: number };

/** The api's share view as the page lays it out. */
export function shareViewOf(
    wire: ApiSchemas["ShareViewOut"],
): ShareView | null {
    if (wire.kind === "recipe") {
        const recipe = wire.recipe;
        if (!recipe) return null;
        return {
            kind: "recipe",
            recipe: {
                name: recipe.name,
                portions: recipe.portions,
                instructions: recipe.instructions ?? null,
                tags: recipe.tags,
                ingredients: recipe.ingredients.map((i) => ({
                    name: i.name,
                    amount: i.amount ?? null,
                    unit: i.unit ?? null,
                    note: i.note ?? null,
                })),
            },
        };
    }
    const list = wire.list;
    if (!list) return null;
    return {
        kind: "grocery_list",
        list: {
            stores: list.stores.map((store) => ({
                name: store.name,
                lines: store.lines.map((line) => ({
                    name: line.name,
                    amount: line.amount,
                    unit: line.unit,
                    checked: line.checked,
                })),
            })),
        },
    };
}

/**
 * Asks the api's share view what `token` shows (`.../document` for the
 * portable recipe). No cookie goes: a visitor has no identity. A 5xx or an api
 * that does not answer is the app's error page (web/api-failure.ts).
 */
export async function apiShareRead(
    c: Context,
    token: string,
    document: boolean,
): Promise<ShareRead> {
    const api = anonymousApi(c);
    const { data, response } = document
        ? await api.GET("/api/v1/recipes/share-views/{token}/document", {
              params: { path: { token } },
          })
        : await api.GET("/api/v1/recipes/share-views/{token}", {
              params: { path: { token } },
          });
    if (response.ok) {
        if (document) return { open: true, document: data };
        const view = shareViewOf(data as ApiSchemas["ShareViewOut"]);
        return view ? { open: true, view } : { open: false };
    }
    if (response.status === 429) {
        const after = Number(response.headers.get("retry-after"));
        return {
            open: false,
            retryAfterSeconds: Number.isFinite(after) && after > 0 ? after : 60,
        };
    }
    if (response.status >= 400 && response.status < 500) return { open: false };
    throw new ApiCallError(response.status, null);
}

export type ShareLinksDeps = {
    /** What a token shows (`apiShareRead`). */
    read(c: Context, token: string, document: boolean): Promise<ShareRead>;
};

const DOCUMENT_SUFFIX = ".json";

function notFound(c: Context) {
    return c.body(SHARE_NOT_FOUND_BODY, 404, {
        "Content-Type": "text/plain; charset=utf-8",
    });
}

const shareHeaders: MiddlewareHandler = async (c, next) => {
    await next();
    for (const [name, value] of Object.entries(SHARE_HEADERS)) {
        c.res.headers.set(name, value);
    }
};

export function createShareLinksRoutes(
    overrides: Partial<ShareLinksDeps> = {},
): Hono {
    const deps: ShareLinksDeps = { read: apiShareRead, ...overrides };
    const router = new Hono();

    router.use("/s", shareHeaders);
    router.use("/s/*", shareHeaders);

    // One route for the page and the document: `/s/<token>` is the page and
    // `/s/<token>.json` the portable recipe. A token is base64url, so it never
    // holds a ".", and the suffix is stripped exactly once, only when it is
    // exactly ".json": `<token>.JSON`, `<token>.json.json` and the like leave
    // a non-token that resolves to nothing, the same 404 as any other.
    router.get("/s/:file", async (c) => {
        const file = c.req.param("file");
        const wantsDocument = file.endsWith(DOCUMENT_SUFFIX);
        const token = wantsDocument
            ? file.slice(0, -DOCUMENT_SUFFIX.length)
            : file;
        // `/s/.json` names no token: there is no share view to ask.
        if (token === "") return notFound(c);
        const read = await deps.read(c, token, wantsDocument);
        if ("retryAfterSeconds" in read) {
            c.header("Retry-After", String(read.retryAfterSeconds));
            return c.text("Too many requests", 429);
        }
        if (!read.open) return notFound(c);
        if ("document" in read) {
            // Recipes only (the api's 404 for a grocery-list link). No
            // credentials are involved and the token is a bearer secret, so
            // the global CORS policy is harmless here.
            return c.body(JSON.stringify(read.document), 200, {
                "Content-Type": "application/json; charset=utf-8",
            });
        }
        return c.html(renderShareViewPage(read.view));
    });

    // Anything else under /s (no token, a path past the token, a POST) is the
    // same 404 as a bad token.
    router.all("/s", (c) => notFound(c));
    router.all("/s/*", (c) => notFound(c));

    return router;
}

export const shareLinksRoutes = createShareLinksRoutes();
