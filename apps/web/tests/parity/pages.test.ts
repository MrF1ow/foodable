// Q44: every GET page route has a golden. The routes are read off the composed
// app, so a route added tomorrow fails here until it is in
// scripts/parity/page-routes.ts and `bun run parity:pages` has recorded it.
import { describe, expect, test } from "bun:test";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { Hono } from "hono";
import {
    API_ROUTES,
    NOT_PAGES,
    PAGE_ROUTES,
    PAGE_VIEWERS,
    scanGetRoutes,
} from "../../../../scripts/parity/page-routes.js";
import { PAGES_DIR, walk } from "./golden-files.js";
import { pageRequests, refuseServerError } from "./pages-record.js";
import { seedId } from "./spec.js";

// The app is imported the way index.test.ts does: nothing listens, and no
// database is touched until a request needs one.
process.env.OAUTH_CLIENT_ID ??= "parity-client";
process.env.OAUTH_CLIENT_SECRET ??= "parity-client-secret";
process.env.SESSION_SECRET ??= "parity-session-secret-0123456789abcdef";
const { app } = await import("../../src/index.js");

const PAGES = join(PAGES_DIR, "pages");
/** The page goldens: the .html files (a request that wrote rows has a .rows.json beside it). */
const htmlGoldens = () => walk(PAGES).filter((p) => p.endsWith(".html"));

/** Every route that can answer a GET: declared with get(), or for every method. */
function getRoutes(): string[] {
    return scanGetRoutes(app.routes);
}

describe("recording a page", () => {
    test("a 5xx is refused, naming gen:pages", () => {
        expect(() => refuseServerError("/", "anon", 500)).toThrow(
            /bun run gen:pages/,
        );
        expect(() => refuseServerError("/x", "owner", 503)).toThrow(/503/);
    });

    test("a 2xx, 3xx and 4xx are recorded as they are", () => {
        for (const status of [200, 303, 401, 404])
            expect(() =>
                refuseServerError("/x", "owner", status),
            ).not.toThrow();
    });
});

describe("page routes", () => {
    test("the scan sees the app's routes", () => {
        expect(getRoutes().length).toBeGreaterThan(60);
        expect(getRoutes()).toContain("/recipes/:id");
    });

    test("a route declared for every method, or for GET among others, is scanned too", () => {
        const sub = new Hono();
        sub.get("/by-get", (c) => c.html("a"));
        sub.all("/by-all", (c) => c.html("b"));
        sub.on(["GET", "POST"], "/by-on", (c) => c.html("c"));
        sub.on("POST", "/post-only", (c) => c.html("d"));
        sub.post("/post", (c) => c.html("e"));
        expect(scanGetRoutes(sub.routes)).toEqual([
            "/by-all",
            "/by-get",
            "/by-on",
        ]);
    });

    test("the app's own all-method routes are in the scan, so they must be listed", () => {
        const routes = getRoutes();
        // /register, /approve and /token are handed to the api on POST
        // only (767f9128's methods), so they are no GET route of the web.
        for (const p of ["/authorize", "/s/*"]) expect(routes).toContain(p);
    });

    test("what the api serves since P18 is no route of the web", () => {
        const routes = new Set(getRoutes());
        expect(
            API_ROUTES.map((r) => r.pattern).filter((p) => routes.has(p)),
        ).toEqual([]);
    });

    test("every GET route is a page with goldens, or is listed as not a page, and not both", () => {
        const pages = new Set(PAGE_ROUTES.map((r) => r.pattern));
        const others = new Set(NOT_PAGES.map((r) => r.pattern));
        const routes = getRoutes();
        const unlisted = routes.filter((p) => !pages.has(p) && !others.has(p));
        expect(unlisted).toEqual([]);
        expect([...pages].filter((p) => others.has(p))).toEqual([]);
    });

    test("nothing is listed that the app no longer serves", () => {
        const routes = new Set(getRoutes());
        const stale = [...PAGE_ROUTES, ...NOT_PAGES]
            .map((r) => r.pattern)
            .filter((p) => !routes.has(p));
        expect(stale).toEqual([]);
    });

    test("a route with parameters says what they are, and a route without says nothing", () => {
        for (const route of PAGE_ROUTES) {
            const names = [...route.pattern.matchAll(/:(\w+)/g)].map(
                (m) => m[1]!,
            );
            if (names.length === 0) {
                expect(route.params).toBeUndefined();
                continue;
            }
            expect(route.params?.length).toBeGreaterThan(0);
            for (const params of route.params!) {
                expect(Object.keys(params).sort()).toEqual([...names].sort());
            }
        }
    });

    test("every page, for each viewer who asks for it, has a golden", () => {
        const missing: string[] = [];
        for (const req of pageRequests()) {
            for (const viewer of req.viewers) {
                const path = join(PAGES, `${req.file}.${viewer}.html`);
                if (!existsSync(path))
                    missing.push(`${req.file}.${viewer}.html`);
            }
        }
        expect(missing).toEqual([]);
    });

    test("every page is asked for by the four signed-in viewers, and the public ones by a signed-out viewer too", () => {
        for (const route of PAGE_ROUTES) {
            // A route that names its own viewers (the share and sign-in pages,
            // the data routes of the web app, a query case) is asked for by
            // them alone.
            if (route.viewers) continue;
            for (const req of pageRequests([route]))
                for (const v of ["owner", "admin", "member", "nohome"] as const)
                    expect(req.viewers).toContain(v);
        }
        const anon = pageRequests().filter((r) => r.viewers.includes("anon"));
        expect(new Set(anon.map((r) => r.pattern))).toEqual(
            new Set(["/", "/login", "/s/:file", "/authorize"]),
        );
    });

    test("a golden belongs to a page: no stray files", () => {
        const expected = new Set<string>();
        for (const req of pageRequests()) {
            for (const viewer of req.viewers) {
                expected.add(`${req.file}.${viewer}.html`);
                expected.add(`${req.file}.${viewer}.flag-on.html`);
                // The rows a request changed, where it changed any.
                expected.add(`${req.file}.${viewer}.rows.json`);
                expected.add(`${req.file}.${viewer}.flag-on.rows.json`);
            }
        }
        const stray = walk(PAGES)
            .map((p) => p.slice(PAGES.length + 1))
            .filter((p) => !expected.has(p));
        expect(stray).toEqual([]);
    });

    test("each golden says how the page answered, then holds its text", () => {
        for (const path of htmlGoldens()) {
            const text = readFileSync(path, "utf8");
            expect(text).toMatch(/^<!-- parity: status=\d{3} content-type=/);
            expect(text.endsWith("\n")).toBe(true);
        }
    });

    test("a golden holds no angle-bracket placeholder: the text stays valid HTML", () => {
        for (const path of walk(PAGES)) {
            expect(readFileSync(path, "utf8")).not.toMatch(/<(id|ts|date|md):/);
        }
    });

    test("the owner's pages are not the sign-in page, and the person with no household is told so", () => {
        const owner = readFileSync(join(PAGES, "index.owner.html"), "utf8");
        const nohome = readFileSync(
            join(PAGES, "settings.nohome.html"),
            "utf8",
        );
        expect(owner).toContain("status=200");
        expect(nohome).toContain("status=403");
    });

    test("a signed-out viewer is recorded: the sign-in page, and a share link's public page", () => {
        const signIn = readFileSync(join(PAGES, "index.anon.html"), "utf8");
        expect(signIn).toContain("status=200");
        expect(signIn).toContain('name="session_id" value="{{id:1}}"');
        // The public share pages are what a signed-out visitor sees: with the
        // flag on the seed's live link opens, and a made-up token never does.
        const sharedDir = join(PAGES, "s");
        const anonShared = readdirSync(sharedDir).filter((f) =>
            f.endsWith(".anon.flag-on.html"),
        );
        expect(
            anonShared.some((f) =>
                readFileSync(join(sharedDir, f), "utf8").includes("status=200"),
            ),
        ).toBe(true);
        expect(
            readFileSync(join(sharedDir, "not-a-token.anon.html"), "utf8"),
        ).toContain("status=404");
    });

    test("/authorize is recorded: the api's sign-in for the seed's client, and each refusal", () => {
        const dir = join(PAGES, "authorize");
        const valid = readFileSync(join(dir, "valid.anon.html"), "utf8");
        // The web hands /authorize to the api (P15, F156); the api sends a
        // valid request to its sign-in page for that pending sign-in (Q42).
        expect(valid).toContain("status=302");
        expect(valid).toContain("location=/login?ls={{id:1}}");
        // A signed-in person gets the same page: there is no separate consent step.
        expect(readFileSync(join(dir, "valid.owner.html"), "utf8")).toBe(valid);
        const refusals: Record<string, string> = {
            "unknown-client": "invalid_client",
            "bad-redirect": "redirect_uri is not allowed",
            "no-challenge": "code_challenge is required",
            "wrong-method": "code_challenge_method must be S256",
            "wrong-type": "unsupported_response_type",
            "missing-state": "client_id, redirect_uri, and state are required",
        };
        for (const [name, says] of Object.entries(refusals)) {
            const text = readFileSync(join(dir, `${name}.anon.html`), "utf8");
            expect(text).toContain("status=400");
            expect(text).toContain(says);
        }
    });

    test("each golden's first line carries the static security headers (C14)", () => {
        for (const path of htmlGoldens()) {
            const first = readFileSync(path, "utf8").split("\n", 1)[0]!;
            for (const name of [
                "content-security-policy",
                "x-frame-options",
                "x-content-type-options",
                "referrer-policy",
                "vary",
            ])
                expect(first, `${path}: ${name}`).toContain(` ${name}=`);
        }
        const first = readFileSync(
            join(PAGES, "kitchen", "fridge.owner.html"),
            "utf8",
        ).split("\n", 1)[0]!;
        expect(first).toContain(
            "content-security-policy=default-src 'self'; script-src 'self'",
        );
        expect(first).toContain("frame-ancestors 'none'");
        expect(first).toContain(" x-frame-options=DENY ");
        expect(first).toContain(" x-content-type-options=nosniff ");
        expect(first).toContain(" referrer-policy=no-referrer ");
        expect(first).toMatch(/ vary=Origin/);
    });

    test("a response that is not a page says so in its own headers: an avatar is sandboxed", () => {
        const first = readFileSync(
            join(PAGES, "avatars", "user-2.owner.html"),
            "utf8",
        ).split("\n", 1)[0]!;
        expect(first).toContain(
            "content-security-policy=default-src 'none'; sandbox",
        );
        expect(first).toContain(" content-disposition=inline ");
    });

    test("the assets' hashes are recorded for the files the app serves", () => {
        const assets = JSON.parse(
            readFileSync(join(PAGES_DIR, "assets.json"), "utf8"),
        ) as Record<string, { status: number; sha256: string }>;
        for (const path of [
            "/app.css",
            "/app.js",
            "/app-v2.css",
            "/app-v2.js",
        ]) {
            expect(assets[path]?.status).toBe(200);
            expect(assets[path]?.sha256).toMatch(/^[0-9a-f]{64}$/);
        }
        expect(readdirSync(PAGES).length).toBeGreaterThan(5);
    });
});

describe("a signed-out visitor, for every page route (C17)", () => {
    type Entry = {
        path: string;
        meta: string;
        body_sha256: string;
        body_bytes: number;
        flag_on?: unknown;
    };
    const signedOut = JSON.parse(
        readFileSync(join(PAGES_DIR, "signed-out.json"), "utf8"),
    ) as Record<string, Entry>;
    const signInHash = () => {
        // The page `/` answers with no cookie: every app path answers it too.
        const text = readFileSync(join(PAGES, "index.anon.html"), "utf8");
        return new Bun.CryptoHasher("sha256")
            .update(text.slice(text.indexOf("\n") + 1, -1))
            .digest("hex");
    };

    test("every request has a signed-out answer, in full or in signed-out.json, and nothing else is in it", () => {
        const kept = pageRequests().filter((r) => r.viewers.includes("anon"));
        const compact = pageRequests().filter(
            (r) => !r.viewers.includes("anon"),
        );
        expect(Object.keys(signedOut).sort()).toEqual(
            compact.map((r) => r.file).sort(),
        );
        for (const req of kept)
            expect(existsSync(join(PAGES, `${req.file}.anon.html`))).toBe(true);
        expect(compact.length).toBeGreaterThan(50);
    });

    test("an app path asked for with no cookie answers the sign-in page, byte for byte", () => {
        const hash = signInHash();
        const answers = Object.entries(signedOut).filter(([, e]) =>
            e.meta.startsWith("status=200 "),
        );
        expect(answers.length).toBeGreaterThan(40);
        for (const [file, entry] of answers) {
            expect(entry.body_sha256, file).toBe(hash);
            expect(entry.meta, file).toContain("content-type=text/html");
        }
    });

    test("what does not answer the sign-in page is a redirect, and is named", () => {
        const others = Object.entries(signedOut)
            .filter(([, e]) => !e.meta.startsWith("status=200 "))
            .map(([file, e]) => [
                file,
                e.meta.split(" ")[0],
                / location=(\S+)/.exec(e.meta)?.[1],
            ]);
        expect(others).toEqual([
            ["logout", "status=302", "/"],
            ["nutrition/layout", "status=301", "/"],
            ["settings/display", "status=301", "/settings"],
            ["settings/export", "status=301", "/settings"],
            [
                "settings/household-settings",
                "status=301",
                "/settings/household",
            ],
        ]);
    });

    test("the signed-out JSON routes are the sign-in page too, not data", () => {
        for (const file of [
            "api/log/search/milk",
            "api/foods/search/milk",
            "avatars/user-2",
        ]) {
            const entry = signedOut[file]!;
            expect(entry.body_sha256).toBe(signInHash());
        }
    });
});

describe("the web's data routes are recorded (C18)", () => {
    const text = (file: string) => readFileSync(join(PAGES, file), "utf8");
    const body = (file: string) => text(file).split("\n").slice(1).join("\n");

    test("the seven routes are pages with goldens, not on the not-a-page list", () => {
        const listed = new Set(NOT_PAGES.map((r) => r.pattern));
        for (const pattern of [
            "/api/log/search",
            "/api/log/meal/:id",
            "/api/foods/search",
            "/avatars/:userId",
            "/share/probe",
            "/logout",
            "/nutrition/layout",
        ]) {
            expect(listed.has(pattern), pattern).toBe(false);
            const route = PAGE_ROUTES.find((r) => r.pattern === pattern);
            expect(route?.viewers, pattern).toEqual(["owner", "member"]);
        }
    });

    test("a search answers JSON with the household's foods, differently for each member", () => {
        const owner = JSON.parse(body("api/log/search/milk.owner.html")) as {
            groups: { kind: string }[];
        };
        expect(owner.groups.length).toBeGreaterThan(0);
        expect(text("api/log/search/milk.owner.html")).toContain(
            "content-type=application/json",
        );
        expect(text("api/log/search/milk.owner.html")).toContain(
            "x-ratelimit-remaining=",
        );
        expect(body("api/log/search/empty.owner.html")).not.toBe(
            body("api/log/search/empty.member.html"),
        );
    });

    test("a brand finds the household's barcoded product; a barcode typed as a search word is only a word", () => {
        const foods = JSON.parse(
            body("api/foods/search/kirkland.owner.html"),
        ) as { foods: { name: string; barcode: string | null }[] };
        expect(foods.foods[0]).toMatchObject({
            name: "Kirkland Large Eggs",
            barcode: "0096619000013",
        });
        expect(body("api/log/search/kirkland.owner.html")).toContain(
            "Kirkland Large Eggs",
        );
        // No household food is named by it: only what Open Food Facts answered.
        expect(body("api/foods/search/barcode.owner.html")).not.toContain(
            "Kirkland",
        );
    });

    test("a past meal is the owner's own: another member gets a 404, so does a made-up id", () => {
        expect(text("api/log/meal/meal-1.owner.html")).toContain("status=200");
        expect(text("api/log/meal/meal-1.member.html")).toContain("status=404");
        expect(text("api/log/meal/meal-8.member.html")).toContain("status=200");
        expect(text("api/log/meal/meal-99999.owner.html")).toContain(
            "status=404",
        );
        expect(text("api/log/meal/not-a-uuid.owner.html")).toContain(
            "status=404",
        );
        expect(body("api/log/meal/meal-1.owner.html")).toContain(
            "Scrambled eggs and toast",
        );
    });

    test("an avatar keeps its status, headers and a hash of its body; a person without one is a 404", () => {
        const png = text("avatars/user-2.member.html");
        expect(png).toContain("status=200 content-type=image/png");
        expect(png).toContain(" etag=");
        expect(png).toMatch(/\nsha256=[0-9a-f]{64} bytes=\d+\n$/);
        for (const file of [
            "avatars/user-1.owner.html",
            "avatars/user-99999.owner.html",
            "avatars/not-a-uuid.owner.html",
        ])
            expect(text(file)).toContain("status=404");
    });

    test("/logout records its redirect and the cookie it clears", () => {
        const first = text("logout.owner.html").split("\n", 1)[0]!;
        expect(first).toContain("status=302");
        expect(first).toContain("location=/");
        // The api's session cookie (Q43); a leftover nm_site is cleared only
        // when the browser sends one, which the recorder's viewers do not.
        expect(first).toContain(
            "set-cookie=nm_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
        );
        expect(first).not.toContain("nm_site");
    });

    test("/nutrition/layout redirects to Today for good, and the share probe shows what arrived", () => {
        const layout = text("nutrition/layout.owner.html").split("\n", 1)[0]!;
        expect(layout).toContain("status=301");
        expect(layout).toContain("location=/");
        const probe = body("share/probe/shared.owner.html");
        expect(probe).toContain("Share probe");
        expect(probe).toContain("Pasta");
        expect(probe).toContain("example.com/pasta");
    });
});

describe("the queries that change a page are recorded (C22)", () => {
    const text = (file: string) => readFileSync(join(PAGES, file), "utf8");

    // What each page reads from its query string (routes/*.ts), as the plan
    // names them. A page route in this table needs a recorded case for each.
    const READS: Record<string, string[]> = {
        "/": ["member", "date"],
        "/trends": ["member", "month", "range"],
        "/notifications": ["bucket"],
        "/recipes": ["q", "filter", "plan_date"],
        "/recipes/:id": [
            "member",
            "cook",
            "ingredient",
            "add",
            "plan",
            "imported",
        ],
        "/recipes/:id/cook/preview": ["servings"],
        "/recipes/:id/compare": ["make"],
        "/kitchen/fridge": ["item", "add"],
        "/kitchen/groceries": ["line", "put-away", "store"],
        "/kitchen/usuals": ["store", "q", "food"],
        "/kitchen/usuals/add/barcode/:code": ["store"],
        "/settings/saved": ["q"],
    };

    test("every query a page reads has a recorded case, with seeded ids", () => {
        const missing: string[] = [];
        for (const [pattern, names] of Object.entries(READS)) {
            const cases = PAGE_ROUTES.filter(
                (r) => r.pattern === pattern && r.query,
            );
            for (const name of names) {
                if (
                    !cases.some((r) =>
                        new URLSearchParams(r.query!.slice(1)).has(name),
                    )
                )
                    missing.push(`${pattern}?${name}=`);
            }
        }
        expect(missing).toEqual([]);
    });

    test("a case names its person or row by a seed id, never by a literal id", () => {
        const literal = PAGE_ROUTES.filter(
            (r) =>
                r.pattern in READS &&
                /[0-9a-f]{8}-[0-9a-f]{4}-/.test(r.query ?? ""),
        ).map((r) => `${r.pattern}${r.query}`);
        expect(literal).toEqual([]);
        // The recorded request asks for the id the seed made.
        const mia = pageRequests().find((r) => r.file === "trends/member-mia")!;
        expect(mia.path).toBe(`/trends?member=${seedId("user", 3)}`);
        // And a date is the household's, counted from the frozen day.
        const plan = pageRequests().find(
            (r) => r.file === "recipes/plan-date",
        )!;
        expect(plan.path).toBe("/recipes?plan_date=2026-12-02");
    });

    /**
     * The cases whose page is the default one, on purpose, each with why. A
     * golden that is the same as the default says what a port must not show.
     */
    const SAME_AS_DEFAULT = new Map<string, string>([
        ["index/member-mia.member", "a member's own day is the default"],
        [
            "index/member-mia.nohome",
            "a person with no household is shown no one's day",
        ],
        ["trends/member-mia.nohome", "no household, no one's trends"],
        ["trends/month.owner", "the page reads ?month and has no month card"],
        [
            "recipes/recipe-1/add.member",
            "a member cannot add an ingredient: the sheet stays shut",
        ],
        [
            "recipes/recipe-1/ingredient.member",
            "a member cannot edit an ingredient: the sheet stays shut",
        ],
        [
            "recipes/recipe-1/member-mia.member",
            "a member's own version is the default",
        ],
        ["recipes/recipe-1/member-mia.nohome", "no household, no one's recipe"],
        [
            "recipes/recipe-1/member-unknown.owner",
            "an id that is no one's falls back to the recipe itself",
        ],
        [
            "recipes/recipe-3/member-mia.member",
            "a member's own version is the default",
        ],
        ["recipes/recipe-3/member-mia.nohome", "no household, no one's recipe"],
        [
            "settings/ai-connections/household-off.nohome",
            "no household: the 403 is the same whatever the switch says",
        ],
        [
            "recipes/recipe-1/cook/preview/servings-0.owner",
            "no servings and zero servings are the same refusal",
        ],
    ]);

    /**
     * Every query case of a page that is also recorded without its query: the
     * golden's file name and the viewer. The default page is the same name
     * without the case's last part.
     */
    const defaultOf = (file: string) => file.slice(0, file.lastIndexOf("/"));
    const cases = () =>
        pageRequests()
            .filter(
                (r) =>
                    r.name !== undefined &&
                    pageRequests().some((d) => d.file === defaultOf(r.file)),
            )
            .flatMap((r) => r.viewers.map((v) => ({ file: r.file, viewer: v })))
            .filter(({ file, viewer }) =>
                existsSync(join(PAGES, `${defaultOf(file)}.${viewer}.html`)),
            );
    /** The page without the status line's route-specific part, to tell a different page from a different redirect. */
    const same = (file: string, viewer: string) =>
        text(`${file}.${viewer}.html`) ===
        text(`${defaultOf(file)}.${viewer}.html`);

    test("a case shows something the default page does not, except the ones listed", () => {
        const all = cases();
        expect(all.length).toBeGreaterThan(60);
        const unexpected = all
            .filter(({ file, viewer }) => same(file, viewer))
            .map(({ file, viewer }) => `${file}.${viewer}`)
            .filter((id) => !SAME_AS_DEFAULT.has(id));
        expect(unexpected).toEqual([]);
    });

    test("a listed case is still the default page (a stale excuse is a bug)", () => {
        const stale = [...SAME_AS_DEFAULT.keys()].filter((id) => {
            const dot = id.lastIndexOf(".");
            return !same(id.slice(0, dot), id.slice(dot + 1));
        });
        expect(stale).toEqual([]);
    });

    test("the owner opening another member's version of a recipe sees that version", () => {
        const base = text("recipes/recipe-1.owner.html");
        const mia = text("recipes/recipe-1/member-mia.owner.html");
        expect(mia).not.toBe(base);
        expect(mia).toContain("Mia Member");
    });

    test("a sheet opened by the address is open in the page, and shut in the default", () => {
        for (const [file, marker] of [
            ["kitchen/fridge/add.owner.html", "open"],
            ["kitchen/groceries/put-away.owner.html", "open"],
        ] as const) {
            expect(text(file), file).toContain(marker);
        }
        expect(text("recipes/recipe-1/cook.owner.html")).not.toBe(
            text("recipes/recipe-1.owner.html"),
        );
    });

    test("a cook preview asks for servings: none is a refusal, 2 is a preview", () => {
        expect(text("recipes/recipe-1/cook/preview.owner.html")).toContain(
            "status=400",
        );
        expect(
            text("recipes/recipe-1/cook/preview/servings-2.owner.html"),
        ).toContain("status=200");
        expect(
            text("recipes/recipe-1/cook/preview/servings-1000.owner.html"),
        ).toContain("status=400");
    });
});

describe("the rows a page writes are recorded (C21)", () => {
    type RowDiff = {
        inserted?: unknown[];
        updated?: { key: string; changes: Record<string, unknown> }[];
        deleted?: unknown[];
    };
    const rowFiles = () => walk(PAGES).filter((p) => p.endsWith(".rows.json"));
    const rowsOf = (file: string) =>
        JSON.parse(readFileSync(join(PAGES, file), "utf8")) as Record<
            string,
            RowDiff
        >;
    const rel = (p: string) => p.slice(PAGES.length + 1);

    test("a rows file is canonical JSON for a page that has a golden, and says what changed", () => {
        const files = rowFiles();
        expect(files.length).toBeGreaterThan(0);
        for (const path of files) {
            const raw = readFileSync(path, "utf8");
            const parsed = JSON.parse(raw) as Record<string, RowDiff>;
            expect(raw, rel(path)).toBe(JSON.stringify(parsed, null, 2) + "\n");
            const html = rel(path).replace(/\.rows\.json$/, ".html");
            // `.flag-on.rows.json` belongs to the page `.html` (or its flag-on twin).
            expect(
                existsSync(join(PAGES, html)) ||
                    existsSync(
                        join(PAGES, html.replace(/\.flag-on\.html$/, ".html")),
                    ),
                rel(path),
            ).toBe(true);
            // Only a flag-on file may say "nothing changed".
            if (!rel(path).endsWith(".flag-on.rows.json"))
                expect(Object.keys(parsed).length, rel(path)).toBeGreaterThan(
                    0,
                );
            // The tool analytics are a tool's, never a page's.
            expect(Object.keys(parsed)).not.toContain("tool_analytics");
        }
    });

    test("the first sync of a household's notifications inserts them, once in the run", () => {
        const inserting = rowFiles().filter(
            (p) =>
                (JSON.parse(readFileSync(p, "utf8")) as Record<string, RowDiff>)
                    .notifications?.inserted,
        );
        expect(inserting.map(rel)).toEqual([
            "foods/by-barcode/0000000000000.owner.rows.json",
        ]);
        expect(
            rowsOf("foods/by-barcode/0000000000000.owner.rows.json")
                .notifications!.inserted,
        ).toHaveLength(21);
    });

    test("/notifications marks what it lists as read, for the owner, the admin and a member", () => {
        for (const viewer of ["owner", "admin", "member"]) {
            const rows = rowsOf(`notifications.${viewer}.rows.json`);
            expect(Object.keys(rows)).toEqual(["notifications"]);
            const updated = rows.notifications!.updated!;
            expect(updated.length).toBe(7);
            for (const row of updated)
                expect(Object.keys(row.changes)).toEqual(["read_at"]);
        }
    });

    test("a barcode search fills the food cache from the stubbed catalog", () => {
        const rows = rowsOf("api/foods/search/barcode.owner.rows.json");
        expect(Object.keys(rows)).toEqual(["food_cache"]);
        expect(rows.food_cache!.inserted!.length).toBeGreaterThan(0);
    });

    test("only these requests write: any other page or data route leaves every table as it was", () => {
        expect(rowFiles().map(rel).sort()).toEqual([
            "api/foods/search/barcode.owner.rows.json",
            "foods/by-barcode/0000000000000.owner.rows.json",
            "notifications.admin.rows.json",
            "notifications.member.rows.json",
            "notifications.owner.rows.json",
        ]);
    });

    test("the page after the mark-read shows the bell without its unread dot", () => {
        // /notifications sorts before /nutrition... but /kitchen/* comes before it:
        // the pages drawn before the owner opens the inbox show the dot, the ones
        // after do not. That is the order dependence the README states.
        const before = readFileSync(
            join(PAGES, "kitchen", "fridge.owner.html"),
            "utf8",
        );
        const after = readFileSync(join(PAGES, "recipes.owner.html"), "utf8");
        expect(before).toContain("fd-bell--unread");
        expect(after).not.toContain("fd-bell--unread");
    });
});

// The admin holds the managers' rights and none of the owner's, and has no
// goals. A page that branches on the role or on goals shows it only to her (C28).
describe("the admin is recorded: the managers' pages and the first-run Today and Trends (C28)", () => {
    const text = (file: string) => readFileSync(join(PAGES, file), "utf8");
    const status = (file: string) =>
        /^<!-- parity: status=(\d{3})/.exec(text(file))![1];
    const page = (route: string, who: string) => `${route}.${who}.html`;

    test("the admin is a page viewer, between the owner and the member", () => {
        expect(PAGE_VIEWERS.map((v) => v.id)).toEqual([
            "owner",
            "admin",
            "member",
            "nohome",
            "anon",
        ]);
        expect(PAGE_VIEWERS.find((v) => v.id === "admin")!.user).toBe(2);
    });

    test("every default route that the household's settings, stores, restock, timezone, places, product score, recipes, Today, Trends and notifications name has a page for her", () => {
        for (const route of [
            "settings/household",
            "settings/household/stores",
            "settings/household/stores/store-1",
            "settings/household/restock",
            "settings/household/timezone",
            "settings/household/places",
            "settings/product-score",
            "settings/product-score/household",
            "recipes",
            "recipes/recipe-1",
            "recipes/recipe-3",
            "recipes/recipe-1/compare",
            "recipes/recipe-1/versions",
            "recipes/recipe-1/member-mia",
            "recipes/recipe-3/member-mia",
            "index",
            "trends",
            "notifications",
        ])
            expect(existsSync(join(PAGES, page(route, "admin"))), route).toBe(
                true,
            );
    });

    test("the managers' pages open for her and shut for a member; the owner's own stay shut to her", () => {
        for (const route of [
            "settings/household/timezone",
            "settings/product-score/household",
            "recipes/recipe-1/versions",
        ]) {
            expect(status(page(route, "owner")), route).toBe("200");
            expect(status(page(route, "admin")), route).toBe("200");
            expect(status(page(route, "member")), route).toBe("403");
        }
        // Rotating the household's token is the owner's: she is sent on, the admin is refused.
        expect(status(page("settings/household/rotate-token", "owner"))).toBe(
            "303",
        );
        expect(status(page("settings/household/rotate-token", "admin"))).toBe(
            "403",
        );
    });

    test("the stores' actions are the managers': the admin has the menu, a member does not, and her page is her own", () => {
        const stores = (who: string) =>
            text(page("settings/household/stores", who));
        expect(stores("admin")).toContain("Reorder");
        expect(stores("owner")).toContain("Reorder");
        expect(stores("member")).not.toContain("Reorder");
        expect(stores("admin")).toContain("Adam Admin");
        // What the owner has that she does not: the household page's own controls.
        expect(text(page("settings/household", "admin"))).not.toBe(
            text(page("settings/household", "owner")),
        );
        expect(text(page("settings/household", "admin"))).not.toBe(
            text(page("settings/household", "member")),
        );
    });

    test("a recipe is the owner's to change for others: her page is not the member's, and her cook-for-Mia sheet is not the owner's", () => {
        expect(text(page("recipes/recipe-1", "admin"))).not.toBe(
            text(page("recipes/recipe-1", "member")),
        );
        expect(text(page("recipes/recipe-1/cook-for-mia", "admin"))).not.toBe(
            text(page("recipes/recipe-1/cook-for-mia", "owner")),
        );
        expect(
            text(page("recipes/recipe-1/compare/make-for-mia", "admin")),
        ).not.toBe(
            text(page("recipes/recipe-1/compare/make-for-mia", "owner")),
        );
    });

    test("she has no goals: Today says there is no calorie goal and Trends says to log meals, where the owner sees her goal and her averages", () => {
        const today = text(page("index", "admin"));
        expect(today).toContain("no calorie goal");
        expect(text(page("index", "owner"))).not.toContain("no calorie goal");
        expect(text(page("index", "owner"))).toContain("of 2,200 kcal");
        const trends = text(page("trends", "admin"));
        expect(trends).toContain("Log meals to see trends here.");
        expect(text(page("trends", "owner"))).not.toContain(
            "Log meals to see trends here.",
        );
    });
});

// The owner's household-wide "Any agent can delete" turned Off, as every role
// opens Settings › AI connections (C27).
describe("the household's delete switch Off is recorded on the AI connections page (C27)", () => {
    const text = (file: string) => readFileSync(join(PAGES, file), "utf8");
    const off = (who: string) =>
        text(`settings/ai-connections/household-off.${who}.html`);
    const on = (who: string) => text(`settings/ai-connections.${who}.html`);
    const switchOf = (html: string, label: string) =>
        new RegExp(
            `aria-label="${label}"[^>]*aria-checked="(true|false)"`,
        ).exec(html)?.[1];

    test("the route is in the table, for every signed-in viewer, with the switch Off", () => {
        const route = PAGE_ROUTES.find(
            (r) => r.pattern === "/settings/ai-connections" && r.switches,
        );
        expect(route?.switches).toEqual({ household: "off" });
        expect(route?.name).toBe("household-off");
        expect(route?.viewers).toEqual(["owner", "admin", "member", "nohome"]);
    });

    test("the owner sees the household's switch Off, and On when it is not", () => {
        expect(switchOf(on("owner"), "Any agent can delete")).toBe("true");
        expect(switchOf(off("owner"), "Any agent can delete")).toBe("false");
    });

    test("an admin and a member are told the owner turned it off, and their own switch is held Off", () => {
        for (const who of ["admin", "member"]) {
            expect(off(who), who).toContain(
                "Turned off for the household by Alice Owner",
            );
            expect(on(who), who).not.toContain(
                "Turned off for the household by",
            );
            expect(switchOf(off(who), "Your agents can delete"), who).toBe(
                "false",
            );
            expect(off(who), who).toMatch(
                /aria-label="Your agents can delete" disabled/,
            );
        }
    });

    test("the switch is a setting of the request, not a row it wrote: the page has no rows file, and neither has the restore after it", () => {
        const files = walk(PAGES).filter((p) =>
            p.includes("ai-connections/household-off"),
        );
        expect(files.length).toBeGreaterThan(0);
        expect(files.every((p) => p.endsWith(".html"))).toBe(true);
    });
});
