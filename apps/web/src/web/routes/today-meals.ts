import { Hono, type Context } from "hono";
import {
    ApiCallError,
    firstErrorMessage,
    refusedRequestField,
    unwrap,
    webApi,
} from "../api.js";
import { formText } from "../form.js";
import { rowId } from "../kitchen-api.js";
import { renderDashboardPage } from "../loaders.js";
import { requireMember } from "../middleware.js";
import { safeReturnPath } from "../usual-products-path.js";
import { dateInTz } from "../../view/lib/tz.js";

export const todayMealsRoutes = new Hono();

async function todayEditError(
    c: Context,
    mealId: string,
    error: string,
    member?: string,
    date?: string,
) {
    const page = await renderDashboardPage(
        c,
        member,
        undefined,
        undefined,
        date,
        { openEditMealId: mealId, editError: error },
    );
    return { html: page.html, status: 400 as const };
}

/**
 * The day a sheet re-render opens on when the form sent none: the meal's own
 * date in UTC, as the edit route always read it. Undefined (today) when the
 * meal cannot be read.
 */
async function mealUtcDay(
    c: Context,
    mealId: string,
): Promise<string | undefined> {
    try {
        const meal = await unwrap(
            webApi(c).GET("/api/v1/nutrition/meals/{meal_id}", {
                params: { path: { meal_id: rowId(mealId) } },
            }),
        );
        return dateInTz(meal.logged_at, "UTC");
    } catch (err) {
        if (err instanceof ApiCallError) return undefined;
        throw err;
    }
}

/** Each `item_amount_<id>` field as typed (the api reads them as `Number` does). */
function itemAmountsOf(
    body: Record<string, string | File | (string | File)[]>,
): Record<string, string> {
    const out: Record<string, string> = {};
    for (const key of Object.keys(body)) {
        if (!key.startsWith("item_amount_")) continue;
        out[key.slice("item_amount_".length)] = formText(body, key);
    }
    return out;
}

const EDIT_FAILED = "Could not save this meal.";

/**
 * The sentence the edit sheet shows for a refusal the api answers in place: a
 * 422 in the sheet's words, a 409 for a twin meal or a lost lock race ("Someone
 * else changed this at the same time. Try again."). A field the api's request
 * check refused (a NUL in `date`) is not the person's doing: the sheet's own
 * "Could not save this meal.".
 */
export function editRefusal(err: ApiCallError): string | null {
    if (err.status === 409 || err.status === 422) {
        if (refusedRequestField(err)) return EDIT_FAILED;
        return err.detail ?? firstErrorMessage(err) ?? EDIT_FAILED;
    }
    return null;
}

todayMealsRoutes.post("/meals/:id/edit", requireMember, async (c) => {
    const id = c.req.param("id");
    const body = await c.req.parseBody({ all: true });
    const returnTo = safeReturnPath(formText(body, "return_to"), "/");
    const memberQuery = new URL(returnTo, "http://local").searchParams.get(
        "member",
    );
    // The page's day, only to reopen the sheet on it after a refusal: the
    // sheet changes the slot, the time and the amounts, never the day.
    const day = formText(body, "date");
    try {
        await unwrap(
            webApi(c).POST("/api/v1/nutrition/meals/{meal_id}/sheet-edit", {
                params: { path: { meal_id: rowId(id) } },
                body: {
                    meal_type: formText(body, "meal_type"),
                    logged_time: formText(body, "logged_time"),
                    item_amounts: itemAmountsOf(body),
                    // Absent and blank both read 0 (`Number("")`), as the
                    // form's own check always did.
                    servings: formText(body, "servings"),
                },
            }),
        );
        // toast: none
        return c.redirect(returnTo, 303);
    } catch (err) {
        if (!(err instanceof ApiCallError)) throw err;
        if (err.status === 404) return c.text("Not found", 404);
        const message = editRefusal(err);
        if (message == null) throw err;
        const page = await todayEditError(
            c,
            id,
            message,
            memberQuery ?? undefined,
            day || (await mealUtcDay(c, id)),
        );
        return c.html(page.html, page.status);
    }
});

todayMealsRoutes.post("/meals/:id/delete", requireMember, async (c) => {
    const id = c.req.param("id");
    const body = await c.req.parseBody();
    const returnTo = safeReturnPath(formText(body, "return_to"), "/");
    // Delete this and later (a batch meal's ⋯) posts `scope=following`. The
    // scope goes to the api as typed: it checks it (one or following) and
    // deletes the meal and every later one of its batch under one lock.
    const scope = formText(body, "scope") as "one" | "following" | "";
    try {
        await unwrap(
            webApi(c).DELETE("/api/v1/nutrition/meals/{meal_id}", {
                params: {
                    path: { meal_id: rowId(id) },
                    ...(scope ? { query: { scope } } : {}),
                },
            }),
        );
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 404) {
            return c.text("Not found", 404);
        }
        throw err;
    }
    // toast: none
    return c.redirect(returnTo, 303);
});
