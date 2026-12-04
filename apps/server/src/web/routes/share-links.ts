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
// Whether a link opens is the api's word (Q16, Q17, I7): its share view holds
// the per-IP budget, the token's life and `mcp-share-links` as Settings › Flags
// set it, the one flag value the agent's sharing tools also follow. The web asks
// it first, with the visitor's address and no cookie, then renders the page.
//
// Not exempted anywhere, by where it is mounted (src/index.ts): it comes
// before the flash-toast and legacy-redirect middleware, so neither touches
// it, and the page has no toast region for a visitor's own cookie to paint
// onto anyway. There is no CSRF layer to exempt (the page is GET only, with no
// form), and the Turbo login reload meta only lives on the login template.

import { now as clockNow } from "../../domain/clock.js";
import { Hono } from "hono";
import type { Context, MiddlewareHandler } from "hono";
import { withActor } from "../../db/actor.js";
import { liveGroceryStore } from "../../db/grocery.js";
import { liveFoodsStore } from "../../db/foods.js";
import { liveRecipesStore } from "../../db/recipes.js";
import { liveSettingsStore } from "../../db/settings.js";
import { liveShareLinkStore } from "../../db/share-links.js";
import {
    resolveShareToken,
    type ShareLink,
    type ShareLinkStore,
    type ShareView,
} from "../../domain/sharing.js";
import type { ShareDocument } from "../../domain/sharing-document.js";
import { renderShareViewPage } from "../pages/share-view.js";
import { anonymousApi, ApiCallError } from "../api.js";
import { loadShareDocument, loadShareView } from "./share-links-load.js";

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

/** The api's answer for a token: it opens, it is the one 404, or the visitor is over budget. */
export type ShareAdmission =
    | { open: true }
    | { open: false }
    | { open: false; retryAfterSeconds: number };

/**
 * Asks the api's share view whether `token` opens (`.../document` for the
 * portable recipe). No cookie goes: a visitor has no identity. A 5xx or an api
 * that does not answer is the app's error page (web/api-failure.ts).
 */
export async function apiShareAdmission(
    c: Context,
    token: string,
    document: boolean,
): Promise<ShareAdmission> {
    const api = anonymousApi(c);
    const { response } = document
        ? await api.GET("/api/v1/recipes/share-views/{token}/document", {
              params: { path: { token } },
          })
        : await api.GET("/api/v1/recipes/share-views/{token}", {
              params: { path: { token } },
          });
    if (response.ok) return { open: true };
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
    links: ShareLinkStore;
    /** The view for a live link, or null when its object cannot be loaded. */
    load(link: ShareLink): Promise<ShareView | null>;
    /**
     * The portable recipe document for a live recipe link (`/s/:token.json`),
     * or null when there is none: a grocery-list link, a recipe that cannot
     * be loaded, or one outside the document's bounds.
     */
    loadDocument(link: ShareLink): Promise<ShareDocument | null>;
    /** The api's budget, token and flag check (`apiShareAdmission`). */
    admit(
        c: Context,
        token: string,
        document: boolean,
    ): Promise<ShareAdmission>;
    now(): Date;
};

/**
 * The shared object is read as the link's household, not as the system: row
 * level security then confines every read to that household, whatever the
 * link's `targetId` says.
 */
function liveLoad(link: ShareLink): Promise<ShareView | null> {
    return withActor({ kind: "household", householdId: link.householdId }, () =>
        loadShareView(link, {
            recipes: liveRecipesStore(),
            grocery: liveGroceryStore(),
            settings: liveSettingsStore(),
        }),
    );
}

function liveLoadDocument(link: ShareLink): Promise<ShareDocument | null> {
    return withActor({ kind: "household", householdId: link.householdId }, () =>
        loadShareDocument(link, {
            recipes: liveRecipesStore(),
            foods: liveFoodsStore(),
        }),
    );
}

function liveDeps(): ShareLinksDeps {
    return {
        links: liveShareLinkStore(),
        load: liveLoad,
        loadDocument: liveLoadDocument,
        admit: apiShareAdmission,
        now: () => clockNow(),
    };
}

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
    // The live stores are taken per request, not once at import: the route
    // table is built when src/index.ts is first imported, and a store fixed
    // then is whatever that moment's module answered (in a test process, a
    // mock another file installed and has since put back).
    const depsNow = (): ShareLinksDeps => ({ ...liveDeps(), ...overrides });
    const router = new Hono();

    router.use("/s", shareHeaders);
    router.use("/s/*", shareHeaders);

    // One route for the page and the document: `/s/<token>` is the page and
    // `/s/<token>.json` the portable recipe. A token is base64url, so it never
    // holds a ".", and the suffix is stripped exactly once, only when it is
    // exactly ".json": `<token>.JSON`, `<token>.json.json` and the like leave
    // a non-token that resolves to nothing, the same 404 as any other.
    router.get("/s/:file", async (c) => {
        const deps = depsNow();
        const file = c.req.param("file");
        const wantsDocument = file.endsWith(DOCUMENT_SUFFIX);
        const token = wantsDocument
            ? file.slice(0, -DOCUMENT_SUFFIX.length)
            : file;
        const admission = await deps.admit(c, token, wantsDocument);
        if ("retryAfterSeconds" in admission) {
            c.header("Retry-After", String(admission.retryAfterSeconds));
            return c.text("Too many requests", 429);
        }
        if (!admission.open) return notFound(c);
        const link = await resolveShareToken(deps.links, token, deps.now());
        if (!link) return notFound(c);
        if (wantsDocument) {
            // Recipes only: a grocery-list link has no document.
            if (link.kind !== "recipe") return notFound(c);
            const doc = await deps.loadDocument(link);
            if (!doc) return notFound(c);
            // No credentials are involved and the token is a bearer secret,
            // so the global CORS policy is harmless here.
            return c.body(JSON.stringify(doc), 200, {
                "Content-Type": "application/json; charset=utf-8",
            });
        }
        const view = await deps.load(link);
        if (!view) return notFound(c);
        return c.html(renderShareViewPage(view));
    });

    // Anything else under /s (no token, a path past the token, a POST) is the
    // same 404 as a bad token.
    router.all("/s", (c) => notFound(c));
    router.all("/s/*", (c) => notFound(c));

    return router;
}

export const shareLinksRoutes = createShareLinksRoutes();
