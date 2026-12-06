// What the person sees when an api call fails and the route did not answer it
// itself (Q11, Q42, I5). The app's error handler (`index.ts`) asks this first.
//
// - 401: the session ended between the guard's `/me` and this call. A GET gets
//   the sign-in page; any other method gets it as a 401, so Turbo renders it in
//   place of the form (docs/agents/web-app.md).
// - 403 `no_household`: the no-household gate; any other 403: Not allowed, with
//   the api's reason when it gave one.
// - 404: the Not found gate.
// - 409, 422 and the other 4xx: the Not allowed gate with the api's sentence,
//   as a 4xx Turbo renders in place. Forms answer their own expected codes
//   first, the way they answered before the api (routes/settings.ts,
//   routes/household.ts); this is the floor under them.
// - Anything else (a 5xx, an api that is down or past `API_TIMEOUT_MS`): the
//   app's error page, never a JSON body.
import type { Context } from "hono";
import { ApiCallError, ApiUnavailableError, firstErrorMessage } from "./api.js";
import {
    forbiddenDashboardHtml,
    notAllowedHtml,
    notFoundHtml,
    unavailableHtml,
} from "./gates.js";
import { siteLoginPage } from "./login.js";

/** The page for an api failure, or null when `err` is not one. */
export async function apiFailureResponse(
    c: Context,
    err: unknown,
): Promise<Response | null> {
    if (err instanceof ApiUnavailableError) {
        // Never the fetch error itself: it names the api URL, and a share read's
        // or a sign-in page's carries a token or a sign-in handle (api.ts).
        console.error(`web: ${err.logText}`);
        return c.html(unavailableHtml(), err.reason === "timeout" ? 504 : 502);
    }
    if (!(err instanceof ApiCallError)) return null;
    const { status } = err;
    if (status === 401) {
        try {
            return await siteLoginPage(c);
        } catch (again) {
            return (await apiFailureResponse(c, again)) ?? errorPage(c, err);
        }
    }
    if (status === 403) {
        return err.code === "no_household"
            ? c.html(forbiddenDashboardHtml(), 403)
            : c.html(notAllowedHtml(err.detail ?? undefined), 403);
    }
    if (status === 404) return c.html(notFoundHtml(), 404);
    if (status >= 400 && status < 500) {
        const message = err.detail ?? firstErrorMessage(err) ?? undefined;
        return c.html(notAllowedHtml(message), status === 409 ? 409 : 400);
    }
    return errorPage(c, err);
}

function errorPage(c: Context, err: ApiCallError): Response {
    console.error(`web: ${err.message}`);
    return c.html(unavailableHtml(), 502);
}
