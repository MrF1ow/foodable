import { isIP } from "node:net";
import { tryDecodeURI } from "hono/utils/url";
import { normalizeIp } from "./client-ip.js";

// Coarsen a client IP before it ever reaches a log line. A full IP is personal
// data; for diagnosing traffic we only need subnet-level granularity to tell a
// single-source flood from distributed traffic — never to identify or block an
// individual. IPv4 keeps the first three octets, IPv6 the first three hextets,
// with the host portion replaced by "x". The full address is never returned.
export function maskIp(ip: string | undefined): string {
    if (!ip || ip === "unknown") return "-";
    const raw = normalizeIp(ip);
    if (!raw || raw === "unknown") return "-";
    if (isIP(raw) === 6 || raw.includes(":")) {
        const head = raw.split("::")[0]!.split(":").filter(Boolean).slice(0, 3);
        return head.length ? head.join(":") + ":x" : "-";
    }
    if (isIP(raw) === 4) {
        const octets = raw.split(".");
        if (octets.length !== 4 || octets.some((o) => o === "")) return "-";
        return `${octets[0]}.${octets[1]}.${octets[2]}.x`;
    }
    return "-";
}

/**
 * The path the router matches: Hono's own decode of the request path
 * (`getPath` in hono/utils/url), reproduced here because a raw path with
 * "%73" for "s" reaches the share page too. One decode only, with "%25" kept
 * encoded, so "%2573" stays "%2573" and routes nowhere; a malformed escape
 * decodes piecewise instead of throwing.
 */
function routedPath(pathname: string): string {
    if (!pathname.includes("%")) return pathname;
    return tryDecodeURI(
        pathname.includes("%25") ? pathname.replace(/%25/g, "%2525") : pathname,
    );
}

/**
 * Paths whose next segment is a bearer secret or a sign-in handle: everything
 * after the prefix is dropped from a log line. The api's
 * `core/log_paths.py` keeps the same list (a test holds the two in step): the
 * first two are the web's own pages, a share view carries the share link's
 * token on the web's way to the api, and a login session's id is the handle of
 * a pending sign-in.
 */
export const SECRET_PATH_PREFIXES: readonly (readonly string[])[] = [
    ["exports"],
    ["s"],
    ["api", "v1", "recipes", "share-views"],
    ["auth", "login-sessions"],
];

/**
 * Strip export download tokens, share link tokens and sign-in handles before a
 * path hits a log line. A share token is the whole credential for a public page.
 * The match runs on the path the router sees, so a percent-encoded spelling of
 * the first segment ("/%73/<token>") is redacted like "/s/<token>".
 */
export function redactPathForAccessLog(pathname: string): string {
    // Collapse repeated slashes and ignore case before matching, so
    // "//exports/<token>" or "/Exports/<token>" never logs the token either
    // (the router is stricter than this; over-redacting costs nothing).
    let routed: string;
    try {
        routed = routedPath(pathname);
    } catch {
        // Not reachable with Hono's decoder, which never throws; if a future
        // one does, a path we cannot read is a path we do not print.
        return "/[redacted]";
    }
    const parts = routed
        .replace(/\/{2,}/g, "/")
        .split("/")
        .slice(1);
    const lowered = parts.map((p) => p.toLowerCase());
    for (const prefix of SECRET_PATH_PREFIXES) {
        if (
            prefix.every((segment, i) => lowered[i] === segment) &&
            parts.slice(prefix.length).join("/") !== ""
        ) {
            return `/${prefix.join("/")}/[redacted]`;
        }
    }
    return pathname;
}

/**
 * A text safe to print: every http(s) URL in it keeps its origin and loses
 * whatever follows a secret path prefix, and its query (a sign-in handle rides
 * `?ls=`). For an error a fetch threw, which names the URL it could not reach.
 */
export function redactUrlsInText(text: string): string {
    return text.replace(/https?:\/\/[^\s"'<>]+/gi, (raw) => {
        let url: URL;
        try {
            url = new URL(raw);
        } catch {
            return "[redacted url]";
        }
        return `${url.origin}${redactPathForAccessLog(url.pathname)}${url.search ? "?[redacted]" : ""}`;
    });
}
