import { Hono, type Context } from "hono";

import {
    ApiCallError,
    firstErrorMessage,
    unwrap,
    unwrapEmpty,
    webApi,
} from "../api.js";
import { formText } from "../form.js";
import { rowId } from "../kitchen-api.js";
import {
    renderSettingsStoreV2Route,
    renderSettingsStoresV2Route,
} from "../loaders.js";
import { requireManager, requireMember } from "../middleware.js";
import {
    STORES_ADD_ID,
    STORES_PATH,
    STORES_REORDER_PATH,
} from "../pages/v2/settings-stores.js";
import {
    STORE_ADD_RULE_ID,
    STORE_ADD_SECTION_ID,
    STORE_DELETE_SHEET_ID,
} from "../pages/v2/settings-stores-detail.js";
import { SETTINGS_STORES_VIEW, viewFirst } from "../views-api.js";

/**
 * Settings › Household › Stores, on the api (`/api/v1/kitchen/stores`,
 * `store-preferences`, `/api/v1/rules/stores/{id}/rules`). Reading is open to
 * every member; every write is for owners and admins.
 */
export const householdStoresRoutes = new Hono();

const GENERIC_ERROR = "Could not save that. Try again.";

/**
 * The sentence the page shows: the api's for a refusal (409, 422, or a 404 it
 * names, such as "Unknown store."), and the generic one for a write that
 * failed on the api's side, as before. Signing out (401) and Not allowed (403)
 * are the app's.
 */
function errorMessage(err: unknown): string {
    if (err instanceof ApiCallError) {
        if (err.status === 404 || err.status === 409 || err.status === 422) {
            return err.detail ?? firstErrorMessage(err) ?? GENERIC_ERROR;
        }
        if (err.status >= 500) return GENERIC_ERROR;
    }
    throw err;
}

/** Everything the list page posts: re-render it with the message, 400. */
async function listError(
    c: Context,
    err: unknown,
    opts: { open?: string; reorder?: boolean } = {},
): Promise<Response> {
    const page = await renderSettingsStoresV2Route(c, {
        error: errorMessage(err),
        ...opts,
    });
    return c.html(page.html, page.status === 200 ? 400 : page.status);
}

/**
 * Everything a store page posts: re-render that page with the message, 400. A
 * store that is gone has no page to show, so the list carries the message.
 */
async function storeError(
    c: Context,
    storeId: string,
    err: unknown,
    opts: { open?: string; rename?: boolean; renameSectionId?: string } = {},
): Promise<Response> {
    const page = await renderSettingsStoreV2Route(c, storeId, {
        error: errorMessage(err),
        ...opts,
    });
    if (page.status === 404) return listError(c, err);
    return c.html(page.html, page.status === 200 ? 400 : page.status);
}

function storePath(storeId: string): string {
    return `${STORES_PATH}/${encodeURIComponent(storeId)}`;
}

/** `focus=` for a redirect after an up/down press; stores.js puts focus back on that arrow. */
function focusParam(move: string): string {
    return move === "" ? "" : `focus=${encodeURIComponent(move)}`;
}

function orderIds(
    body: Record<string, string | File | (string | File)[]>,
): string[] {
    const value = body.order;
    const list = Array.isArray(value)
        ? value
        : value === undefined
          ? []
          : [value];
    return list.filter((item): item is string => typeof item === "string");
}

householdStoresRoutes.get(
    STORES_PATH,
    viewFirst(SETTINGS_STORES_VIEW),
    requireMember,
    async (c) => {
        const page = await renderSettingsStoresV2Route(c, {
            reorder: c.req.query("reorder") === "1",
        });
        return c.html(page.html, page.status);
    },
);

householdStoresRoutes.get(
    `${STORES_PATH}/:id`,
    viewFirst(SETTINGS_STORES_VIEW),
    requireMember,
    async (c) => {
        const page = await renderSettingsStoreV2Route(c, c.req.param("id"), {
            rename: c.req.query("rename") === "1",
            renameSectionId: c.req.query("rename_section") || undefined,
        });
        return c.html(page.html, page.status);
    },
);

householdStoresRoutes.post(
    `${STORES_PATH}/add`,
    requireMember,
    requireManager,
    async (c) => {
        const body = await c.req.parseBody();
        try {
            await unwrap(
                webApi(c).POST("/api/v1/kitchen/stores", {
                    body: { name: formText(body, "name") },
                }),
            );
        } catch (err) {
            return listError(c, err, { open: STORES_ADD_ID });
        }
        // toast: none
        return c.redirect(STORES_PATH, 303);
    },
);

// The up/down buttons of the order form post `move=<id>:up|down` beside the
// full order; a drag posts the order alone. Either way the whole order is
// written, so a stale list is refused rather than half applied.
householdStoresRoutes.post(
    `${STORES_PATH}/order`,
    requireMember,
    requireManager,
    async (c) => {
        const body = await c.req.parseBody({ all: true });
        const move = formText(body, "move");
        try {
            await unwrapEmpty(
                webApi(c).POST("/api/v1/kitchen/stores/reorder", {
                    body: { order: orderIds(body), ...(move ? { move } : {}) },
                }),
            );
        } catch (err) {
            return listError(c, err, { reorder: true });
        }
        const focus = focusParam(move);
        // toast: none
        return c.redirect(
            `${STORES_REORDER_PATH}${focus ? `&${focus}` : ""}`,
            303,
        );
    },
);

householdStoresRoutes.post(
    `${STORES_PATH}/preferences`,
    requireMember,
    requireManager,
    async (c) => {
        const body = await c.req.parseBody();
        // A field the form leaves out stays as it is.
        const patch: {
            default_store_id?: string | null;
            use_usual_store?: boolean;
        } = {};
        if ("default_store_id" in body) {
            const id = formText(body, "default_store_id").trim();
            patch.default_store_id = id === "" ? null : id;
        }
        if ("use_usual_store" in body) {
            patch.use_usual_store = formText(body, "use_usual_store") === "1";
        }
        try {
            await unwrap(
                webApi(c).PATCH("/api/v1/kitchen/store-preferences", {
                    body: patch,
                }),
            );
        } catch (err) {
            return listError(c, err);
        }
        // toast: none
        return c.redirect(STORES_PATH, 303);
    },
);

householdStoresRoutes.post(
    `${STORES_PATH}/:id/rename`,
    requireMember,
    requireManager,
    async (c) => {
        const storeId = c.req.param("id");
        const body = await c.req.parseBody();
        try {
            await unwrap(
                webApi(c).PATCH("/api/v1/kitchen/stores/{store_id}", {
                    params: { path: { store_id: rowId(storeId) } },
                    body: { name: formText(body, "name") },
                }),
            );
        } catch (err) {
            return storeError(c, storeId, err, { rename: true });
        }
        // toast: none
        return c.redirect(storePath(storeId), 303);
    },
);

// The dialog quotes the store's line count (`lines`); if lines came or went
// since, the api refuses and the page shows the new count.
householdStoresRoutes.post(
    `${STORES_PATH}/:id/delete`,
    requireMember,
    requireManager,
    async (c) => {
        const storeId = c.req.param("id");
        const body = await c.req.parseBody();
        const mode = formText(body, "mode");
        const moveTo = formText(body, "move_to").trim();
        const shown = Number.parseInt(formText(body, "lines"), 10);
        try {
            await unwrapEmpty(
                webApi(c).DELETE("/api/v1/kitchen/stores/{store_id}", {
                    params: {
                        path: { store_id: rowId(storeId) },
                        query: {
                            ...(Number.isInteger(shown)
                                ? { lines: shown }
                                : {}),
                            ...(mode === "move" || mode === "delete"
                                ? { mode }
                                : {}),
                            ...(mode === "move" && moveTo
                                ? { move_to: moveTo }
                                : {}),
                        },
                    },
                }),
            );
        } catch (err) {
            return storeError(c, storeId, err, { open: STORE_DELETE_SHEET_ID });
        }
        // toast: none
        return c.redirect(STORES_PATH, 303);
    },
);

householdStoresRoutes.post(
    `${STORES_PATH}/:id/sections`,
    requireMember,
    requireManager,
    async (c) => {
        const storeId = c.req.param("id");
        const body = await c.req.parseBody();
        try {
            await unwrap(
                webApi(c).POST("/api/v1/kitchen/stores/{store_id}/sections", {
                    params: { path: { store_id: rowId(storeId) } },
                    body: { name: formText(body, "name") },
                }),
            );
        } catch (err) {
            return storeError(c, storeId, err, { open: STORE_ADD_SECTION_ID });
        }
        // toast: none
        return c.redirect(storePath(storeId), 303);
    },
);

householdStoresRoutes.post(
    `${STORES_PATH}/:id/sections/order`,
    requireMember,
    requireManager,
    async (c) => {
        const storeId = c.req.param("id");
        const body = await c.req.parseBody({ all: true });
        const move = formText(body, "move");
        // A section's ⋯ posts only the move; the api applies it to the order
        // stored now, in walking order.
        const posted = orderIds(body);
        const bare = move !== "" && posted.length === 0;
        try {
            await unwrapEmpty(
                webApi(c).POST(
                    "/api/v1/kitchen/stores/{store_id}/sections/reorder",
                    {
                        params: { path: { store_id: rowId(storeId) } },
                        body: {
                            ...(bare ? {} : { order: posted }),
                            ...(move ? { move } : {}),
                        },
                    },
                ),
            );
        } catch (err) {
            return storeError(c, storeId, err);
        }
        // After a section's ⋯ the menu closes with the page: stores.js puts
        // focus back on that section's ⋯.
        const section = bare ? move.slice(0, move.lastIndexOf(":")) : "";
        // toast: none
        return c.redirect(
            `${storePath(storeId)}${section ? `?focus=${encodeURIComponent(section)}` : ""}`,
            303,
        );
    },
);

async function editSection(
    c: Context,
    change: { name?: string; hidden?: boolean },
): Promise<void> {
    await unwrap(
        webApi(c).PATCH(
            "/api/v1/kitchen/stores/{store_id}/sections/{section_id}",
            {
                params: {
                    path: {
                        store_id: rowId(c.req.param("id")!),
                        section_id: rowId(c.req.param("sectionId")!),
                    },
                },
                body: change,
            },
        ),
    );
}

householdStoresRoutes.post(
    `${STORES_PATH}/:id/sections/:sectionId/rename`,
    requireMember,
    requireManager,
    async (c) => {
        const storeId = c.req.param("id");
        const body = await c.req.parseBody();
        try {
            await editSection(c, { name: formText(body, "name") });
        } catch (err) {
            return storeError(c, storeId, err, {
                renameSectionId: c.req.param("sectionId"),
            });
        }
        // toast: none
        return c.redirect(storePath(storeId), 303);
    },
);

householdStoresRoutes.post(
    `${STORES_PATH}/:id/sections/:sectionId/visibility`,
    requireMember,
    requireManager,
    async (c) => {
        const storeId = c.req.param("id");
        const body = await c.req.parseBody();
        try {
            await editSection(c, {
                hidden: formText(body, "hidden") === "1",
            });
        } catch (err) {
            return storeError(c, storeId, err);
        }
        // toast: none
        return c.redirect(storePath(storeId), 303);
    },
);

householdStoresRoutes.post(
    `${STORES_PATH}/:id/rules/add`,
    requireMember,
    requireManager,
    async (c) => {
        const storeId = c.req.param("id");
        const body = await c.req.parseBody();
        try {
            await unwrap(
                webApi(c).POST("/api/v1/rules/stores/{store_id}/rules", {
                    params: { path: { store_id: rowId(storeId) } },
                    body: { body: formText(body, "body") },
                }),
            );
        } catch (err) {
            return storeError(c, storeId, err, { open: STORE_ADD_RULE_ID });
        }
        // toast: none
        return c.redirect(storePath(storeId), 303);
    },
);
