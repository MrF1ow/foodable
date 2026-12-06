// The web's way to the api (Q11, Q42, Q43, Q58, Q67).
//
// The api owns sign-in, sessions, the household and every permission decision;
// the web forwards the browser's credential and renders what comes back. One
// client per request (`webApi(c)`) carries that request's `Cookie`, the visitor's
// address as the web resolved it (`client-ip.ts`, Cloudflare included; the api
// trusts `X-Foodable-Client-IP` only from a private-network peer), whether the
// visitor reached the deploy over https (`X-Foodable-Client-Proto`, trusted the
// same way, so a re-issued cookie keeps `Secure`) and a request id. Every
// `Set-Cookie` an api answer carries (a re-issued `nm_session`, the clearing of
// a leftover `nm_site`) is relayed onto the browser's response by
// `relayApiCookies`.
//
// Every call is bounded by `API_TIMEOUT_MS`: a slow or hung api is
// `ApiUnavailableError`, never a page that loads forever. A refusal comes back
// as `ApiCallError` (the problem+json body and its status). A route handles the
// codes it expects (a 422 rendered in place, a 404 or 409 answered as the form
// always answered it) and lets the rest reach `apiFailureResponse`
// (`api-failure.ts`) in the app's error handler.
import {
    createApiClient,
    isApiProblem,
    type ApiProblem,
} from "@foodable/contract";
import type { Context } from "hono";
import { getConnInfo } from "hono/bun";
import { createMiddleware } from "hono/factory";
import { getClientIpConfig, resolveClientIp } from "../client-ip.js";
import { redactUrlsInText } from "../net.js";

export type WebApi = ReturnType<typeof createApiClient>;

declare module "hono" {
    interface ContextVariableMap {
        webApi?: WebApi;
        /** Every `Set-Cookie` the api answered this request with, in order. */
        apiSetCookies?: string[];
        /** The visitor's address, memoized by `visitorIp`. */
        clientIp: string;
        /** Set by a route whose request the access log should not print. */
        suppressAccessLog: boolean;
    }
}

const DEFAULT_API_URL = "http://localhost:8000";

/** The api's internal address (`API_URL`), no trailing slash. */
export function apiBaseUrl(): string {
    const raw = process.env.API_URL?.trim() || DEFAULT_API_URL;
    return raw.replace(/\/+$/, "");
}

/**
 * How long the web waits for one api answer: 10 s. Longer than any Settings
 * write takes on a healthy api (the slowest, removing a person, is well under a
 * second), short enough that a stalled api shows the error page while the
 * person is still looking at the screen.
 */
export const API_TIMEOUT_MS = 10_000;

// Per process by design: tests shorten it to prove a stalled api is bounded.
let timeoutMs = API_TIMEOUT_MS;

/** Test-only: wait `ms` for an api answer; null restores `API_TIMEOUT_MS`. */
export function setApiTimeoutForTests(ms: number | null): void {
    timeoutMs = ms ?? API_TIMEOUT_MS;
}

/**
 * The api did not answer: it is down, unreachable or took longer than the timeout.
 *
 * The fetch error it stands for is not kept: Bun's names the whole api URL
 * (`path`), and a share read or a sign-in page carries a token or a sign-in
 * handle in it, so any log line that printed this error, or its cause, would
 * print the secret. `causeCode` (`ECONNREFUSED`, …) and the cause's message with
 * every URL redacted (`redactUrlsInText`) are what a log may say.
 */
export class ApiUnavailableError extends Error {
    readonly reason: "timeout" | "unreachable";
    readonly causeCode: string | null;
    readonly causeMessage: string | null;
    constructor(reason: "timeout" | "unreachable", cause?: unknown) {
        super(
            reason === "timeout"
                ? `api did not answer within ${timeoutMs} ms`
                : "api could not be reached",
        );
        this.name = "ApiUnavailableError";
        this.reason = reason;
        const code =
            cause && typeof cause === "object" && "code" in cause
                ? (cause as { code: unknown }).code
                : null;
        this.causeCode = typeof code === "string" ? code : null;
        this.causeMessage =
            cause instanceof Error ? redactUrlsInText(cause.message) : null;
    }

    /** One log line's worth: the reason, the cause's code and its redacted message. */
    get logText(): string {
        const code = this.causeCode;
        const said = this.causeMessage;
        const detail =
            code && said && !said.startsWith(code)
                ? `${code}: ${said}`
                : (said ?? code);
        return detail ? `${this.message} (${detail})` : this.message;
    }
}

// Per process by design: tests swap the api for an in-memory fake.
let fetchForTests: typeof globalThis.fetch | null = null;

/** Test-only: answer every api call with `fetch` (a FakeApi); null restores the network. */
export function setApiFetchForTests(
    fetch: typeof globalThis.fetch | null,
): void {
    fetchForTests = fetch;
}

/** The fetch the clients use: the test fake when one is set. */
function baseFetch(): typeof globalThis.fetch {
    return fetchForTests ?? globalThis.fetch;
}

/**
 * One api request, bounded by the timeout: the signal stops a real request, and
 * the race also bounds a fetch that ignores it (a fake).
 */
export async function boundedFetch(
    input: Parameters<typeof globalThis.fetch>[0],
    init?: Parameters<typeof globalThis.fetch>[1],
): Promise<Response> {
    const inner = baseFetch();
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const expired = new Promise<never>((_, reject) => {
        timer = setTimeout(() => {
            controller.abort();
            reject(new ApiUnavailableError("timeout"));
        }, timeoutMs);
    });
    try {
        return await Promise.race([
            inner(input, { ...init, signal: controller.signal }),
            expired,
        ]);
    } catch (err) {
        if (err instanceof ApiUnavailableError) throw err;
        throw new ApiUnavailableError("unreachable", err);
    } finally {
        clearTimeout(timer);
    }
}

/** Sends a request to the api the way a client does, and keeps its `Set-Cookie`. */
function capturingFetch(c: Context): typeof globalThis.fetch {
    const capture = async (
        input: Parameters<typeof globalThis.fetch>[0],
        init?: Parameters<typeof globalThis.fetch>[1],
    ): Promise<Response> => {
        const res = await boundedFetch(input, init);
        const cookies = res.headers.getSetCookie();
        if (cookies.length > 0) {
            const kept = c.get("apiSetCookies") ?? [];
            kept.push(...cookies);
            c.set("apiSetCookies", kept);
        }
        return res;
    };
    return capture as typeof globalThis.fetch;
}

/**
 * The visitor's address with today's rules (`client-ip.ts`: `CLIENT_IP_SOURCE`,
 * trusted hops, Cloudflare with the origin secret), memoized on the context as
 * the rate limiter's `clientIp` is.
 */
export function visitorIp(c: Context): string {
    const memo = c.get("clientIp");
    if (memo !== undefined) return memo;
    let socketIp: string | null = null;
    try {
        socketIp = getConnInfo(c).remote.address ?? null;
    } catch {
        socketIp = null;
    }
    const resolved = resolveClientIp(
        { header: (name) => c.req.header(name), socketIp },
        getClientIpConfig(),
    );
    c.set("clientIp", resolved);
    return resolved;
}

/**
 * Whether the visitor reached the deploy over https: the edge's
 * `X-Forwarded-Proto` (Caddy sets it) or the web's own URL. The api trusts the
 * answer only from a peer inside `TRUSTED_PROXY_CIDRS` (I6, Q66).
 */
export function visitorProto(c: Context): "https" | "http" {
    if (c.req.header("x-forwarded-proto") === "https") return "https";
    return new URL(c.req.url).protocol === "https:" ? "https" : "http";
}

/** This request's api client: the browser's cookie, the visitor and a request id. */
export function webApi(c: Context): WebApi {
    const cached = c.get("webApi");
    if (cached) return cached;
    const client = createApiClient({
        baseUrl: apiBaseUrl(),
        cookie: c.req.header("cookie"),
        clientIp: visitorIp(c),
        clientProto: visitorProto(c),
        requestId: c.req.header("x-request-id"),
        fetch: capturingFetch(c),
    });
    c.set("webApi", client);
    return client;
}

/**
 * A client for a call made for a visitor who has no identity there (a public
 * share page): their address and scheme, and no cookie, so the api neither
 * reads nor sets one.
 */
export function anonymousApi(c: Context): WebApi {
    return createApiClient({
        baseUrl: apiBaseUrl(),
        clientIp: visitorIp(c),
        clientProto: visitorProto(c),
        requestId: c.req.header("x-request-id"),
        fetch: boundedFetch as typeof globalThis.fetch,
    });
}

/**
 * The api's `Set-Cookie` lines, onto the browser's answer. Registered once,
 * before the routes, so every page and redirect carries them; a line the
 * handler already set itself is not repeated.
 */
export const relayApiCookies = createMiddleware(async (c, next) => {
    await next();
    const cookies = c.get("apiSetCookies");
    if (!cookies || cookies.length === 0) return;
    const already = new Set(c.res.headers.getSetCookie());
    for (const line of cookies) {
        if (already.has(line)) continue;
        c.res.headers.append("set-cookie", line);
        already.add(line);
    }
});

/** An api answer that was not a success: its status and problem body. */
export class ApiCallError extends Error {
    readonly status: number;
    readonly problem: ApiProblem | null;
    /** The api's `Retry-After` (a 429's wait in seconds), when it sent one. */
    readonly retryAfter: string | null;
    constructor(
        status: number,
        problem: ApiProblem | null,
        retryAfter: string | null = null,
    ) {
        super(
            `api answered ${status}${problem ? ` ${problem.code}` : ""}${problem?.detail ? `: ${problem.detail}` : ""}`,
        );
        this.name = "ApiCallError";
        this.status = status;
        this.problem = problem;
        this.retryAfter = retryAfter;
    }
    /** The registry code (`core/errors.py`), or null when the body was not a problem. */
    get code(): string | null {
        return this.problem?.code ?? null;
    }
    /** The text the api says to show (its `detail`), when it gave one. */
    get detail(): string | null {
        return this.problem?.detail ?? null;
    }
}

type FetchResult<T> = {
    data?: T;
    error?: unknown;
    response: Response;
};

/** The data of a successful call; an `ApiCallError` for anything else. */
export async function unwrap<T>(call: Promise<FetchResult<T>>): Promise<T> {
    const { data, error, response } = await call;
    if (response.ok) return data as T;
    throw new ApiCallError(
        response.status,
        isApiProblem(error) ? (error as ApiProblem) : null,
        response.headers.get("retry-after"),
    );
}

/** A call whose success carries no body (204), or whose body the caller ignores. */
export async function unwrapEmpty(
    call: Promise<FetchResult<unknown>>,
): Promise<void> {
    await unwrap(call);
}

/**
 * Whether the api's request check refused a field (its problem lists an issue
 * at `body.…`, `query.…` or `path.…`, worded as the api words it: "body.date:
 * Text cannot hold a NUL character"), rather than the api's own rules. A sheet
 * shows its own sentence for such a refusal, not the api's.
 */
export function refusedRequestField(err: ApiCallError): boolean {
    const errors = (err.problem as { errors?: unknown } | null)?.errors;
    if (!Array.isArray(errors)) return false;
    return errors.some((item) => {
        const path = (item as { path?: unknown })?.path;
        return (
            typeof path === "string" &&
            /^(?:body|query|path|header|cookie)(?:\.|$)/.test(path)
        );
    });
}

/** The problem's `errors[0].message` for a 422 (pydantic or a domain refusal). */
export function firstErrorMessage(err: ApiCallError): string | null {
    const errors = (err.problem as { errors?: unknown } | null)?.errors;
    if (Array.isArray(errors)) {
        for (const item of errors) {
            const message = (item as { message?: unknown })?.message;
            if (typeof message === "string" && message.length > 0) {
                return message;
            }
        }
    }
    return null;
}
