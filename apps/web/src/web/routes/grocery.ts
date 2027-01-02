// Kitchen › Groceries: the list and its sheets' forms, on the api
// (`/api/v1/kitchen/grocery-lines`). A refusal the form answers in place (the
// api's 409 or 422) redraws the list with the sentence and the sheet open, as a
// 400; "did you mean" is a 409 with its question, and the allergen question a
// 400 with "Add anyway"; every other api failure goes to the app's handler.
import { Hono, type Context } from "hono";
import { renderGroceryListPage } from "../loaders.js";

import { formOptionalNumber, formText } from "../form.js";
import { safeReturnPath } from "../usual-products-path.js";
import type { PutAwayDraft } from "../pages/v2/kitchen-groceries.js";
import { requireMember, requireSiteUser } from "../middleware.js";
import type { Notice } from "../../view/lib/notices.js";
import { bulkRoutes } from "./bulk.js";
import { buildDidYouMeanModal } from "../components/did-you-mean.js";
import { groceryLineRetryFields, manualOnSimilar } from "../form.js";
import { ApiCallError, unwrap, unwrapEmpty, webApi } from "../api.js";
import {
    formRefusal,
    isUuid,
    jsonAmount,
    rowId,
    similarFoodsErrorOf,
} from "../kitchen-api.js";

export const groceryRoutes = new Hono();

// Select several rows, act once (Groceries, Fridge, Usuals, Saved foods & recipes).
groceryRoutes.route("/", bulkRoutes);

/** The stores the list was filtered to, read back from `return_to` (none: all). */
function storeFilterFromReturnTo(returnTo: string): string[] {
    try {
        const u = new URL(returnTo, "http://foodable.local");
        return u.searchParams.getAll("store").filter((id) => id.trim() !== "");
    } catch {
        return [];
    }
}

/** What the person reads for a "to taste" line put away with no amount. */
const AMOUNT_REQUIRED = "Enter the amount you bought.";

function isApiStatus(err: unknown, status: number): boolean {
    return err instanceof ApiCallError && err.status === status;
}

async function groceryFormError(
    c: Context,
    err: unknown,
    openModalId?: string,
    extras?: {
        openPutAway?: boolean;
        putAwayDraft?: PutAwayDraft;
        openLineId?: string;
        returnTo?: string;
        notFound?: string;
    },
) {
    const amountRequired =
        err instanceof ApiCallError &&
        (err.problem as { amount_required?: boolean } | null)
            ?.amount_required === true;
    const message = amountRequired
        ? AMOUNT_REQUIRED
        : formRefusal(
              err,
              "Could not update the grocery list.",
              extras?.notFound,
          );
    const page = await renderGroceryListPage(c, {
        error: message,
        openModalId,
        openPutAway: extras?.openPutAway,
        putAwayDraft: extras?.putAwayDraft,
        openLineId: extras?.openLineId,
        storeFilter: extras?.returnTo
            ? storeFilterFromReturnTo(extras.returnTo)
            : undefined,
    });
    return c.html(page.html, page.status === 200 ? 400 : page.status);
}

function groceryReturnTo(body: Record<string, string | File>) {
    return safeReturnPath(formText(body, "return_to"), "/kitchen/groceries");
}

/** What an add re-posts after a warning or a question: its fields and the page it came from. */
function addRetryFields(
    body: Record<string, string | File>,
    storeId: string,
): Record<string, string> {
    return {
        ...groceryLineRetryFields(body, storeId),
        return_to: groceryReturnTo(body),
    };
}

function putAwayDraftFromBody(
    body: Record<string, string | File | (string | File)[]>,
    lineIds: string[],
): PutAwayDraft {
    const draft: PutAwayDraft = {};
    for (const id of lineIds) {
        draft[id] = {
            locationId: formText(body, `location_id_${id}`) || undefined,
            expiresOn: formText(body, `expires_on_${id}`) || undefined,
            productFoodId: formText(body, `product_food_id_${id}`) || undefined,
            putAwayAmount: formText(body, `put_away_amount_${id}`) || undefined,
        };
    }
    return draft;
}

groceryRoutes.get("/kitchen/groceries", requireSiteUser, async (c) => {
    const page = await renderGroceryListPage(c, {
        storeFilter: c.req.queries("store") ?? [],
        openLineId: c.req.query("line"),
        openPutAway: c.req.query("put-away") === "1",
    });
    return c.html(page.html, page.status);
});

groceryRoutes.get(
    "/kitchen/groceries/lines/:id/sheet",
    requireMember,
    async (c) => {
        const page = await renderGroceryListPage(c, {
            storeFilter: c.req.queries("store") ?? [],
            sheetLineId: c.req.param("id"),
        });
        return c.html(page.html, page.status, { "Cache-Control": "no-store" });
    },
);

groceryRoutes.post("/kitchen/groceries/lines", requireMember, async (c) => {
    const body = await c.req.parseBody();
    // No store posted: the api picks one, as `add_grocery_line` does (a
    // usual's own store first), so a section that belongs to none goes too.
    const storeId = formText(body, "store_id").trim();
    const sectionId = storeId ? formText(body, "section_id") : "";
    const amount = formOptionalNumber(body, "qty_amount");
    // The by-hand form always posts a unit (a hidden "each"). With no amount
    // the unit says nothing the person chose, and a unit that differs from the
    // usual's would make the usual's amount lose: post none, so it applies.
    const unit = amount === undefined ? undefined : formText(body, "qty_unit");
    const confirmed = formText(body, "confirm_allergen") === "1";
    const kind = formText(body, "kind") === "supply" ? "supply" : "food";
    const foodId = formText(body, "food_id");
    const barcode = formText(body, "barcode");
    const aliasName =
        kind === "food" && foodId && formText(body, "remember_alias") === "1"
            ? formText(body, "alias_name")
            : "";
    // A supply by name is made without asking about similar names, as c3cb1483's
    // add passed no onSimilar for it; a food by name asks unless the sheet said new.
    const newFood =
        kind === "supply" ||
        (!foodId && !barcode && manualOnSimilar(body) === "create");
    const modalId = `grocery-add-food-${storeId}`;
    const storeFilter = storeFilterFromReturnTo(groceryReturnTo(body));
    try {
        await unwrap(
            webApi(c).POST("/api/v1/kitchen/grocery-lines", {
                body: {
                    kind,
                    new_food: newFood,
                    check_allergens: kind === "food" && !confirmed,
                    ...(storeId ? { store_id: rowId(storeId) } : {}),
                    ...(sectionId ? { section_id: rowId(sectionId) } : {}),
                    ...(amount !== undefined
                        ? { amount: jsonAmount(amount) }
                        : {}),
                    ...(unit !== undefined ? { unit } : {}),
                    ...(kind === "supply"
                        ? {
                              name: formText(body, "name"),
                              ...(foodId ? { food_id: rowId(foodId) } : {}),
                          }
                        : foodId
                          ? { food_id: rowId(foodId) }
                          : barcode
                            ? { barcode }
                            : {
                                  name: formText(body, "food_name"),
                              }),
                    ...(aliasName ? { remember_alias: aliasName } : {}),
                },
            }),
        );
    } catch (err) {
        const asked =
            err instanceof ApiCallError && err.status === 409
                ? (err.problem as {
                      allergen_notices?: Notice[];
                      food_name?: string;
                  } | null)
                : null;
        if (asked?.allergen_notices?.length) {
            const page = await renderGroceryListPage(c, {
                allergenNotices: asked.allergen_notices,
                openModalId: modalId,
                allergenRetry: {
                    storeId,
                    fields: addRetryFields(body, storeId),
                    foodName: asked.food_name ?? "",
                },
                storeFilter,
            });
            return c.html(page.html, page.status === 200 ? 400 : page.status);
        }
        const similar = similarFoodsErrorOf(err);
        if (similar) {
            const didYouMean = buildDidYouMeanModal(
                similar,
                addRetryFields(body, storeId),
                modalId,
                "/kitchen/groceries/lines",
            );
            if (didYouMean) {
                const page = await renderGroceryListPage(c, {
                    openModalId: modalId,
                    didYouMean,
                    storeFilter,
                });
                return c.html(page.html, 409);
            }
        }
        return groceryFormError(c, err, modalId, {
            returnTo: groceryReturnTo(body),
        });
    }
    // toast: none
    return c.redirect(groceryReturnTo(body), 303);
});

groceryRoutes.post(
    "/kitchen/groceries/lines/:id/check",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        const checked = formText(body, "checked") !== "0";
        try {
            await unwrap(
                webApi(c).PATCH("/api/v1/kitchen/grocery-lines/{line_id}", {
                    params: { path: { line_id: rowId(c.req.param("id")) } },
                    body: { checked },
                }),
            );
        } catch (err) {
            // A line already gone: nothing to tick.
            if (isApiStatus(err, 404)) {
                // toast: none
                return c.redirect(groceryReturnTo(body), 303);
            }
            return groceryFormError(c, err, undefined, {
                returnTo: groceryReturnTo(body),
            });
        }
        // toast: none
        return c.redirect(groceryReturnTo(body), 303);
    },
);

groceryRoutes.post(
    "/kitchen/groceries/clear-checked",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        try {
            await unwrap(
                webApi(c).POST("/api/v1/kitchen/grocery-lines/clear-checked"),
            );
        } catch (err) {
            return groceryFormError(c, err, "grocery-clear-checked");
        }
        // toast: none
        return c.redirect(groceryReturnTo(body), 303);
    },
);

groceryRoutes.post("/kitchen/groceries/put-away", requireMember, async (c) => {
    const body = await c.req.parseBody();
    const lineIds = formText(body, "line_ids")
        .split(",")
        .map((id) => id.trim())
        .filter(Boolean);
    // Nothing picked: nothing to put away.
    if (lineIds.length === 0) {
        // toast: none
        return c.redirect(groceryReturnTo(body), 303);
    }
    const draft = putAwayDraftFromBody(body, lineIds);
    try {
        const lines = lineIds.flatMap((lineId) => {
            const row = draft[lineId];
            if (!row) return [];
            const amount = row.putAwayAmount
                ? formOptionalNumber(
                      { [`put_away_amount_${lineId}`]: row.putAwayAmount },
                      `put_away_amount_${lineId}`,
                  )
                : undefined;
            return [
                {
                    line_id: rowId(lineId),
                    ...(row.locationId
                        ? { location_id: rowId(row.locationId) }
                        : {}),
                    ...(row.expiresOn ? { expires_on: row.expiresOn } : {}),
                    ...(row.productFoodId
                        ? { product_food_id: rowId(row.productFoodId) }
                        : {}),
                    ...(amount !== undefined
                        ? { amount: jsonAmount(amount) }
                        : {}),
                },
            ];
        });
        await unwrap(
            webApi(c).POST("/api/v1/kitchen/grocery-lines/put-away", {
                body: { line_ids: lineIds.map(rowId), lines },
            }),
        );
    } catch (err) {
        return groceryFormError(c, err, undefined, {
            openPutAway: true,
            putAwayDraft: draft,
            returnTo: groceryReturnTo(body),
        });
    }
    // toast: none
    return c.redirect(groceryReturnTo(body), 303);
});

groceryRoutes.post(
    "/kitchen/groceries/lines/:id/put-away",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        const lineId = c.req.param("id");
        const product = formText(body, "product_food_id").trim();
        const locationId = formText(body, "location_id");
        const amount = formOptionalNumber(body, "put_away_amount");
        try {
            await unwrap(
                webApi(c).POST(
                    "/api/v1/kitchen/grocery-lines/{line_id}/put-away",
                    {
                        params: { path: { line_id: rowId(lineId) } },
                        body: {
                            ...(locationId
                                ? { location_id: rowId(locationId) }
                                : {}),
                            ...(product
                                ? { product_food_id: rowId(product) }
                                : {}),
                            ...(amount !== undefined
                                ? { amount: jsonAmount(amount) }
                                : {}),
                        },
                    },
                ),
            );
        } catch (err) {
            return groceryFormError(c, err, undefined, {
                notFound: "Unknown grocery line.",
            });
        }
        // toast: none
        return c.redirect("/kitchen/groceries", 303);
    },
);

// The line sheet's Save and its Store and Section pull-downs: the app twin of
// `update_grocery_line`. Only the fields the sheet posted change.
groceryRoutes.post(
    "/kitchen/groceries/lines/:id/edit",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        const lineId = c.req.param("id");
        const amount = formOptionalNumber(body, "qty_amount");
        const unit = formText(body, "qty_unit").trim();
        const storeId = formText(body, "store_id").trim();
        const section = formText(body, "section").trim();
        try {
            await unwrap(
                webApi(c).PATCH("/api/v1/kitchen/grocery-lines/{line_id}", {
                    params: { path: { line_id: rowId(lineId) } },
                    body: {
                        ...(amount !== undefined
                            ? { amount: jsonAmount(amount) }
                            : {}),
                        ...(unit ? { unit } : {}),
                        // A note posted blank is removed; one not posted stays.
                        ...("note" in body
                            ? { note: formText(body, "note") }
                            : {}),
                        ...(storeId ? { store_id: rowId(storeId) } : {}),
                        ...(section ? { section } : {}),
                    },
                }),
            );
        } catch (err) {
            // A line already gone: nothing to change.
            if (isApiStatus(err, 404)) {
                // toast: none
                return c.redirect(groceryReturnTo(body), 303);
            }
            return groceryFormError(c, err, undefined, {
                openLineId: lineId,
                returnTo: groceryReturnTo(body),
            });
        }
        // toast: none
        return c.redirect(groceryReturnTo(body), 303);
    },
);

// Delete one line (the row's ⋯ and its swipe): `delete_grocery_line`'s twin.
groceryRoutes.post(
    "/kitchen/groceries/lines/:id/delete",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        // No line goes by an id that is not a uuid (c3cb1483 answered 500).
        if (!isUuid(c.req.param("id"))) return c.text("Not Found", 404);
        try {
            await unwrapEmpty(
                webApi(c).DELETE("/api/v1/kitchen/grocery-lines/{line_id}", {
                    params: { path: { line_id: c.req.param("id") } },
                }),
            );
        } catch (err) {
            // A line that is already gone is the same answer; a refusal (409, a
            // race lost to another write) shows in place.
            if (!isApiStatus(err, 404)) {
                return groceryFormError(c, err, undefined, {
                    returnTo: groceryReturnTo(body),
                });
            }
        }
        // toast: none
        return c.redirect(groceryReturnTo(body), 303);
    },
);
