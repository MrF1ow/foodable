/**
 * Kitchen › Usuals › Add a usual. Three ways in, one sheet: a scanned barcode
 * resolves here and asks "What is it?", a search result or a scanned plain
 * food is added as it is, and Type it takes a name and its macros. The api
 * does the work (`/api/v1/foods/barcodes/{barcode}`, `/api/v1/foods/usuals`);
 * these routes read the form, call it and put the answer back in the sheet.
 * Looking a code up writes nothing: a product new to the household is made
 * when the person confirms the usual (the POST).
 *
 * Success is a 303 to Usuals (the store chip kept) with a toast. A refusal
 * re-renders the page at 400 with the sheet open on the step it came from, the
 * values kept and the message under the input it names.
 */
import { Hono, type Context } from "hono";
import type { ApiSchemas } from "@foodable/contract";
import {
    ApiCallError,
    firstErrorMessage,
    unwrap,
    unwrapEmpty,
    webApi,
} from "../api.js";
import { formText } from "../form.js";
import { formNumber, isUuid } from "../kitchen-api.js";
import {
    renderUsualProductsListPage,
    type UsualAddRequest,
} from "../loaders.js";
import { requireMember } from "../middleware.js";
import { safeReturnPath } from "../usual-products-path.js";

export const usualAddRoutes = new Hono();

const LIST = "/kitchen/usuals";

type Body = Record<string, string | File | (string | File)[]>;

/** The store chip a page was on, read back from its return path. */
function storeOf(path: string): string | undefined {
    const store = new URL(path, "http://foodable.local").searchParams.get(
        "store",
    );
    return store && store.trim() !== "" ? store : undefined;
}

/** No food goes by an id that is not a uuid: refused before the api sees it. */
class UnknownFoodId extends Error {
    constructor() {
        super("Unknown food.");
    }
}

/**
 * The sentence and the input a refusal is about: the api's 422 (`detail`, and
 * `field` when it names one) or 409 (a write that lost a race to another one
 * made at once: "… Try again."), "Unknown food." for a food that is not there.
 * Anything else is null: the caller rethrows it for the app's handler.
 */
function refusal(
    err: unknown,
): { message: string; field: string | null } | null {
    if (err instanceof UnknownFoodId)
        return { message: err.message, field: null };
    if (!(err instanceof ApiCallError)) return null;
    if (err.status === 404) return { message: "Unknown food.", field: null };
    if (err.status !== 409 && err.status !== 422) return null;
    const field = (err.problem as { field?: unknown } | null)?.field;
    return {
        message:
            err.detail ?? firstErrorMessage(err) ?? "Could not add that usual.",
        field: typeof field === "string" ? field : null,
    };
}

async function reply(
    c: Context,
    returnTo: string,
    add: UsualAddRequest,
    status: 200 | 400,
) {
    const page = await renderUsualProductsListPage(c, {
        storeFilter: storeOf(returnTo),
        add,
    });
    return c.html(page.html, page.status === 200 ? status : page.status);
}

const PURCHASE_FIELDS = ["usual_store_id", "usual_amount", "usual_unit"];

/** The store and amount the person picked, kept for a re-render. */
function purchaseValues(body: Body): Record<string, string> {
    const values: Record<string, string> = {};
    for (const name of PURCHASE_FIELDS) values[name] = formText(body, name);
    return values;
}

/**
 * Store and amount, as the sheet posts them. Each part is sent only when it was
 * picked, so a part left blank keeps what an existing usual already has (the
 * sheet is for adding: it never clears a store or an amount).
 */
function purchaseFromBody(body: Body): {
    usual_store_id?: string;
    usual_amount?: { amount: number | null; unit: string | null };
} {
    const store = formText(body, "usual_store_id").trim();
    const amount = formText(body, "usual_amount").trim();
    const unit = formText(body, "usual_unit").trim();
    return {
        ...(store !== "" ? { usual_store_id: store } : {}),
        ...(amount !== "" || unit !== ""
            ? {
                  usual_amount: {
                      amount: formNumber(amount),
                      unit: unit === "" ? null : unit,
                  },
              }
            : {}),
    };
}

type Scan =
    | { kind: "invalid"; code: string }
    | {
          kind: "miss";
          code: string;
          lookupFailed: boolean;
      }
    | {
          kind: "found";
          code: string;
          productId: string;
          preview?: {
              name: string;
              brand: string | null;
              matchId?: string | null;
          };
      };

/**
 * What a scanned code is (the api, read only): a product the household already
 * has, else Open Food Facts' product (`productId` "", made by the POST). A miss
 * and an outage both land on Type it.
 */
async function resolveScan(c: Context, raw: string): Promise<Scan> {
    let scan: ApiSchemas["BarcodeLookup"];
    try {
        scan = await unwrap(
            webApi(c).GET("/api/v1/foods/barcodes/{barcode}", {
                params: { path: { barcode: raw } },
            }),
        );
    } catch (err) {
        if (
            err instanceof ApiCallError &&
            err.status === 422 &&
            (err.problem as { field?: unknown } | null)?.field === "barcode"
        ) {
            return { kind: "invalid", code: raw };
        }
        throw err;
    }
    if (scan.outcome === "food" && scan.food_id) {
        return { kind: "found", code: scan.barcode, productId: scan.food_id };
    }
    if (scan.outcome === "product") {
        return {
            kind: "found",
            code: scan.barcode,
            productId: "",
            preview: {
                name: scan.name ?? "",
                brand: scan.brand,
                matchId: scan.match_id,
            },
        };
    }
    return {
        kind: "miss",
        code: scan.barcode,
        lookupFailed: scan.outcome === "lookup_failed",
    };
}

usualAddRoutes.get(
    "/kitchen/usuals/add/barcode/:code",
    requireMember,
    async (c) => {
        const store = c.req.query("store");
        const returnTo = store
            ? `${LIST}?store=${encodeURIComponent(store)}`
            : LIST;
        let scan: Scan;
        try {
            scan = await resolveScan(c, c.req.param("code"));
        } catch (err) {
            // A refusal from the catalog (a name that is taken, say) shows in
            // the sheet instead of failing the page.
            const shown = refusal(err);
            if (!shown) throw err;
            return reply(c, returnTo, { tab: "scan", error: shown }, 400);
        }
        if (scan.kind === "found") {
            return reply(
                c,
                returnTo,
                {
                    tab: "scan",
                    scan: { ...scan, query: c.req.query("fq") ?? "" },
                },
                200,
            );
        }
        return reply(
            c,
            returnTo,
            {
                tab: scan.kind === "miss" ? "type" : "scan",
                scan,
            },
            scan.kind === "invalid" ? 400 : 200,
        );
    },
);

/** Scan → What is it? confirms here; Search adds a plain food as it is. */
usualAddRoutes.post("/kitchen/usuals/add/product", requireMember, async (c) => {
    const body = (await c.req.parseBody()) as Body;
    const returnTo = safeReturnPath(formText(body, "return_to"), LIST);
    const productId = formText(body, "product_id").trim();
    const scanCode = formText(body, "scan_code").trim();
    const choice = formText(body, "food_choice").trim();
    const newName = formText(body, "new_food_name");
    const fromSearch = formText(body, "via") === "search";
    const foodId = choice !== "" && choice !== "new" ? choice : null;
    try {
        // No product id: the scanned code's product, made now if new.
        const byCode = productId === "" && scanCode !== "" && !fromSearch;
        if ((!byCode && !isUuid(productId)) || (foodId && !isUuid(foodId))) {
            throw new UnknownFoodId();
        }
        await unwrap(
            webApi(c).POST("/api/v1/foods/usuals", {
                body: {
                    from_product: {
                        ...(byCode
                            ? { barcode: scanCode }
                            : { product_id: productId }),
                        food_id: foodId,
                        new_food_name: choice === "new" ? newName : null,
                        new_food: choice === "new",
                        ...purchaseFromBody(body),
                    },
                },
            }),
        );
    } catch (err) {
        const shown = refusal(err);
        if (!shown) throw err;
        if (fromSearch) {
            return reply(
                c,
                returnTo,
                { tab: "search", search: formText(body, "q"), error: shown },
                400,
            );
        }
        // The write was undone: a product it would have made is a preview again.
        const again = productId === "" ? await resolveScan(c, scanCode) : null;
        return reply(
            c,
            returnTo,
            {
                tab: "scan",
                scan: {
                    kind: "found",
                    code: scanCode,
                    productId,
                    ...(again?.kind === "found"
                        ? { productId: again.productId, preview: again.preview }
                        : {}),
                    choice: choice === "" ? undefined : choice,
                    newName,
                    purchase: purchaseValues(body),
                },
                error: shown,
            },
            400,
        );
    }
    // toast: none
    return c.redirect(returnTo, 303);
});

const TYPE_FIELDS = [
    "name",
    "basis",
    "serving_amount",
    "serving_unit",
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "barcode",
    "usual_store_id",
    "usual_amount",
    "usual_unit",
] as const;

/** Type it: a name and its four macros make a food and its usual. */
usualAddRoutes.post("/kitchen/usuals/add/manual", requireMember, async (c) => {
    const body = (await c.req.parseBody()) as Body;
    const returnTo = safeReturnPath(formText(body, "return_to"), LIST);
    const basis = formText(body, "basis");
    const perServing = basis === "per_serving";
    try {
        await unwrap(
            webApi(c).POST("/api/v1/foods/usuals", {
                body: {
                    by_hand: {
                        name: formText(body, "name"),
                        basis,
                        // The serving counts only for "per serving".
                        serving_amount: perServing
                            ? formText(body, "serving_amount")
                            : null,
                        serving_unit: perServing
                            ? formText(body, "serving_unit")
                            : null,
                        calories: formText(body, "calories"),
                        protein_g: formText(body, "protein_g"),
                        carbs_g: formText(body, "carbs_g"),
                        fat_g: formText(body, "fat_g"),
                        barcode: formText(body, "barcode").trim() || null,
                        ...purchaseFromBody(body),
                    },
                },
            }),
        );
    } catch (err) {
        const shown = refusal(err);
        if (!shown) throw err;
        const values: Record<string, string> = {};
        for (const name of TYPE_FIELDS) values[name] = formText(body, name);
        return reply(
            c,
            returnTo,
            { tab: "type", type: { values }, error: shown },
            400,
        );
    }
    // toast: none
    return c.redirect(returnTo, 303);
});

/** Takes one usual off the list: its products, its stamp and its schedule. */
usualAddRoutes.post(
    "/kitchen/usuals/:foodId/remove",
    requireMember,
    async (c) => {
        const foodId = c.req.param("foodId");
        const body = (await c.req.parseBody()) as Body;
        const returnTo = safeReturnPath(formText(body, "return_to"), LIST);
        try {
            if (!isUuid(foodId)) throw new UnknownFoodId();
            await unwrapEmpty(
                webApi(c).DELETE("/api/v1/foods/usuals/{food_id}", {
                    params: { path: { food_id: foodId } },
                }),
            );
        } catch (err) {
            const shown = refusal(err);
            if (!shown) throw err;
            const page = await renderUsualProductsListPage(c, {
                error: shown.message,
                storeFilter: storeOf(returnTo),
            });
            return c.html(page.html, 400);
        }
        // toast: none
        return c.redirect(returnTo, 303);
    },
);
