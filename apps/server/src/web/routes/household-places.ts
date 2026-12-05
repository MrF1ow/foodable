import { Hono, type Context } from "hono";

import { ApiCallError, unwrap, unwrapEmpty, webApi } from "../api.js";
import { formText } from "../form.js";
import { kitchenBase, rowId } from "../kitchen-api.js";
import { requireManager, requireMember, viewerMay } from "../middleware.js";
import {
    PLACES_ADD_ID,
    PLACES_PATH,
    placeRemoveSheetId,
    renderSettingsPlacesV2Page,
    type PlaceSummary,
} from "../pages/v2/settings-places.js";
import { fridgeOf } from "../../view/kitchen.js";
import { SETTINGS_PLACES_VIEW, viewFirst } from "../views-api.js";

/**
 * Settings › Household › Fridge places, on the api (`/api/v1/kitchen/
 * fridge-locations`). Reading is open to every member; every write is for
 * owners and admins (as Stores is).
 */
export const householdPlacesRoutes = new Hono();

const GENERIC_ERROR = "Could not save that. Try again.";

/**
 * The sentence the page shows: the api's for a refusal, "already gone" for a
 * place that is not there, and the generic one for a write that failed on the
 * api's side (as before: the page, not the error page). Signing out (401) and
 * Not allowed (403) are the app's.
 */
function errorMessage(err: unknown): string {
    if (err instanceof ApiCallError) {
        if (err.status === 404) return "That place is already gone.";
        if (err.status === 409 || err.status === 422) {
            return err.detail ?? GENERIC_ERROR;
        }
        if (err.status >= 500) return GENERIC_ERROR;
    }
    throw err;
}

/** The household's places, in their order, with what is filed under each. */
function placeSummaries(rows: ReturnType<typeof fridgeOf>): PlaceSummary[] {
    const counts = new Map<string, number>();
    for (const item of rows.items) {
        counts.set(item.locationId, (counts.get(item.locationId) ?? 0) + 1);
    }
    return [...rows.locations]
        .sort(
            (a, b) => a.sortOrder - b.sortOrder || a.name.localeCompare(b.name),
        )
        .map((row) => ({
            id: row.id,
            name: row.name,
            itemCount: counts.get(row.id) ?? 0,
        }));
}

async function renderPlaces(
    c: Context,
    opts: { error?: string; open?: string } = {},
): Promise<{ status: 200 | 403; html: string }> {
    const base = await kitchenBase(c, SETTINGS_PLACES_VIEW);
    if ("html" in base) return base;
    return {
        status: 200,
        html: renderSettingsPlacesV2Page({
            chrome: base.chrome,
            places: placeSummaries(fridgeOf(base.page.fridge)),
            canManage: viewerMay(base.viewer, "household.manage"),
            error: opts.error,
            open: opts.open,
        }),
    };
}

/** A refused write: the page again with the message, 400. */
async function placesError(
    c: Context,
    err: unknown,
    open?: string,
): Promise<Response> {
    const page = await renderPlaces(c, { error: errorMessage(err), open });
    return c.html(page.html, page.status === 200 ? 400 : page.status);
}

householdPlacesRoutes.get(
    PLACES_PATH,
    viewFirst(SETTINGS_PLACES_VIEW),
    requireMember,
    async (c) => {
        const page = await renderPlaces(c);
        return c.html(page.html, page.status);
    },
);

householdPlacesRoutes.post(
    `${PLACES_PATH}/add`,
    requireMember,
    requireManager,
    async (c) => {
        const body = await c.req.parseBody();
        const name = formText(body, "name");
        // The api's schema refuses an empty name in its own words; a blank
        // one is the sentence the api says for spaces, as c3cb1483 said.
        if (name.trim() === "") {
            const page = await renderPlaces(c, {
                error: "Enter a location name.",
                open: PLACES_ADD_ID,
            });
            return c.html(page.html, page.status === 200 ? 400 : page.status);
        }
        try {
            await unwrap(
                webApi(c).POST("/api/v1/kitchen/fridge-locations", {
                    body: { name },
                }),
            );
        } catch (err) {
            return placesError(c, err, PLACES_ADD_ID);
        }
        // toast: none
        return c.redirect(PLACES_PATH, 303);
    },
);

// The place's items go with it, each through the stock ledger, in one
// transaction: either the place and its items are gone, or nothing changed.
householdPlacesRoutes.post(
    `${PLACES_PATH}/:id/remove`,
    requireMember,
    requireManager,
    async (c) => {
        const id = c.req.param("id");
        try {
            await unwrapEmpty(
                webApi(c).DELETE(
                    "/api/v1/kitchen/fridge-locations/{location_id}",
                    { params: { path: { location_id: rowId(id) } } },
                ),
            );
        } catch (err) {
            return placesError(c, err, placeRemoveSheetId(id));
        }
        // toast: none
        return c.redirect(PLACES_PATH, 303);
    },
);
