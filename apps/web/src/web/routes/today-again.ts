import { Hono } from "hono";
import { ApiCallError } from "../api.js";
import { formText } from "../form.js";
import { requireMember } from "../middleware.js";
import { safeReturnPath } from "../usual-products-path.js";
import { logMealAgain } from "./log-relog.js";

export const todayAgainRoutes = new Hono();

todayAgainRoutes.post("/meals/:id/again", requireMember, async (c) => {
    const id = c.req.param("id");
    const body = await c.req.parseBody();
    const returnTo = safeReturnPath(formText(body, "return_to"), "/");
    try {
        // The key names one rendered Again form, so a second tap on it (or
        // a retry) finds the first tap's meal and logs nothing; the page
        // that comes back carries a new key for the next deliberate tap.
        await logMealAgain(c, id, {
            date: formText(body, "date"),
            submitKey: formText(body, "submit_key"),
        });
        // toast: none
        return c.redirect(returnTo, 303);
    } catch (err) {
        if (err instanceof ApiCallError) {
            if (err.status === 404) return c.text("Not found", 404);
            if (err.status === 409 || err.status === 422) {
                return c.text("Could not log this meal again.", 400);
            }
        }
        throw err;
    }
});
