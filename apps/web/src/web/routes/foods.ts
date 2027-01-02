import { Hono, type Context } from "hono";
import type { ApiSchemas } from "@foodable/contract";
import { requireMember, requireSiteUser } from "../middleware.js";
import { ApiCallError, unwrap, webApi } from "../api.js";
import { formText } from "../form.js";
import { formRefusal, isUuid } from "../kitchen-api.js";
import { safeReturnPath } from "../usual-products-path.js";
import { isSafeAppBackPath } from "../settings-back.js";
import { canonicalAppPath } from "../route-map.js";
import { getBaseUrl } from "../../view/lib/url.js";
import { renderUsualProductsListPage } from "../loaders.js";
import { USUALS_V2_RETURN_TO } from "../pages/v2/kitchen-usuals.js";
import {
    loadProductBarcodeInvalidData,
    loadProductBarcodeUnknownData,
    loadProductPageData,
    productPagePath,
    renderProductBarcodeFoundPage,
    renderProductBarcodeInvalidPage,
    renderProductBarcodeUnknownPage,
    renderProductV2Page,
    PRODUCT_DEFAULT_BACK,
} from "../pages/v2/product.js";

export const foodsRoutes = new Hono();

/** Where the product screen's back button goes: an explicit `from`, else a
 *  same-origin referring page, else the fridge. The referrer must name a real
 *  page (isSafeAppBackPath): iOS Safari sends a service worker's script URL as
 *  the referrer of navigations it forwards, which made Back open /sw.js. */
function productBackHref(c: Context): string {
    const from = c.req.query("from");
    const fromPath = from?.trim() ? safeReturnPath(from, "") : "";
    if (fromPath) return fromPath;
    const referer = c.req.header("referer");
    if (referer) {
        try {
            const url = new URL(referer);
            if (url.origin === getBaseUrl(c)) {
                const path = canonicalAppPath(url.pathname);
                const isProduct =
                    path === "/foods" || /^\/foods\/[^/]+$/.test(path);
                if (!isProduct && isSafeAppBackPath(path)) return path;
            }
        } catch {
            /* ignore a malformed referer */
        }
    }
    return PRODUCT_DEFAULT_BACK;
}

// The household's foods matching the words, then Open Food Facts' (the api).
foodsRoutes.get("/api/foods/search", requireMember, async (c) => {
    const query = (c.req.query("q") ?? "").trim();
    if (!query) return c.json({ foods: [] });
    const found = await unwrap(
        webApi(c).GET("/api/v1/foods/matches", {
            params: { query: { q: query } },
        }),
    );
    return c.json({ foods: found.foods });
});

foodsRoutes.get("/foods/:id", requireSiteUser, async (c) => {
    const backHref = productBackHref(c);
    const data = await loadProductPageData(c, c.req.param("id"), backHref);
    if (!data) return c.text("Not Found", 404);
    return c.html(renderProductV2Page(data));
});

// The food at its usual store and amount, as the list's own Add does (the api).
foodsRoutes.post("/foods/:id/add-to-grocery", requireMember, async (c) => {
    const foodId = c.req.param("id");
    if (!isUuid(foodId)) return c.text("Not Found", 404);
    try {
        await unwrap(
            webApi(c).POST("/api/v1/kitchen/grocery-lines", {
                body: {
                    kind: "food",
                    food_id: foodId,
                    check_allergens: false,
                    new_food: false,
                },
            }),
        );
    } catch (err) {
        if (
            err instanceof ApiCallError &&
            (err.status === 404 ||
                (err.status === 422 && err.detail === "Unknown food."))
        ) {
            return c.text("Not Found", 404);
        }
        const message = formRefusal(err, "Could not add to the grocery list.");
        const page = await loadProductPageData(c, foodId, productBackHref(c));
        if (!page) return c.text("Not Found", 404);
        return c.html(renderProductV2Page({ ...page, error: message }), 400);
    }
    // toast: none (the product page now reads "On your list")
    return c.redirect(productPagePath(foodId), 303);
});

/** The api refused the code itself (not 8 to 14 digits): the Invalid barcode page. */
function isBadBarcode(err: unknown): boolean {
    return (
        err instanceof ApiCallError &&
        err.status === 422 &&
        (err.problem as { field?: unknown } | null)?.field === "barcode"
    );
}

async function invalidBarcodePage(c: Context, raw: string, backHref: string) {
    const page = await loadProductBarcodeInvalidData(c, raw);
    if (!page) return c.text("Not Found", 404);
    return c.html(renderProductBarcodeInvalidPage({ ...page, backHref }), 400);
}

/** The Unknown barcode page, with why when the lookup itself failed. */
async function unknownBarcodePage(
    c: Context,
    answer: { barcode: string; outcome: string; error?: string | null },
    backHref: string,
    status: 200 | 400 = 200,
) {
    const view = await loadProductBarcodeUnknownData(
        c,
        answer.barcode,
        backHref,
    );
    if (!view) return c.text("Not Found", 404);
    return c.html(
        renderProductBarcodeUnknownPage(
            answer.outcome === "lookup_failed"
                ? {
                      ...view,
                      lookupFailed: true,
                      error: answer.error ?? "Could not look up this barcode.",
                  }
                : view,
        ),
        status,
    );
}

// A scanned code: its food, else the product copy's product to add (a POST
// below; this page writes nothing), else the Unknown barcode page.
foodsRoutes.get("/foods/by-barcode/:code", requireMember, async (c) => {
    const raw = c.req.param("code");
    const backHref = productBackHref(c);
    let looked: ApiSchemas["BarcodeLookup"];
    try {
        looked = await unwrap(
            webApi(c).GET("/api/v1/foods/barcodes/{barcode}", {
                params: { path: { barcode: raw } },
            }),
        );
    } catch (err) {
        if (isBadBarcode(err)) return invalidBarcodePage(c, raw, backHref);
        throw err;
    }
    if (looked.outcome === "food" && looked.food_id) {
        // toast: none (scanner hand-off lands on the product page)
        return c.redirect(productPagePath(looked.food_id), 303);
    }
    if (looked.outcome === "product") {
        const view = await loadProductBarcodeUnknownData(
            c,
            looked.barcode,
            backHref,
        );
        if (!view) return c.text("Not Found", 404);
        return c.html(
            renderProductBarcodeFoundPage({
                chrome: view.chrome,
                barcode: looked.barcode,
                name: looked.name ?? "",
                brand: looked.brand,
                backHref,
            }),
        );
    }
    return unknownBarcodePage(c, looked, backHref);
});

// Add to my foods: the code's food, made from the product copy when new.
foodsRoutes.post("/foods/by-barcode/:code/add", requireMember, async (c) => {
    const raw = c.req.param("code");
    const backHref = productBackHref(c);
    let opened: ApiSchemas["BarcodeOpened"];
    try {
        opened = await unwrap(
            webApi(c).POST("/api/v1/foods/barcode-opens", {
                body: { barcode: raw },
            }),
        );
    } catch (err) {
        if (isBadBarcode(err)) return invalidBarcodePage(c, raw, backHref);
        throw err;
    }
    if (opened.outcome === "food" && opened.food_id) {
        // toast: none (the product page is the confirmation)
        return c.redirect(productPagePath(opened.food_id), 303);
    }
    return unknownBarcodePage(c, opened, backHref, 400);
});

// An unknown code filed under a food named by hand (the api); the food the code
// already names wins.
foodsRoutes.post("/foods/by-barcode/:code", requireMember, async (c) => {
    const raw = c.req.param("code");
    const backHref = productBackHref(c);
    const body = await c.req.parseBody();
    try {
        const added = await unwrap(
            webApi(c).POST("/api/v1/foods/barcode-foods", {
                body: { barcode: raw, name: formText(body, "name") },
            }),
        );
        // toast: none (the product page is the confirmation)
        return c.redirect(productPagePath(added.food_id), 303);
    } catch (err) {
        if (isBadBarcode(err)) return invalidBarcodePage(c, raw, backHref);
        const message = formRefusal(err, "Could not add food.");
        const view = await loadProductBarcodeUnknownData(
            c,
            normalizedOrRaw(raw),
            backHref,
        );
        if (!view) return c.text("Not Found", 404);
        return c.html(
            renderProductBarcodeUnknownPage({ ...view, error: message }),
            400,
        );
    }
});

/** The code as its digits, for the page that names it (the api took it so). */
function normalizedOrRaw(raw: string): string {
    return raw.replace(/[^0-9]/g, "");
}

/**
 * What the Restock sheet posts. It always posts the whole form, so an
 * unchecked box means off and a blank low level means the default. The "Add
 * when it runs low" switch is not here: it is a field of the edit sheet and
 * posts to the edit handler.
 */
function restockSchedule(body: Parameters<typeof formText>[0]) {
    const schedule = formText(body, "restock_schedule").trim();
    return {
        restock_schedule: schedule,
        restock_every_weeks:
            schedule === "every_n_weeks"
                ? formText(body, "restock_every_weeks")
                : null,
        restock_paused: formText(body, "restock_paused") === "1",
        restock_low_level: formText(body, "restock_low_level"),
    };
}

foodsRoutes.post(
    "/kitchen/usuals/:foodId/schedule",
    requireMember,
    async (c) => {
        const foodId = c.req.param("foodId");
        const body = await c.req.parseBody();
        const returnTo = safeReturnPath(
            formText(body, "return_to"),
            USUALS_V2_RETURN_TO,
        );
        let error: string | null = null;
        if (!isUuid(foodId)) error = "Unknown food.";
        else {
            try {
                await unwrap(
                    webApi(c).PUT(
                        "/api/v1/foods/foods/{food_id}/restock-schedule",
                        {
                            params: { path: { food_id: foodId } },
                            body: restockSchedule(body),
                        },
                    ),
                );
            } catch (err) {
                error = formRefusal(
                    err,
                    "Could not save the schedule.",
                    "Unknown food.",
                );
            }
        }
        if (error !== null) {
            const page = await renderUsualProductsListPage(c, {
                error,
                openFoodId: foodId,
                openRestock: true,
                storeFilter:
                    new URL(returnTo, "http://local").searchParams.get(
                        "store",
                    ) ?? undefined,
            });
            return c.html(page.html, page.status === 200 ? 400 : page.status);
        }
        // Back to the usual's edit sheet, which the Restock sheet sits in.
        const url = new URL(returnTo, "http://local");
        url.searchParams.set("food", foodId);
        // toast: none
        return c.redirect(`${url.pathname}${url.search}`, 303);
    },
);
