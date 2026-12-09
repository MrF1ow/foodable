// The typed client for the api, over the types generated from openapi.json.
//
// `bun run contract:gen` regenerates openapi.json and schema.d.ts; CI fails when
// either is stale. This file is the only hand-written part of the package.

import createClient, { type Client } from "openapi-fetch";
import type { components, paths } from "./schema.d.ts";

/** The body of every error answer: RFC 9457 problem+json plus our stable `code`. */
export type ApiProblem = components["schemas"]["Problem"];

/** Every response and request body the api names, by schema name. */
export type ApiSchemas = components["schemas"];

/** One of the codes in the api's registry (`core/errors.py`). */
export type ApiErrorCode = components["schemas"]["Code"];

export type ApiClientOptions = {
    /** The api's internal address (`API_URL`), no trailing slash. */
    baseUrl: string;
    /** The browser's `Cookie` header, forwarded as it came. */
    cookie?: string | undefined;
    /** Ties the api's access log line to the web request that caused it. */
    requestId?: string | undefined;
    /**
     * The visitor's address as the web resolved it (`client-ip.ts`, Cloudflare
     * included). Sent as `X-Foodable-Client-IP`, which the api trusts only from a
     * peer on a private network, so per-IP limits key on the visitor, not on the web.
     */
    clientIp?: string | undefined;
    /**
     * Whether the visitor reached the deploy over https, as the web saw it. Sent
     * as `X-Foodable-Client-Proto`, which the api trusts from the same peers as
     * `X-Foodable-Client-IP`, so a cookie it sets back through the web keeps
     * `Secure` exactly when the visitor's request was https.
     */
    clientProto?: "https" | "http" | undefined;
    /** Replaces the global `fetch`; tests pass a fake. */
    fetch?: typeof globalThis.fetch | undefined;
};

/** A client for one request: it carries that request's cookie and visitor. */
export function createApiClient(options: ApiClientOptions): Client<paths> {
    const headers: Record<string, string> = {};
    if (options.cookie) headers["cookie"] = options.cookie;
    if (options.requestId) headers["x-request-id"] = options.requestId;
    if (options.clientIp) headers["x-foodable-client-ip"] = options.clientIp;
    if (options.clientProto) {
        headers["x-foodable-client-proto"] = options.clientProto;
    }
    return createClient<paths>({
        baseUrl: options.baseUrl,
        headers,
        ...(options.fetch ? { fetch: options.fetch } : {}),
    });
}

/**
 * The `Set-Cookie` values of an api response. Every call returns its `Response`,
 * so the web relays `nm_session` (and the clearing of a leftover `nm_site`) onto
 * the browser's response.
 */
export function setCookies(response: Response): string[] {
    return response.headers.getSetCookie();
}

/** Narrow an error body to the problem shape: has a string `code` and a numeric `status`. */
export function isApiProblem(value: unknown): value is ApiProblem {
    if (typeof value !== "object" || value === null) return false;
    const body = value as Record<string, unknown>;
    return (
        typeof body["code"] === "string" && typeof body["status"] === "number"
    );
}
