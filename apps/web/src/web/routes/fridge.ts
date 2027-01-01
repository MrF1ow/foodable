// Kitchen › Fridge: the page and its sheet's forms, on the api
// (`/api/v1/kitchen/fridge-items`). A refusal the form answers in place (the
// api's 409 or 422, or a 404 it names) redraws the page with the sentence and
// the sheet open, as a 400; "did you mean" is a 409 with its question; every
// other api failure goes to the app's handler (`api-failure.ts`).
import { Hono, type Context } from "hono";
import { renderFridgeInventoryPage } from "../loaders.js";

import { formAmount, formText } from "../form.js";
import { requireMember, requireSiteUser } from "../middleware.js";
import { redirectWithToast } from "../components/toast.js";
import { safeReturnPath } from "../usual-products-path.js";
import { buildDidYouMeanModal } from "../components/did-you-mean.js";
import { fridgeItemRetryFields, manualOnSimilar } from "../form.js";
import { unwrap, unwrapEmpty, webApi } from "../api.js";
import {
    formRefusal,
    jsonAmount,
    rowId,
    similarFoodsErrorOf,
} from "../kitchen-api.js";

export const fridgeRoutes = new Hono();

// What each form said for an item that is gone (the api's 404), as before.
const GONE = "That item is no longer in the fridge.";
const UNKNOWN = "Unknown fridge item.";

async function fridgeFormError(
    c: Context,
    err: unknown,
    openModalId?: string,
    opts?: { openItemId?: string },
    notFound: string = GONE,
) {
    const message = formRefusal(err, "Could not update the fridge.", notFound);
    const page = await renderFridgeInventoryPage(
        c,
        message,
        openModalId,
        undefined,
        opts,
    );
    return c.html(page.html, page.status === 200 ? 400 : page.status);
}

function fridgeReturnTo(body: Record<string, string | File>) {
    return safeReturnPath(formText(body, "return_to"), "/kitchen/fridge");
}

fridgeRoutes.get("/kitchen/fridge", requireSiteUser, async (c) => {
    const page = await renderFridgeInventoryPage(
        c,
        undefined,
        undefined,
        undefined,
        {
            openItemId: c.req.query("item"),
            openAdd: c.req.query("add") === "1",
        },
    );
    return c.html(page.html, page.status);
});

fridgeRoutes.get(
    "/kitchen/fridge/items/:id/sheet",
    requireMember,
    async (c) => {
        const page = await renderFridgeInventoryPage(
            c,
            undefined,
            undefined,
            undefined,
            {
                sheetItemId: c.req.param("id"),
            },
        );
        return c.html(page.html, page.status, { "Cache-Control": "no-store" });
    },
);

fridgeRoutes.post("/kitchen/fridge/items", requireMember, async (c) => {
    const body = await c.req.parseBody();
    const locationId = formText(body, "location_id");
    const kind = formText(body, "kind") === "supply" ? "supply" : "food";
    const foodId = formText(body, "food_id");
    const barcode = formText(body, "barcode");
    const unit = formText(body, "qty_unit");
    const aliasName =
        kind !== "supply" &&
        foodId.trim() &&
        formText(body, "remember_alias") === "1"
            ? formText(body, "alias_name")
            : "";
    // A supply by name is made without asking about similar names, as c3cb1483's
    // add passed no onSimilar for it; a food by name asks unless the sheet said new.
    const newFood =
        kind === "supply" ||
        (!foodId && !barcode && manualOnSimilar(body) === "create");
    const openModalId =
        kind === "supply"
            ? `fridge-add-supply-${locationId}`
            : `fridge-add-food-${locationId}`;
    try {
        await unwrap(
            webApi(c).POST("/api/v1/kitchen/fridge-items", {
                body: {
                    location_id: rowId(locationId),
                    kind,
                    amount: jsonAmount(formAmount(body, "qty_amount")),
                    new_food: newFood,
                    ...(unit ? { unit } : {}),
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
        const similar = kind !== "supply" ? similarFoodsErrorOf(err) : null;
        if (similar) {
            const didYouMean = buildDidYouMeanModal(
                similar,
                fridgeItemRetryFields(body),
                openModalId,
                "/kitchen/fridge/items",
            );
            if (didYouMean) {
                const page = await renderFridgeInventoryPage(
                    c,
                    undefined,
                    openModalId,
                    { didYouMean },
                );
                return c.html(page.html, 409);
            }
        }
        return fridgeFormError(c, err, openModalId);
    }
    // toast: none
    return c.redirect("/kitchen/fridge", 303);
});

fridgeRoutes.post(
    "/kitchen/fridge/items/:id/delete",
    requireMember,
    async (c) => {
        const itemId = c.req.param("id");
        try {
            await unwrapEmpty(
                webApi(c).DELETE("/api/v1/kitchen/fridge-items/{item_id}", {
                    params: { path: { item_id: rowId(itemId) } },
                }),
            );
        } catch (err) {
            return fridgeFormError(c, err, `fridge-delete-${itemId}`);
        }
        // toast: none
        return c.redirect("/kitchen/fridge", 303);
    },
);

fridgeRoutes.post("/kitchen/fridge/items/:id", requireMember, async (c) => {
    const body = await c.req.parseBody();
    const itemId = c.req.param("id");
    const returnTo = fridgeReturnTo(body as Record<string, string | File>);
    const unit = formText(body, "qty_unit");
    const locationId = formText(body, "location_id");
    try {
        await unwrap(
            webApi(c).PATCH("/api/v1/kitchen/fridge-items/{item_id}", {
                params: { path: { item_id: rowId(itemId) } },
                body: {
                    amount: jsonAmount(formAmount(body, "qty_amount")),
                    ...(unit ? { unit } : {}),
                    ...(locationId ? { location_id: rowId(locationId) } : {}),
                    // Left out of the form, the expiry stays as it is.
                    ...(Object.hasOwn(body, "expires_on")
                        ? { expires_on: formText(body, "expires_on").trim() }
                        : {}),
                },
            }),
        );
    } catch (err) {
        return fridgeFormError(c, err, `fridge-edit-${itemId}`, {
            openItemId: itemId,
        });
    }
    // toast: none
    return c.redirect(returnTo, 303);
});

fridgeRoutes.post("/kitchen/fridge/items/:id/eat", requireMember, async (c) => {
    const body = await c.req.parseBody();
    const itemId = c.req.param("id");
    const returnTo = fridgeReturnTo(body as Record<string, string | File>);
    const rawAmount = formText(body, "qty_amount").trim();
    try {
        const eaten = await unwrap(
            webApi(c).POST("/api/v1/kitchen/fridge-items/{item_id}/eat", {
                params: { path: { item_id: rowId(itemId) } },
                body:
                    rawAmount === ""
                        ? {}
                        : {
                              amount: jsonAmount(
                                  formAmount(body, "qty_amount"),
                              ),
                          },
            }),
        );
        // A per-100 ml food kept in grams with no density logs a meal
        // with no figures; say so rather than a plain success.
        if (eaten.unknown) {
            return redirectWithToast(c, returnTo, "fridge.item.eaten.unknown");
        }
    } catch (err) {
        return fridgeFormError(
            c,
            err,
            undefined,
            { openItemId: itemId },
            UNKNOWN,
        );
    }
    // toast: none
    return c.redirect(returnTo, 303);
});

fridgeRoutes.post(
    "/kitchen/fridge/items/:id/add-to-grocery",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        const itemId = c.req.param("id");
        const target = safeReturnPath(
            formText(body, "from"),
            "/kitchen/fridge",
        );
        try {
            const result = await unwrap(
                webApi(c).POST(
                    "/api/v1/kitchen/fridge-items/{item_id}/grocery-lines",
                    { params: { path: { item_id: rowId(itemId) } } },
                ),
            );
            if (!result.added) {
                return redirectWithToast(
                    c,
                    target,
                    "fridge.item.already-on-grocery",
                );
            }
        } catch (err) {
            return fridgeFormError(c, err, undefined, { openItemId: itemId });
        }
        // toast: none — the grocery list shows the new line
        return c.redirect(target, 303);
    },
);

fridgeRoutes.post(
    "/kitchen/fridge/items/:id/discard",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        const itemId = c.req.param("id");
        const returnTo = fridgeReturnTo(body as Record<string, string | File>);
        try {
            await unwrap(
                webApi(c).POST(
                    "/api/v1/kitchen/fridge-items/{item_id}/discard",
                    { params: { path: { item_id: rowId(itemId) } }, body: {} },
                ),
            );
        } catch (err) {
            return fridgeFormError(
                c,
                err,
                undefined,
                { openItemId: itemId },
                UNKNOWN,
            );
        }
        // toast: none
        return c.redirect(returnTo, 303);
    },
);

fridgeRoutes.post(
    "/kitchen/fridge/items/:id/freeze",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        const itemId = c.req.param("id");
        const returnTo = fridgeReturnTo(body as Record<string, string | File>);
        try {
            await unwrap(
                webApi(c).POST(
                    "/api/v1/kitchen/fridge-items/{item_id}/freeze",
                    {
                        params: { path: { item_id: rowId(itemId) } },
                        body: { expires_on: formText(body, "expires_on") },
                    },
                ),
            );
        } catch (err) {
            return fridgeFormError(
                c,
                err,
                undefined,
                { openItemId: itemId },
                UNKNOWN,
            );
        }
        // toast: none
        return c.redirect(returnTo, 303);
    },
);
