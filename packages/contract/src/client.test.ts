// The hand-written half of the contract package: the client the web builds for
// each request. A fake fetch stands in for the api, so what is checked is what
// the web would put on the wire and how it reads an error answer back.

import { describe, expect, test } from "bun:test";
import {
    createApiClient,
    isApiProblem,
    setCookies,
    type ApiProblem,
} from "./client.ts";

type Seen = { url: string; method: string; headers: Headers };

/** A fake `fetch` that records each request and answers with `answer`. */
function fakeApi(answer: () => Response): {
    fetch: typeof globalThis.fetch;
    seen: Seen[];
} {
    const seen: Seen[] = [];
    const fetch = (async (
        input: Request | string | URL,
        init?: RequestInit,
    ) => {
        const req =
            input instanceof Request ? input : new Request(String(input), init);
        seen.push({ url: req.url, method: req.method, headers: req.headers });
        return answer();
    }) as typeof globalThis.fetch;
    return { fetch, seen };
}

const json = (body: unknown, init: ResponseInit = {}): Response =>
    new Response(JSON.stringify(body), {
        ...init,
        headers: { "content-type": "application/json", ...init.headers },
    });

const ready = { status: "ok", migration: "20261128120000" };

const problem = (over: Partial<ApiProblem> = {}): ApiProblem => ({
    type: "urn:foodable:error:not_ready",
    title: "The server is not ready",
    status: 503,
    code: "not_ready",
    ...over,
});

describe("createApiClient", () => {
    test("calls the api at its base URL and path", async () => {
        const api = fakeApi(() => json(ready));
        const client = createApiClient({
            baseUrl: "http://api.internal:8000",
            fetch: api.fetch,
        });
        const { data, response } = await client.GET("/readyz");
        expect(api.seen).toHaveLength(1);
        expect(api.seen[0]!.url).toBe("http://api.internal:8000/readyz");
        expect(api.seen[0]!.method).toBe("GET");
        expect(response.status).toBe(200);
        expect(data).toEqual(ready);
    });

    test("forwards the browser's cookie, the request id and the visitor's address as headers", async () => {
        const api = fakeApi(() => json(ready));
        const client = createApiClient({
            baseUrl: "http://api.internal:8000",
            cookie: "nm_session=abc; theme=dark",
            requestId: "req-42",
            clientIp: "203.0.113.9",
            fetch: api.fetch,
        });
        await client.GET("/readyz");
        const headers = api.seen[0]!.headers;
        expect(headers.get("cookie")).toBe("nm_session=abc; theme=dark");
        expect(headers.get("x-request-id")).toBe("req-42");
        expect(headers.get("x-foodable-client-ip")).toBe("203.0.113.9");
        expect(headers.get("x-foodable-client-proto")).toBeNull();
    });

    test("tells the api the visitor came over https, so a cookie it sets keeps Secure", async () => {
        const api = fakeApi(() => json(ready));
        const client = createApiClient({
            baseUrl: "http://api.internal:8000",
            clientProto: "https",
            fetch: api.fetch,
        });
        await client.GET("/readyz");
        expect(api.seen[0]!.headers.get("x-foodable-client-proto")).toBe(
            "https",
        );
    });

    test("sends none of the three headers it was not given, or was given empty", async () => {
        const api = fakeApi(() => json(ready));
        const none = createApiClient({
            baseUrl: "http://api.internal:8000",
            fetch: api.fetch,
        });
        const empty = createApiClient({
            baseUrl: "http://api.internal:8000",
            cookie: "",
            requestId: undefined,
            clientIp: "",
            fetch: api.fetch,
        });
        await none.GET("/readyz");
        await empty.GET("/readyz");
        for (const { headers } of api.seen) {
            expect(headers.get("cookie")).toBeNull();
            expect(headers.get("x-request-id")).toBeNull();
            expect(headers.get("x-foodable-client-ip")).toBeNull();
        }
    });

    test("keeps one request's visitor off the next client", async () => {
        const api = fakeApi(() => json(ready));
        const first = createApiClient({
            baseUrl: "http://api.internal:8000",
            cookie: "nm_session=first",
            fetch: api.fetch,
        });
        const second = createApiClient({
            baseUrl: "http://api.internal:8000",
            cookie: "nm_session=second",
            fetch: api.fetch,
        });
        await first.GET("/readyz");
        await second.GET("/readyz");
        expect(api.seen.map((s) => s.headers.get("cookie"))).toEqual([
            "nm_session=first",
            "nm_session=second",
        ]);
    });

    test("an error answer comes back as a problem the web can read", async () => {
        const body = problem({ detail: "migrations pending" });
        const api = fakeApi(() =>
            json(body, {
                status: 503,
                headers: { "content-type": "application/problem+json" },
            }),
        );
        const client = createApiClient({
            baseUrl: "http://api.internal:8000",
            fetch: api.fetch,
        });
        const { data, error, response } = await client.GET("/readyz");
        expect(data).toBeUndefined();
        expect(response.status).toBe(503);
        expect(isApiProblem(error)).toBe(true);
        if (!isApiProblem(error)) throw new Error("not a problem");
        expect(error.code).toBe("not_ready");
        expect(error.status).toBe(503);
        expect(error.detail).toBe("migrations pending");
    });
});

describe("isApiProblem", () => {
    test("accepts a body with a string code and a numeric status", () => {
        expect(isApiProblem(problem())).toBe(true);
        expect(isApiProblem({ code: "x", status: 400 })).toBe(true);
    });

    test.each([
        ["null", null],
        ["undefined", undefined],
        ["a string", "not_ready"],
        ["a number", 503],
        ["an array", [{ code: "not_ready", status: 503 }]],
        ["no code", { status: 503 }],
        ["no status", { code: "not_ready" }],
        ["a numeric code", { code: 1, status: 503 }],
        ["a string status", { code: "not_ready", status: "503" }],
    ])("rejects %s", (_name, value) => {
        expect(isApiProblem(value)).toBe(false);
    });
});

describe("setCookies", () => {
    test("returns every Set-Cookie value, each whole", () => {
        const headers = new Headers();
        headers.append("set-cookie", "nm_session=abc; Path=/; HttpOnly");
        headers.append(
            "set-cookie",
            "nm_site=; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT",
        );
        const response = new Response(null, { headers });
        expect(setCookies(response)).toEqual([
            "nm_session=abc; Path=/; HttpOnly",
            "nm_site=; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT",
        ]);
    });

    test("is empty when the api set no cookie", () => {
        expect(setCookies(new Response(null))).toEqual([]);
    });
});
