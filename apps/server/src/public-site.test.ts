import { test, expect, describe } from "bun:test";
import { signExportToken } from "./domain/export-link.js";
import { SITE_COOKIE } from "./site-session.js";
import { fakeApi } from "./test-support/fake-api.js";
import { HANDED_OFF_PATHS } from "./web/api-handoff.js";
import {
    createMemoryAuthStore,
    MIN_PASSWORD_LENGTH,
    signIn,
    signUp,
} from "./domain/auth.js";

// OAuth env for the modules index.ts loads. Same dance as src/index.test.ts:
// set defaults before the dynamic import, ||= so a real .env still wins.
process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("./index.js");

const MARKETING_GENERATORS = [
    "scripts/gen-index.ts",
    "scripts/gen-tools.ts",
    "scripts/gen-legal.ts",
    "scripts/gen-alternatives.ts",
    "scripts/gen-sitemap.ts",
] as const;

const MARKETING_PATHS = [
    "/tools",
    "/privacy",
    "/terms",
    "/alternatives",
    "/myfitnesspal-mcp",
    "/de",
    "/de/tools",
    "/llms.txt",
    "/sitemap.xml",
    "/api/stats",
    "/api/patreon-posts",
    "/map-data.json",
    "/og.png",
    "/.well-known/glama.json",
    "/de/login.html",
] as const;

async function expectNotMarketingHtml(path: string): Promise<void> {
    const r = await app.request(`http://x${path}`);
    expect({
        path,
        status: r.status,
        location: r.headers.get("location"),
    }).toEqual({
        path,
        status: 404,
        location: null,
    });
    const body = await r.text();
    expect(body, path).not.toMatch(/<!doctype html/i);
    expect(body, path).not.toContain("Nutrition Facts");
}

describe("marketing HTTP is gone", () => {
    test("former marketing paths 404 and are not a redirect to /authorize", async () => {
        for (const path of MARKETING_PATHS) {
            await expectNotMarketingHtml(path);
        }
    });

    test("GET / without a session is login HTML, not marketing and not /authorize", async () => {
        const r = await app.request("http://x/");
        expect(r.status).toBe(200);
        expect(r.headers.get("location")).toBeNull();
        const body = await r.text();
        expect(body).toMatch(/<!doctype html/i);
        expect(body).toContain('action="/approve"');
        expect(body).toContain("Foodable");
        expect(body).not.toContain("Nutrition MCP");
        expect(body).not.toContain("MCP Tools");
        expect(r.headers.get("location")).toBeNull();
        expect(body).not.toContain("response_type=code");
        expect(body).not.toContain("/authorize/google");
        expect(body).not.toContain("Continue with Google");
        expect(body).not.toContain("created automatically");
        expect(body).toMatch(
            /<link rel="stylesheet" href="\/app\.css\?v=[a-f0-9]{12}" data-turbo-track="reload" \/>/,
        );
        expect(body).toMatch(
            /<script src="\/app\.js\?v=[a-f0-9]{12}" defer data-turbo-track="reload"><\/script>/,
        );
        expect(body).not.toContain("/?locale=");
        expect(body).not.toContain("gtag");
        expect(body).not.toContain("googletagmanager");
        expect(body).not.toContain("fonts.googleapis.com");
        expect(body).not.toContain("fonts.gstatic.com");
        expect(body).not.toContain("cdn.jsdelivr.net");
    });

    test("GET / with a bad site cookie is still login HTML", async () => {
        const r = await app.request("http://x/", {
            headers: { cookie: `${SITE_COOKIE}=not-a-session` },
        });
        expect(r.status).toBe(200);
        const body = await r.text();
        expect(body).toContain('action="/approve"');
        expect(body).not.toContain("widget-frame");
    });

    test("GET / with an export download token as the site cookie is login HTML", async () => {
        // Set and restore: a leaked value changes the session secret every
        // later test file signs with.
        const prevSecret = process.env.SESSION_SECRET;
        process.env.SESSION_SECRET = "public-site-export-cookie-test!!";
        try {
            const userId = "22222222-2222-4222-8222-222222222222";
            const exportCookie = signExportToken(
                userId,
                Date.now() + 3_600_000,
                process.env.SESSION_SECRET,
            );
            const r = await app.request("http://x/", {
                headers: { cookie: `${SITE_COOKIE}=${exportCookie}` },
            });
            expect(r.status).toBe(200);
            const body = await r.text();
            expect(body).toContain('action="/approve"');
            expect(body).not.toContain("widget-frame");
        } finally {
            if (prevSecret === undefined) delete process.env.SESSION_SECRET;
            else process.env.SESSION_SECRET = prevSecret;
        }
    });
});

describe("site session HTTP", () => {
    test("GET /logout signs out at the api and relays its cookies, then returns to /", async () => {
        const r = await app.request("http://x/logout", {
            headers: { cookie: `nm_session=abc; ${SITE_COOKIE}=old` },
        });
        expect(r.status).toBe(302);
        expect(r.headers.get("location")).toBe("/");
        const cookies = r.headers.getSetCookie();
        expect(cookies).toContain(
            "nm_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
        );
        expect(cookies).toContain(
            `${SITE_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0`,
        );
        const call = fakeApi.calls.find((c) => c.path === "/auth/logout");
        expect(call?.method).toBe("POST");
        expect(call?.raw.headers.get("cookie")).toBe(
            `nm_session=abc; ${SITE_COOKIE}=old`,
        );
    });
});

describe("runtime surfaces that stay", () => {
    test("GET /health is ok", async () => {
        const r = await app.request("http://x/health");
        expect(r.status).toBe(200);
        expect(await r.text()).toBe("ok");
    });

    test("GET /app.css serves the assembled app stylesheet", async () => {
        const r = await app.request("http://x/app.css");
        expect(r.status).toBe(200);
        expect(r.headers.get("content-type") ?? "").toContain("text/css");
        expect(r.headers.get("cache-control")).toBe("no-cache");
        const css = await r.text();
        expect(css).not.toContain("/*@include");
        expect(css).toContain(".app-main");
    });

    test("GET /app.js serves the assembled app client bundle", async () => {
        const r = await app.request("http://x/app.js");
        expect(r.status).toBe(200);
        expect(r.headers.get("content-type") ?? "").toContain(
            "text/javascript",
        );
        expect(r.headers.get("cache-control")).toBe("no-cache");
        const js = await r.text();
        expect((js.match(/^\(function \(\) \{/gm) ?? []).length).toBe(5);
        // The entrance is ended here; it is begun by the head script.
        expect(js).toContain('classList.remove("fx-enter")');
        expect(js).not.toContain('classList.add("fx")');
        // The old food picker and dialog.modal scripts are gone.
        expect(js).not.toContain("[data-food-picker]");
        expect(js).not.toContain("dialog.modal");
    });

    test("GET /app-v2.css and /app-v2.js serve the new shell's pair", async () => {
        const css = await app.request("http://x/app-v2.css");
        expect(css.status).toBe(200);
        expect(css.headers.get("content-type") ?? "").toContain("text/css");
        expect(css.headers.get("cache-control")).toBe("no-cache");
        const cssText = await css.text();
        expect(cssText).not.toContain("/*@include");
        expect(cssText).toContain("--surface-bg");
        expect(cssText).toContain(".fd-tabs");

        const js = await app.request("http://x/app-v2.js");
        expect(js.status).toBe(200);
        expect(js.headers.get("content-type") ?? "").toContain(
            "text/javascript",
        );
        expect(js.headers.get("cache-control")).toBe("no-cache");
        expect(await js.text()).toContain("FoodableApp.onLoad");
    });

    test("GET /app-v2-scanner.js and .wasm serve the lazy decoder chunk", async () => {
        const script = await app.request("http://x/app-v2-scanner.js");
        expect(script.status).toBe(200);
        expect(script.headers.get("content-type") ?? "").toContain(
            "text/javascript",
        );
        expect(script.headers.get("cache-control")).toBe("no-cache");
        const scriptText = await script.text();
        expect(scriptText).toContain("FoodableScannerZxing");

        const wasm = await app.request("http://x/app-v2-scanner.wasm");
        expect(wasm.status).toBe(200);
        expect(wasm.headers.get("content-type")).toBe("application/wasm");
        expect(wasm.headers.get("cache-control")).toBe("no-cache");
        expect((await wasm.arrayBuffer()).byteLength).toBeGreaterThan(100_000);
    });

    test("versioned v2 assets are immutable when the query matches", async () => {
        const { appV2StylesheetHref, appV2ScriptHref } =
            await import("./widgets.js");
        for (const href of [appV2StylesheetHref(), appV2ScriptHref()]) {
            const ok = await app.request(`http://x${href}`);
            expect(ok.headers.get("cache-control")).toBe(
                "public, max-age=31536000, immutable",
            );
            const stale = await app.request(
                `http://x${href.replace(/v=[0-9a-f]+/, "v=stale")}`,
            );
            expect(stale.headers.get("cache-control")).toBe("no-cache");
        }
    });

    test("versioned app assets are immutable when the query matches", async () => {
        const { appStylesheetHref, appScriptHref } =
            await import("./widgets.js");
        const cssV = appStylesheetHref();
        const jsV = appScriptHref();
        const css = await app.request(`http://x${cssV}`);
        expect(css.headers.get("cache-control")).toBe(
            "public, max-age=31536000, immutable",
        );
        const js = await app.request(`http://x${jsV}`);
        expect(js.headers.get("cache-control")).toBe(
            "public, max-age=31536000, immutable",
        );
    });

    test("the app serves its fonts from the allowlist; unknown and traversal names are not served", async () => {
        for (const name of ["geist-latin.woff2", "bricolage-latin.woff2"]) {
            const r = await app.request(`http://x/fonts/${name}`);
            expect(r.status, name).toBe(200);
            expect(r.headers.get("content-type")).toBe("font/woff2");
        }
        const stray = await app.request("http://x/fonts/../package.json");
        expect(stray.status).not.toBe(200);
        const unknown = await app.request("http://x/fonts/other.woff2");
        expect(unknown.status).toBe(404);
    });

    test("the marketing stylesheet, site script and old web fonts are gone", async () => {
        for (const path of [
            "/styles.css",
            "/site.js",
            "/fonts/bricolage-grotesque-latin.woff2",
        ]) {
            const r = await app.request(`http://x${path}`);
            expect(r.status, path).toBe(404);
        }
        for (const file of [
            "public/styles.css",
            "public/site.js",
            "public/fonts/bricolage-grotesque-latin.woff2",
            "src/copy/chrome.ts",
        ]) {
            expect(await Bun.file(file).exists(), file).toBe(false);
        }
    });

    test("the brand icons are served", async () => {
        const touch = await app.request("http://x/apple-touch-icon.png");
        expect(touch.status).toBe(200);
        expect(touch.headers.get("content-type")).toBe("image/png");
        for (const file of [
            "icon.svg",
            "icon-light.svg",
            "icon-dark.svg",
            "mark.svg",
        ]) {
            const r = await app.request(`http://x/brand/${file}`);
            expect(r.status, file).toBe(200);
            expect(r.headers.get("content-type") ?? "", file).toContain(
                "image/svg+xml",
            );
            expect(await r.text(), file).toStartWith("<svg");
        }
        for (const path of ["/brand/nope.svg", "/brand/constructor"]) {
            const r = await app.request(`http://x${path}`);
            expect(r.status, path).toBe(404);
        }
    });

    test("login HTML links the SVG favicon and the touch icon", async () => {
        const body = await (await app.request("http://x/")).text();
        expect(body).toContain('href="/brand/icon.svg" type="image/svg+xml"');
        expect(body).toContain('rel="apple-touch-icon"');
        expect(body).toContain('rel="manifest" href="/manifest.webmanifest"');
        expect(body).toContain('class="fd-brand-hero__mark"');
        expect(body).not.toContain("🍏");
    });

    test("GET /robots.txt disallows crawlers", async () => {
        const r = await app.request("http://x/robots.txt");
        expect(r.status).toBe(200);
        expect(await r.text()).toContain("Disallow: /");
    });

    test("unauthenticated POST /mcp is still 401", async () => {
        const r = await app.request("http://x/mcp", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "ping" }),
        });
        expect(r.status).toBe(401);
    });

    test("unauthenticated app routes return login HTML", async () => {
        for (const path of [
            "/",
            "/kitchen/fridge",
            "/kitchen/groceries",
            "/recipes",
            "/settings",
            "/settings/household",
            "/settings/household/items",
            "/share?text=hello",
        ]) {
            const r = await app.request(`http://x${path}`);
            expect(r.status).toBe(200);
            const body = await r.text();
            expect(body, path).toContain('action="/approve"');
            expect(body, path).toContain("Foodable");
        }
    });

    test("GET /authorize is the api's: its answer is relayed as it came", async () => {
        fakeApi.on("GET", "/authorize", (req) => ({
            status: 303,
            headers: {
                location: `/login?ls=abc&echo=${req.query.get("client_id")}`,
            },
        }));
        try {
            const r = await app.request(
                "http://x/authorize?response_type=code&client_id=agent",
                { headers: { "x-forwarded-proto": "https" } },
            );
            expect(r.status).toBe(303);
            expect(r.headers.get("location")).toBe("/login?ls=abc&echo=agent");
            const seen = fakeApi.calls.find(
                (call) => call.path === "/authorize",
            );
            expect(seen?.raw.headers.get("x-foodable-client-proto")).toBe(
                "https",
            );
        } finally {
            fakeApi.reset();
        }
    });

    test("POST /approve that reaches the web is the api's sign-in: no nm_site, no loop", async () => {
        fakeApi.on("POST", "/approve", async (req) => {
            const form = new URLSearchParams(await req.raw.text());
            return new Response(null, {
                status: 303,
                headers: {
                    location: form.get("session_id") === "s1" ? "/" : "/login",
                    "set-cookie": "nm_session=fresh; Path=/; HttpOnly",
                },
            });
        });
        try {
            const r = await app.request("http://x/approve", {
                method: "POST",
                headers: {
                    "content-type": "application/x-www-form-urlencoded",
                },
                body: "session_id=s1&email=a%40b.c&password=pw",
            });
            expect(r.status).toBe(303);
            expect(r.headers.get("location")).toBe("/");
            expect(r.headers.getSetCookie()).toEqual([
                "nm_session=fresh; Path=/; HttpOnly",
            ]);
        } finally {
            fakeApi.reset();
        }
    });

    // Council C401: 767f9128 mounted only POST /register, GET /authorize,
    // POST /approve and POST /token, so any other method fell through to the
    // app's plain 404. The api answers those with a 405 problem+json, which a
    // person must never see.
    test("a method the sign-in paths never answered is the plain 404, never the api's JSON", async () => {
        const problem = () =>
            Response.json(
                { type: "about:blank", title: "Method Not Allowed" },
                {
                    status: 405,
                    headers: { "content-type": "application/problem+json" },
                },
            );
        for (const method of ["GET", "POST", "PUT", "DELETE", "PATCH"]) {
            for (const path of HANDED_OFF_PATHS)
                fakeApi.on(method, path, problem);
        }
        try {
            const wrong: [string, string][] = [
                ["GET", "/token"],
                ["GET", "/approve"],
                ["GET", "/register"],
                ["PUT", "/token"],
                ["DELETE", "/approve"],
                ["PATCH", "/register"],
                ["POST", "/authorize"],
                ["PUT", "/authorize"],
            ];
            for (const [method, path] of wrong) {
                const r = await app.request(`http://x${path}`, { method });
                expect([method, path, r.status]).toEqual([method, path, 404]);
                expect(r.headers.get("content-type")).toStartWith("text/plain");
                expect(await r.text()).not.toContain("{");
            }
            const handed = fakeApi.calls.filter((call) =>
                (HANDED_OFF_PATHS as readonly string[]).includes(call.path),
            );
            expect(handed).toEqual([]);
        } finally {
            fakeApi.reset();
        }
    });

    test("the web's own OAuth limiter is gone: /authorize past 30 a minute is still the api's answer", async () => {
        fakeApi.on("GET", "/authorize", () =>
            Response.json({ error: "invalid_request" }, { status: 400 }),
        );
        try {
            for (let i = 0; i < 35; i++) {
                const r = await app.request("http://x/authorize");
                expect(r.status).toBe(400);
            }
        } finally {
            fakeApi.reset();
        }
    });

    test("PWA manifest, service worker and icons are served", async () => {
        const manifest = await app.request("http://x/manifest.webmanifest");
        expect(manifest.status).toBe(200);
        expect(manifest.headers.get("content-type") ?? "").toContain(
            "application/manifest+json",
        );
        const json = (await manifest.json()) as { share_target?: unknown };
        expect(json.share_target).toMatchObject({ action: "/share" });

        const sw = await app.request("http://x/sw.js");
        expect(sw.status).toBe(200);
        expect(sw.headers.get("content-type") ?? "").toContain(
            "text/javascript",
        );
        expect(sw.headers.get("service-worker-allowed")).toBe("/");
        expect(sw.headers.get("cache-control")).toBe("no-cache");

        const touch = await app.request("http://x/apple-touch-icon.png");
        for (const path of [
            "/icon-192.png",
            "/icon-512.png",
            "/icon-maskable-512.png",
        ]) {
            const r = await app.request(`http://x${path}`);
            expect(r.status, path).toBe(200);
            expect(r.headers.get("content-type")).toBe("image/png");
            // Unversioned URLs: never immutable, same as the touch icon.
            expect(r.headers.get("cache-control"), path).toBe(
                touch.headers.get("cache-control"),
            );
        }
    });

    test("CSP has no third-party hosts", async () => {
        const r = await app.request("http://x/health");
        expect(r.headers.get("content-security-policy") ?? "").not.toContain(
            "fonts.googleapis.com",
        );
        expect(r.headers.get("content-security-policy") ?? "").not.toContain(
            "fonts.gstatic.com",
        );
        expect(r.headers.get("content-security-policy") ?? "").not.toContain(
            "cdn.jsdelivr.net",
        );
        expect(r.headers.get("content-security-policy") ?? "").not.toContain(
            "googletagmanager",
        );
        expect(r.headers.get("content-security-policy") ?? "").toContain(
            "img-src 'self' data:",
        );
        expect(r.headers.get("content-security-policy") ?? "").toContain(
            "script-src 'self' 'unsafe-inline'",
        );
        expect(r.headers.get("content-security-policy") ?? "").toContain(
            "worker-src 'self'",
        );
        expect(r.headers.get("content-security-policy") ?? "").toContain(
            "manifest-src 'self'",
        );
    });
});

describe("the sign-in form", () => {
    /** The whole `<input …>` tag that carries `needle`, found by position. */
    function inputWith(html: string, needle: string): string {
        const at = html.indexOf(needle);
        expect(at, needle).toBeGreaterThan(-1);
        return html.slice(
            html.lastIndexOf("<input", at),
            html.indexOf(">", at) + 1,
        );
    }

    async function loginHtml(): Promise<string> {
        const r = await app.request("http://x/");
        expect(r.status).toBe(200);
        return r.text();
    }

    test("posts the same route, method, fields and autocomplete values", async () => {
        const html = await loginHtml();
        expect(html).toContain(
            '<form method="POST" action="/approve" class="auth-form fd-auth__form" data-turbo="false">',
        );
        expect(inputWith(html, 'name="session_id"')).toMatch(
            /^<input type="hidden" name="session_id" value="[^"]+" \/>$/,
        );
        const email = inputWith(html, 'id="email"');
        expect(email).toContain('name="email"');
        expect(email).toContain('type="text"');
        expect(email).toContain('autocomplete="username"');
        expect(email).toContain('autocapitalize="none"');
        expect(email).toContain("required");
        const password = inputWith(html, 'id="password"');
        expect(password).toContain('name="password"');
        expect(password).toContain('type="password"');
        expect(password).toContain('autocomplete="current-password"');
        expect(password).toContain("required");
        expect(html).toContain('name="action" value="login"');
    });

    test("the password box never blocks a password the server would accept", async () => {
        // Sign in takes any password that matches, however short: an account
        // made before the household's 12 character minimum still gets in.
        const store = createMemoryAuthStore();
        const short = "x".repeat(MIN_PASSWORD_LENGTH - 6);
        await store.insertUser({
            email: "old@example.com",
            passwordHash: await Bun.password.hash(short, "bcrypt"),
        });
        expect(await signIn(store, "old@example.com", short)).toBeString();
        const password = inputWith(await loginHtml(), 'id="password"');
        expect(password).not.toContain("minlength");
        expect(password).not.toContain("maxlength");
    });

    test("a new account's password still has the household minimum, answered in place", async () => {
        const store = createMemoryAuthStore();
        await expect(
            signUp(
                store,
                "new@example.com",
                "x".repeat(MIN_PASSWORD_LENGTH - 1),
            ),
        ).rejects.toThrow(`at least ${MIN_PASSWORD_LENGTH} characters`);
    });

    test("is the Brand hero, two fields and one button, with the legal line under it", async () => {
        const html = await loginHtml();
        expect(html).toContain("fd-brand-hero__title");
        expect(html).toContain("Your household's kitchen, in one place.");
        expect(html.match(/class="fd-field"/g)?.length).toBe(2);
        expect(html.match(/<button /g)?.length).toBe(1);
        expect(html).toContain(
            "By continuing you confirm you're 16 or older and agree to the Terms and Privacy Policy.",
        );
        expect(html).not.toContain("auth-card");
        expect(html).not.toContain("error-banner");
    });
});

describe("cannot republish the marketing site", () => {
    test("gen:all builds the tokens and login only; the marketing generators are gone", async () => {
        // The absence checks below only mean something when the cwd is the app.
        expect(
            await Bun.file("./src/index.ts").exists(),
            "the app tests run from apps/server (bun run test)",
        ).toBe(true);
        type Pkg = { scripts: Record<string, string> };
        // The root delegates: login to the app, tokens to packages/tokens.
        const root = (await Bun.file("../../package.json").json()) as Pkg;
        const app = (await Bun.file("./package.json").json()) as Pkg;
        const tokens = (await Bun.file(
            "../../packages/tokens/package.json",
        ).json()) as Pkg;
        expect(app.scripts["gen:pages"]).toBe(
            "bun --no-env-file scripts/gen-login.ts",
        );
        expect(tokens.scripts["gen:tokens"]).toBe(
            "bun --no-env-file gen-tokens.ts",
        );
        expect(root.scripts["gen:pages"]).toBe(
            "bun run --cwd apps/server gen:pages",
        );
        expect(root.scripts["gen:tokens"]).toBe(
            "bun run --cwd packages/tokens gen:tokens",
        );
        // Tokens first: the login head reads the theme colours from them.
        expect(root.scripts["gen:all"]).toBe(
            "bun run gen:tokens && bun run gen:pages",
        );
        for (const path of MARKETING_GENERATORS) {
            expect(await Bun.file(path).exists(), path).toBe(false);
        }
        const genLogin = await Bun.file("./scripts/gen-login.ts").text();
        expect(genLogin).toContain("removeStaleMarketingHtml");
        expect(genLogin).toContain("public/index.html");
        expect(genLogin).toContain("public/llms.txt");
    });

    test("the English login template is present (gen:all, or the test preload when missing)", async () => {
        expect(await Bun.file("./public/login.html").exists()).toBe(true);
        expect(await Bun.file("./public/de/login.html").exists()).toBe(false);
    });

    test("bun run gen:all does not write marketing HTML", async () => {
        await Bun.write(
            "public/index.html",
            "<!doctype html><title>stale marketing</title>",
        );
        // gen:all is a root script (tokens live in packages/tokens).
        const proc = Bun.spawn(["bun", "run", "--cwd", "../..", "gen:all"], {
            stdout: "pipe",
            stderr: "pipe",
        });
        const [stdout, stderr, exitCode] = await Promise.all([
            new Response(proc.stdout).text(),
            new Response(proc.stderr).text(),
            proc.exited,
        ]);
        expect(exitCode, `${stderr}\n${stdout}`).toBe(0);
        for (const file of [
            "public/index.html",
            "public/tools.html",
            "public/privacy.html",
            "public/terms.html",
            "public/alternatives/index.html",
            "public/sitemap.xml",
            "public/llms.txt",
        ]) {
            expect(await Bun.file(file).exists(), file).toBe(false);
        }
        expect(await Bun.file("public/login.html").exists()).toBe(true);
    });
});
