import { Context } from "hono";
// The api, for the web's tests (I16's "FakeApi").
//
// The web asks `GET /api/v1/me` on every signed-in request. In a test the
// preload installs this fake: a cookie `nm_session=test.<user id>` (made by
// `testSessionCookie`) is that person, and their household and role are what
// the test said with `fakeApi.person` (no household when it said nothing).
// A test answers the api's other paths itself with `fakeApi.on`, or runs the
// real api (`real-api.ts`). An api path nobody answers is a 501 that names it,
// so a missing fake is loud.
import { randomUUID } from "node:crypto";
import { setApiFetchForTests } from "../web/api.js";
import { ROLE_ACTIONS, type PermissionRole } from "../view/lib/permissions.js";
import { FLAGS, type FlagName } from "../view/lib/flags.js";

export const TEST_SESSION_PREFIX = "test.";

/** The `Cookie` header that signs `userId` in to the fake api. */
export function testSessionCookie(userId: string): string {
    return `nm_session=${TEST_SESSION_PREFIX}${userId}`;
}

/**
 * A request context signed in as `userId` (its fake-api session cookie), for a
 * test that calls a page loader directly: the loader reads the api through it.
 */
export function signedInContext(userId: string): Context {
    const c = new Context(
        new Request("http://test/", {
            headers: { cookie: testSessionCookie(userId) },
        }),
    );
    c.set("userId", userId);
    return c;
}

/** The user a fake session cookie names, or null. */
export function testSessionUser(cookie: string | null): string | null {
    const match = cookie?.match(/(?:^|;\s*)nm_session=([^;]+)/);
    const value = match?.[1] ? decodeURIComponent(match[1]) : null;
    if (value?.startsWith(TEST_SESSION_PREFIX)) {
        const userId = value.slice(TEST_SESSION_PREFIX.length);
        return /^[0-9a-f-]{1,64}$/i.test(userId) ? userId : null;
    }
    return null;
}

export type FakeRequest = {
    method: string;
    path: string;
    query: URLSearchParams;
    /** The parsed JSON body, or undefined. */
    body: unknown;
    /** The raw request, for a form or binary body. */
    raw: Request;
    userId: string | null;
};

export type FakeAnswer =
    | Response
    | { status?: number; json?: unknown; headers?: Record<string, string> };

type Handler = (
    req: FakeRequest,
    params: Record<string, string>,
) => FakeAnswer | Promise<FakeAnswer>;

type Route = {
    method: string;
    pattern: RegExp;
    keys: string[];
    handler: Handler;
};

/** The problem+json body the api answers a refusal with. */
export function problem(
    status: number,
    code: string,
    detail?: string,
    extra: Record<string, unknown> = {},
    headers: Record<string, string> = {},
): Response {
    return new Response(
        JSON.stringify({
            type: `urn:foodable:error:${code}`,
            title: code,
            status,
            code,
            ...(detail ? { detail } : {}),
            ...extra,
        }),
        {
            status,
            headers: { "content-type": "application/problem+json", ...headers },
        },
    );
}

function compile(path: string): { pattern: RegExp; keys: string[] } {
    const keys: string[] = [];
    const source = path.replace(
        /\{(\w+)\}|:(\w+)/g,
        (_m, a: string, b: string) => {
            keys.push(a ?? b);
            return "([^/]+)";
        },
    );
    return { pattern: new RegExp(`^${source}$`), keys };
}

/** Who `/api/v1/me` says a fake session is; tests replace it to stand someone in. */
export type MeResolver = (userId: string) => Promise<{
    user: { id: string; email: string | null; display_name: string | null };
    household: { id: string; name: string | null } | null;
    role: string | null;
    allowed_actions: string[];
    flags: { ui: Record<string, boolean>; api: Record<string, boolean> };
    settings: Record<string, unknown>;
} | null>;

/** Who a fake session is, as a test describes them (`fakeApi.person`). */
export type FakePerson = {
    email?: string | null;
    displayName?: string | null;
    /** Their household; none when left out. */
    household?: { id: string; name?: string | null } | null;
    role?: PermissionRole | null;
    /** Flags the api evaluated for them; the rest take their fallbacks. */
    flags?: Partial<Record<FlagName, boolean>>;
    /** Without a household: the api grants `household.create`. */
    mayCreateHousehold?: boolean;
};

const UI_FLAGS: readonly FlagName[] = ["barcode-camera", "mcp-share-links"];

/** The `/me` the api answers for `person`: its role's actions, every flag. */
export function meOf(userId: string, person: FakePerson = {}) {
    const role = person.household ? (person.role ?? "member") : null;
    const value = (name: FlagName) =>
        person.flags?.[name] ?? FLAGS[name].fallback;
    const all = Object.keys(FLAGS) as FlagName[];
    return {
        user: {
            id: userId,
            email: person.email ?? null,
            display_name: person.displayName ?? null,
        },
        household: person.household
            ? { id: person.household.id, name: person.household.name ?? null }
            : null,
        role,
        allowed_actions: role
            ? [
                  ...ROLE_ACTIONS[role],
                  // The api's one new action (Settings › Flags), the owner's.
                  // oxlint-disable-next-line foodable/no-raw-role-check -- mirrors the api's role table for a test fake
                  ...(role === "owner" ? ["flags.manage"] : []),
              ]
            : person.mayCreateHousehold
              ? ["household.create"]
              : [],
        flags: {
            ui: Object.fromEntries(UI_FLAGS.map((n) => [n, value(n)])),
            api: Object.fromEntries(
                all
                    .filter((n) => n !== "barcode-camera")
                    .map((n) => [n, value(n)]),
            ),
        },
        settings: {},
    };
}

export class FakeApi {
    private routes: Route[] = [];
    // Answers kept across `reset()`.
    private fallbacks: Route[] = [];
    private people = new Map<string, FakePerson>();
    private loginSessions = new Map<string, unknown>();
    /** Every request the fake answered, in order. */
    readonly calls: FakeRequest[] = [];
    /** Who `/me` says a session is; by default the person `person()` described. */
    me: MeResolver = async (userId) => meOf(userId, this.people.get(userId));

    /** Describe who `userId` is to `/me` (their household, role, flags). */
    person(userId: string, person: FakePerson): this {
        this.people.set(userId, person);
        return this;
    }

    /** Answer `method path` (`{name}` or `:name` segments) with `handler`; the latest wins. */
    on(method: string, path: string, handler: Handler): this {
        const { pattern, keys } = compile(path);
        this.routes.unshift({
            method: method.toUpperCase(),
            pattern,
            keys,
            handler,
        });
        return this;
    }

    /** Answer `method path` when no test route does; kept across `reset()`. */
    fallback(method: string, path: string, handler: Handler): this {
        const { pattern, keys } = compile(path);
        this.fallbacks.push({
            method: method.toUpperCase(),
            pattern,
            keys,
            handler,
        });
        return this;
    }

    /** Forget the routes and calls a test added. */
    reset(): void {
        this.routes = [];
        this.calls.length = 0;
        this.loginSessions.clear();
        this.people.clear();
        this.me = async (userId) => meOf(userId, this.people.get(userId));
    }

    readonly fetch = async (
        input: Parameters<typeof globalThis.fetch>[0],
        init?: Parameters<typeof globalThis.fetch>[1],
    ): Promise<Response> => {
        const raw =
            input instanceof Request ? input : new Request(String(input), init);
        const url = new URL(raw.url);
        const text =
            raw.method === "GET" || raw.method === "HEAD"
                ? ""
                : await raw.clone().text();
        let body: unknown;
        if (text && (raw.headers.get("content-type") ?? "").includes("json")) {
            try {
                body = JSON.parse(text);
            } catch {
                body = undefined;
            }
        }
        const req: FakeRequest = {
            method: raw.method,
            path: url.pathname,
            query: url.searchParams,
            body,
            raw,
            userId: testSessionUser(raw.headers.get("cookie")),
        };
        this.calls.push(req);
        const answered = await this.answer(this.routes, req);
        if (answered) return answered;
        // Every fallback answer is for a signed-in person, as the api's are,
        // but sign-in and the public share view.
        if (
            !req.userId &&
            !req.path.startsWith("/auth/") &&
            !req.path.startsWith("/api/v1/recipes/share-views/")
        ) {
            return problem(401, "unauthenticated");
        }
        const fallback = await this.answer(this.fallbacks, req);
        if (fallback) return fallback;
        return this.builtIn(req);
    };

    private async answer(
        routes: readonly Route[],
        req: FakeRequest,
    ): Promise<Response | null> {
        for (const route of routes) {
            if (route.method !== req.method) continue;
            const m = route.pattern.exec(req.path);
            if (!m) continue;
            const params: Record<string, string> = {};
            route.keys.forEach((k, i) => {
                params[k] = decodeURIComponent(m[i + 1] ?? "");
            });
            return toResponse(await route.handler(req, params));
        }
        return null;
    }

    private async builtIn(req: FakeRequest): Promise<Response> {
        if (req.method === "GET" && req.path === "/api/v1/me") {
            const me = req.userId ? await this.me(req.userId) : null;
            if (!me) return problem(401, "unauthenticated");
            return Response.json(me);
        }
        if (req.method === "POST" && req.path === "/auth/logout") {
            // The api's answer to a server-side sign-out: 204, the session cookie
            // cleared, and a leftover nm_site cleared when the browser sent one.
            const headers = new Headers();
            headers.append(
                "set-cookie",
                "nm_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
            );
            if (
                /(?:^|;\s*)nm_site=/.test(req.raw.headers.get("cookie") ?? "")
            ) {
                headers.append(
                    "set-cookie",
                    "nm_site=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
                );
            }
            return new Response(null, { status: 204, headers });
        }
        if (req.method === "POST" && req.path === "/auth/login-sessions") {
            const id = randomUUID();
            const next =
                (req.body as { next?: string | null } | undefined)?.next ??
                null;
            this.loginSessions.set(id, next);
            return Response.json(
                { id, signup_policy: signupPolicy() },
                { status: 201 },
            );
        }
        const session = /^\/auth\/login-sessions\/([^/]+)$/.exec(req.path);
        if (req.method === "GET" && session) {
            const id = decodeURIComponent(session[1]!);
            if (!this.loginSessions.has(id)) return problem(404, "not_found");
            return Response.json({
                purpose: "site",
                client_name: null,
                redirect_host: null,
                next: this.loginSessions.get(id) ?? "/",
                signup_policy: signupPolicy(),
            });
        }
        return problem(
            501,
            "not_implemented",
            `FakeApi: no answer for ${req.method} ${req.path}; add one with fakeApi.on(...)`,
        );
    }
}

function signupPolicy(): string {
    const raw = process.env.FOODABLE_SIGNUP_POLICY?.trim().toLowerCase();
    return raw === "open" || raw === "invite" ? raw : "closed";
}

function toResponse(answer: FakeAnswer): Response {
    if (answer instanceof Response) return answer;
    const status = answer.status ?? 200;
    if (answer.json === undefined) {
        return new Response(null, { status, headers: answer.headers });
    }
    return Response.json(answer.json, { status, headers: answer.headers });
}

/** The one fake every test file shares (bun runs them in one process). */
export const fakeApi = new FakeApi();

/** Point the web at the fake (the preload does this before any test). */
export function installFakeApi(): void {
    setApiFetchForTests(fakeApi.fetch as typeof globalThis.fetch);
}
