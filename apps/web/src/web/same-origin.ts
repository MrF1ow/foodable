import type { Context } from "hono";
import { getBaseUrl } from "../view/lib/url.js";

/**
 * Whether a state-changing POST came from this origin's own page. A browser
 * sends `Sec-Fetch-Site` and `Origin` on every form post; either one naming
 * another site is a refusal. Under the app's `no-referrer` policy the browser
 * sends `Origin: null` on its own form posts, so a null origin passes only when
 * `Sec-Fetch-Site` says `same-origin`. A post with neither header (an old
 * browser, curl) is let through: the session cookie is `SameSite=Lax`, so a
 * cross-site form never carries it.
 */
export function isSameOriginPost(c: Context): boolean {
    const site = c.req.header("sec-fetch-site");
    if (site != null && site !== "same-origin" && site !== "none") return false;
    const origin = c.req.header("origin");
    if (origin == null) return true;
    if (origin === "null") return site === "same-origin";
    let host: string;
    try {
        host = new URL(origin).host;
    } catch {
        return false;
    }
    return host !== "" && host === new URL(getBaseUrl(c)).host;
}
