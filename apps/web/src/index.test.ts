import { test, expect, describe, afterEach, spyOn, beforeEach } from "bun:test";

/** An export link token's shape (version, user, expiry, signature); the api verifies it. */
function exportTokenShape(userId: string, expiresAtMs: number): string {
    return `e1.${userId}.${Math.floor(expiresAtMs / 1000)}.${"ab".repeat(32)}`;
}

// Modules index.ts loads read the OAuth env. Bun auto-loads .env, so a static
// import here passes on a dev machine and fails on CI, which has no .env.
//
// The defaults have to be set BEFORE index.js is evaluated, and a static import
// would hoist above these lines, so the import is dynamic. Same values as
// src/oauth.test.ts, and ||= so a real .env still wins.
process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app, setShuttingDownForTest } = await import("./index.js");

// The shutdown gate (src/index.ts) answers 503 while the web drains, so a
// load balancer stops routing here and a browser sees a retry instead of a
// half-closed connection. It only works in the right place in the middleware
// chain: AFTER cors (so a browser client sees the 503 instead of an opaque
// CORS error) and BEFORE the OAuth hand-off and the routes (so it answers
// without doing work). The api's own gate (and its JSON-RPC answer on /mcp)
// is tested in apps/api/tests/core/test_http.py.
//
// Position is not something a unit test of the middleware in isolation can
// check, so these drive the real `app` — importing it is side-effect free
// because the boot block is guarded on import.meta.main.

afterEach(() => {
    setShuttingDownForTest(false);
});

describe("the shutdown gate", () => {
    test("is inert until shutdown begins", async () => {
        // Baseline: without the flag, /health answers 200. This is what proves
        // the 503s below come from the gate and not from something else.
        const r = await app.request("http://x/health");
        expect(r.status).toBe(200);
    });

    test("runs before the routes: a signed-out page is the 503, not the login page", async () => {
        setShuttingDownForTest(true);
        const r = await app.request("http://x/kitchen/fridge");
        // 503 rather than the login page the same request gets otherwise: the
        // gate got there first.
        expect(r.status).toBe(503);
        expect(r.headers.get("Retry-After")).toBe("1");
    });

    test("runs before the OAuth hand-off", async () => {
        setShuttingDownForTest(true);
        for (const path of ["/", "/authorize"]) {
            const r = await app.request(`http://x${path}`);
            expect({ path, status: r.status }).toEqual({ path, status: 503 });
            expect(r.headers.get("Retry-After")).toBe("1");
            expect(await r.json()).toEqual({ error: "shutting_down" });
        }
    });

    test("gates /health too, so the load balancer stops routing here", async () => {
        setShuttingDownForTest(true);
        const r = await app.request("http://x/health");
        // Deliberate: a health check that starts failing is how the platform
        // learns to drain this instance. If someone exempts /health to keep it
        // "green", the drain stops working and this test should stop them.
        expect(r.status).toBe(503);
    });

    test("sits after cors, so the refusal still carries Allow-Origin", async () => {
        setShuttingDownForTest(true);
        const r = await app.request("http://x/mcp", {
            method: "POST",
            headers: {
                "content-type": "application/json",
                Origin: "http://localhost:3000",
            },
            body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "ping" }),
        });
        expect(r.status).toBe(503);
        // Without this a browser client sees an opaque CORS error rather than
        // the reason it was refused.
        expect(r.headers.get("Access-Control-Allow-Origin")).toBe(
            "http://localhost:3000",
        );
    });

    test("lets cors answer preflights itself, gate or no gate", async () => {
        setShuttingDownForTest(true);
        const r = await app.request("http://x/mcp", {
            method: "OPTIONS",
            headers: {
                Origin: "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Mcp-Param-Foo",
            },
        });
        // cors() short-circuits OPTIONS without calling next(), so a preflight
        // never reaches the gate. This is what keeps the browser's preflight
        // from failing during a drain.
        expect(r.status).toBe(204);
    });
});

describe("CORS allow-headers", () => {
    test("reflects the requested headers, covering the Mcp-Param-* family", async () => {
        // A static allowHeaders list cannot cover Mcp-Param-*, which is
        // open-ended by protocol. Reflection is safe here only because `origin`
        // is a strict allowlist and credentials is false — if someone adds
        // credentials:true, that pairing becomes unsafe and this test's comment
        // is the warning.
        const r = await app.request("http://x/mcp", {
            method: "OPTIONS",
            headers: {
                Origin: "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers":
                    "Mcp-Param-Foo, Mcp-Method, Authorization",
            },
        });
        expect(r.status).toBe(204);
        expect(r.headers.get("Access-Control-Allow-Headers")).toBe(
            "Mcp-Param-Foo,Mcp-Method,Authorization",
        );
    });

    test("refuses an origin outside the allowlist", async () => {
        const r = await app.request("http://x/mcp", {
            method: "OPTIONS",
            headers: {
                Origin: "https://evil.example",
                "Access-Control-Request-Method": "POST",
            },
        });
        expect(r.headers.get("Access-Control-Allow-Origin")).toBeNull();
    });
});

describe("response compression", () => {
    test("gzips /app.css when the client accepts gzip", async () => {
        const raw = await app.request("http://x/app.css");
        const gzipped = await app.request("http://x/app.css", {
            headers: { "Accept-Encoding": "gzip" },
        });
        expect(gzipped.status).toBe(200);
        expect(gzipped.headers.get("Content-Encoding")).toBe("gzip");
        // compress() appends this. A cache that ignored it would reuse one
        // encoding for every client.
        expect(gzipped.headers.get("Vary")?.toLowerCase()).toContain(
            "accept-encoding",
        );
        const rawBytes = new Uint8Array(await raw.arrayBuffer());
        const decoded = new Uint8Array(
            Bun.gunzipSync(new Uint8Array(await gzipped.arrayBuffer())),
        );
        expect(decoded.byteLength).toBe(rawBytes.byteLength);
        expect(Buffer.from(decoded).equals(Buffer.from(rawBytes))).toBe(true);
    });

    test("leaves /app.css uncompressed when Accept-Encoding is absent", async () => {
        const r = await app.request("http://x/app.css");
        expect(r.status).toBe(200);
        expect(r.headers.get("Content-Encoding")).toBeNull();
        const body = new Uint8Array(await r.arrayBuffer());
        expect(body.byteLength).toBeGreaterThan(0);
        // gzip magic is 1f 8b. The stylesheet is text.
        expect(body[0]).not.toBe(0x1f);
    });

    test("does not gzip an allowlisted woff2 font", async () => {
        const r = await app.request("http://x/fonts/geist-latin.woff2", {
            headers: { "Accept-Encoding": "gzip" },
        });
        expect(r.status).toBe(200);
        expect(r.headers.get("Content-Type")).toBe("font/woff2");
        expect(r.headers.get("Content-Encoding")).toBeNull();
        const body = new Uint8Array(await r.arrayBuffer());
        // wOFF2 magic. A gzip wrapper would start 1f 8b instead.
        expect([...body.subarray(0, 4)]).toEqual([0x77, 0x4f, 0x46, 0x32]);
    });

    // Hono's default filter would gzip image/x-icon; the allowlist must not.
    test.each(["/favicon.ico", "/apple-touch-icon.png"])(
        "does not gzip %s",
        async (path) => {
            const r = await app.request(`http://x${path}`, {
                headers: { "Accept-Encoding": "gzip" },
            });
            expect(r.status).toBe(200);
            expect(r.headers.get("Content-Encoding")).toBeNull();
        },
    );

    test("keeps security headers on a gzipped response", async () => {
        const r = await app.request("http://x/app.css", {
            headers: { "Accept-Encoding": "gzip" },
        });
        expect(r.headers.get("Content-Encoding")).toBe("gzip");
        expect(r.headers.get("X-Content-Type-Options")).toBe("nosniff");
        expect(r.headers.get("Content-Security-Policy")).toContain(
            "default-src",
        );
    });
});

describe("export download access log", () => {
    let logSpy: ReturnType<typeof spyOn>;

    beforeEach(() => {
        logSpy = spyOn(console, "log").mockImplementation(() => {});
    });

    afterEach(() => {
        logSpy.mockRestore();
    });

    test("redacts the token from [req] lines", async () => {
        const token = exportTokenShape(
            "33333333-3333-4333-8333-333333333333",
            Date.now() + 60_000,
        );
        await app.request(`http://x/exports/${token}`);
        const reqLines = logSpy.mock.calls
            .map((args: unknown[]) => String(args[0]))
            .filter((line: string) => line.startsWith("[req]"));
        expect(reqLines.length).toBeGreaterThan(0);
        expect(reqLines.some((line: string) => line.includes(token))).toBe(
            false,
        );
        expect(
            reqLines.some((line: string) =>
                line.includes("/exports/[redacted]"),
            ),
        ).toBe(true);
    });
});

describe("the public share page", () => {
    test("is mounted ahead of sign-in: no cookie needed, no redirect, no session Set-Cookie", async () => {
        // The api refuses the token (its share view is the one 404), so this
        // drives the real chain without a database. The cookie is a toast
        // flash and a stale site session: neither may be read, sent to the
        // api, cleared or redirected.
        const { fakeApi, problem } = await import("./test-support/fake-api.js");
        fakeApi.reset();
        fakeApi.on("GET", "/api/v1/recipes/share-views/{token}", () =>
            problem(404, "not_found"),
        );
        const r = await app.request("http://x/s/not-a-token", {
            headers: {
                cookie: "foodable_site=v1.nobody.9999999999.sig; foodable_toast=x",
            },
            redirect: "manual",
        });
        const asked = fakeApi.calls.find((call) =>
            call.path.startsWith("/api/v1/recipes/share-views/"),
        );
        fakeApi.reset();
        expect(asked?.raw.headers.get("cookie")).toBeNull();
        expect(r.status).toBe(404);
        expect(await r.text()).toBe("Not found");
        expect(r.headers.get("set-cookie")).toBeNull();
        expect(r.headers.get("x-robots-tag")).toBe("noindex");
        expect(r.headers.get("referrer-policy")).toBe("no-referrer");
        expect(r.headers.get("cache-control")).toBe("no-store");
        expect(r.headers.get("x-frame-options")).toBe("DENY");
    });
});

describe("sign out", () => {
    test("one same-origin POST /logout ends the api session and clears a leftover nm_site too", async () => {
        const { fakeApi, testSessionCookie } =
            await import("./test-support/fake-api.js");
        fakeApi.reset();
        const userId = "00000000-0000-4000-8000-000000000015";
        const cookie = `${testSessionCookie(userId)}; nm_site=v1.leftover-from-the-bun-server`;
        const res = await app.request("http://food.test/logout", {
            method: "POST",
            headers: {
                cookie,
                origin: "http://food.test",
                "sec-fetch-site": "same-origin",
            },
        });
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/");
        // The api saw both cookies, so it could revoke the one and clear the other.
        const call = fakeApi.calls.find(
            (c) => c.method === "POST" && c.path === "/auth/logout",
        );
        expect(call?.raw.headers.get("cookie")).toBe(cookie);
        // Both clearing lines reach the browser.
        const cleared = res.headers
            .getSetCookie()
            .map((line) => [line.split("=")[0], line.includes("Max-Age=0")]);
        expect(cleared.sort()).toEqual([
            ["nm_session", true],
            ["nm_site", true],
        ]);
        fakeApi.reset();
    });

    test("the Log out form's own POST signs out under no-referrer, where Origin is null", async () => {
        const { fakeApi, testSessionCookie } =
            await import("./test-support/fake-api.js");
        fakeApi.reset();
        const cookie = testSessionCookie(
            "00000000-0000-4000-8000-000000000015",
        );
        const res = await app.request("http://food.test/logout", {
            method: "POST",
            headers: {
                cookie,
                origin: "null",
                "sec-fetch-site": "same-origin",
            },
        });
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/");
        expect(
            fakeApi.calls.some(
                (c) => c.method === "POST" && c.path === "/auth/logout",
            ),
        ).toBe(true);
        fakeApi.reset();
    });

    test("GET /logout changes nothing: it sends the browser to Account, where Log out is", async () => {
        const { fakeApi, testSessionCookie } =
            await import("./test-support/fake-api.js");
        fakeApi.reset();
        const cookie = testSessionCookie(
            "00000000-0000-4000-8000-000000000015",
        );
        const res = await app.request("http://food.test/logout", {
            headers: { cookie, "sec-fetch-site": "cross-site" },
        });
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/settings/account");
        expect(res.headers.getSetCookie()).toEqual([]);
        expect(fakeApi.calls.some((c) => c.path === "/auth/logout")).toBe(
            false,
        );
        fakeApi.reset();
    });

    test("a POST /logout from another site is refused and the session stays", async () => {
        const { fakeApi, testSessionCookie } =
            await import("./test-support/fake-api.js");
        fakeApi.reset();
        const cookie = testSessionCookie(
            "00000000-0000-4000-8000-000000000015",
        );
        for (const headers of <Record<string, string>[]>[
            { "sec-fetch-site": "cross-site" },
            { "sec-fetch-site": "same-site" },
            { origin: "https://evil.example" },
            { origin: "null" },
            { "sec-fetch-site": "none", origin: "null" },
            { "sec-fetch-site": "cross-site", origin: "null" },
            { "sec-fetch-site": "same-origin", origin: "https://evil.example" },
        ]) {
            const res = await app.request("http://food.test/logout", {
                method: "POST",
                headers: { cookie, ...headers },
            });
            expect(res.status).toBe(403);
            expect(res.headers.getSetCookie()).toEqual([]);
        }
        expect(fakeApi.calls.some((c) => c.path === "/auth/logout")).toBe(
            false,
        );
        fakeApi.reset();
    });
});

describe("readiness", () => {
    test("GET /healthz is liveness: 200 ok without asking the api, as /health is", async () => {
        const { fakeApi } = await import("./test-support/fake-api.js");
        fakeApi.reset();
        for (const path of ["/healthz", "/health"]) {
            const r = await app.request(`http://x${path}`);
            expect(r.status).toBe(200);
            expect(await r.text()).toBe("ok");
        }
        expect(fakeApi.calls).toHaveLength(0);
        fakeApi.reset();
    });

    test("GET /readyz is 200 once the api says it is ready", async () => {
        const { fakeApi } = await import("./test-support/fake-api.js");
        fakeApi.reset();
        fakeApi.on("GET", "/readyz", () => ({
            json: { status: "ok", migration: "20261201100100" },
        }));
        const r = await app.request("http://x/readyz");
        expect(r.status).toBe(200);
        // Only the verdict: the api's own detail stays inside.
        expect(await r.text()).toBe("ok");
        expect(fakeApi.calls.filter((c) => c.path === "/readyz")).toHaveLength(
            1,
        );
        fakeApi.reset();
    });

    test("GET /readyz is 503 while the api is not ready or cannot be reached", async () => {
        const { fakeApi } = await import("./test-support/fake-api.js");
        const { setApiFetchForTests } = await import("./web/api.js");
        fakeApi.reset();
        fakeApi.on("GET", "/readyz", () => ({
            status: 503,
            json: { title: "not ready" },
        }));
        const notReady = await app.request("http://x/readyz");
        expect(notReady.status).toBe(503);
        expect(await notReady.text()).toBe("api not ready");

        setApiFetchForTests((() => {
            throw new TypeError("connection refused");
        }) as unknown as typeof globalThis.fetch);
        try {
            const down = await app.request("http://x/readyz");
            expect(down.status).toBe(503);
            // /health stays liveness: the web itself is up.
            expect((await app.request("http://x/health")).status).toBe(200);
        } finally {
            setApiFetchForTests(fakeApi.fetch as typeof globalThis.fetch);
            fakeApi.reset();
        }
    });
});

describe("the listening socket", () => {
    test("answers on IPv4 and IPv6 both, as the platform's private network may be either", async () => {
        const { default: serveConfig } = await import("./index.js");
        expect(serveConfig.hostname).toBe("::");
        const server = Bun.serve({ ...serveConfig, port: 0 });
        try {
            for (const host of ["127.0.0.1", "[::1]"]) {
                const r = await fetch(`http://${host}:${server.port}/health`);
                expect({ host, status: r.status }).toEqual({
                    host,
                    status: 200,
                });
            }
        } finally {
            await server.stop(true);
        }
    });
});
