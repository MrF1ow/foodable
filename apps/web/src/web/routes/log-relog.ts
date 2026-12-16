import type { Context } from "hono";
import type { ApiSchemas } from "@foodable/contract";
import { unwrap, webApi } from "../api.js";
import { rowId } from "../kitchen-api.js";

/**
 * A past meal logged again (Again on Today): the api re-snapshots each food
 * line from the catalog as it is now and keeps a line whose food or recipe is
 * gone as it was logged. `date` is the page's day; `submitKey` names the
 * rendered form, so a second tap on it logs nothing more.
 */
export function logMealAgain(
    c: Context,
    mealId: string,
    input: { date: string; submitKey: string },
): Promise<ApiSchemas["MealWritten"]> {
    return unwrap(
        webApi(c).POST("/api/v1/nutrition/meals/{meal_id}/again", {
            params: { path: { meal_id: rowId(mealId) } },
            body: { date: input.date, submit_key: input.submitKey },
        }),
    );
}
