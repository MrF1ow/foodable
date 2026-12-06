// The OAuth and sign-in paths the api owns (I15, Q42, Q43), and the export
// downloads (P13), when a request for one reaches the web.
//
// Caddy sends `/register`, `/authorize`, `/approve`, `/token` and `/exports/*`
// to the api, so on the reference deploy the web never sees them. A setup
// without those routes (the web's image alone with `API_URL`, as the
// foodable-test local stack runs it, or a proxy without the Caddyfile) would
// otherwise reach the web, which no longer signs anyone in (it keeps no session
// and never mints `nm_site`, so a sign-in there could only loop back to the
// sign-in page) and no longer holds the export archives (Settings › Export
// would redirect to a 404). The web hands each such request to the api as it
// came (the method, query, body and credentials, plus the visitor's address
// and scheme as every web call names them) and relays the api's answer as it
// streams: its status, body, redirect and every `Set-Cookie`.
import type { Context } from "hono";
import { apiBaseUrl, boundedFetch, visitorIp, visitorProto } from "./api.js";

/** The OAuth paths the api answers for the web (Caddy's `@api` OAuth routes). */
export const HANDED_OFF_PATHS = [
    "/register",
    "/authorize",
    "/approve",
    "/token",
] as const;

/**
 * An export link (`/exports/<token>`). Its token is a bearer secret, so the
 * access log redacts it (`SECRET_PATH_PREFIXES` in net.ts).
 */
export const EXPORT_DOWNLOAD_PATH = "/exports/:token";

/**
 * The method each path is handed off on: the ones 767f9128's OAuth router and
 * d3bb0311's export router answered (HEAD rides on GET). Any other method falls
 * through to the web's plain 404, as it did there, so a person never sees the
 * api's 405 problem+json.
 */
export const HANDED_OFF_ROUTES: ReadonlyArray<
    readonly [
        "GET" | "POST",
        (typeof HANDED_OFF_PATHS)[number] | typeof EXPORT_DOWNLOAD_PATH,
    ]
> = [
    ["POST", "/register"],
    ["GET", "/authorize"],
    ["POST", "/approve"],
    ["POST", "/token"],
    ["GET", EXPORT_DOWNLOAD_PATH],
];

// What the browser or agent sent that the api reads.
const FORWARDED = [
    "accept",
    "authorization",
    "content-type",
    "cookie",
    "origin",
    "referer",
    "user-agent",
    "x-request-id",
] as const;

// Not relayed: framing the web's own answer sets, the decoded encoding, and
// CORS and `Vary`, which the web's own middleware answers for every path (the
// api's `Vary: Origin` is the same CORS answer; relayed, it would say it twice).
const NOT_RELAYED = new Set([
    "connection",
    "content-encoding",
    "content-length",
    "keep-alive",
    "set-cookie",
    "transfer-encoding",
    "vary",
]);

/** The api's answer to this request, relayed as the browser's. */
export async function handOffToApi(c: Context): Promise<Response> {
    const url = new URL(c.req.url);
    const headers = new Headers();
    for (const name of FORWARDED) {
        const value = c.req.header(name);
        if (value) headers.set(name, value);
    }
    headers.set("x-foodable-client-ip", visitorIp(c));
    headers.set("x-foodable-client-proto", visitorProto(c));
    const method = c.req.method;
    const body =
        method === "GET" || method === "HEAD"
            ? undefined
            : await c.req.arrayBuffer();
    const res = await boundedFetch(
        `${apiBaseUrl()}${url.pathname}${url.search}`,
        { method, headers, body, redirect: "manual" },
    );
    const relayed = new Headers();
    res.headers.forEach((value, name) => {
        if (NOT_RELAYED.has(name) || name.startsWith("access-control-")) {
            return;
        }
        relayed.set(name, value);
    });
    for (const cookie of res.headers.getSetCookie()) {
        relayed.append("set-cookie", cookie);
    }
    // Streamed, not buffered: an export archive reaches the browser as the api
    // writes it. The time limit covers only the api's first answer.
    if (method === "HEAD") await res.body?.cancel();
    const payload = method === "HEAD" ? null : res.body;
    return new Response(payload, { status: res.status, headers: relayed });
}
