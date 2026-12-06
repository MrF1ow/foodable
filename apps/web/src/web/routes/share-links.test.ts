// The /s/ page and document over the api's share view (F154): the web asks the
// api what a token shows and only renders it. The token's life, the flag and
// the object are the api's (its suite, and share-links.db.test.ts through the
// TS-backed api); here the adapter is held to the one-404 rule, the privacy
// headers, the relayed 429 and the document passed through as the api sent it.
import { afterEach, describe, expect, test } from "bun:test";
import { Hono } from "hono";
import type { ShareView } from "../../view/lib/sharing.js";
import {
    parseShareDocument,
    type ShareDocument,
} from "../../view/lib/sharing-document.js";
import { fakeApi, problem } from "../../test-support/fake-api.js";
import { createShareLinksRoutes } from "./share-links.js";

const LIVE = "L".repeat(43);
const LIST = "G".repeat(43);

const RECIPE_VIEW: ShareView = {
    kind: "recipe",
    recipe: {
        name: "Lentil soup",
        portions: 4,
        instructions: "Simmer.",
        tags: ["dinner"],
        ingredients: [{ name: "Lentils", amount: 300, unit: "g", note: null }],
    },
};

const LIST_VIEW: ShareView = {
    kind: "grocery_list",
    list: {
        stores: [
            {
                name: "Market",
                lines: [
                    { name: "Leeks", amount: 2, unit: "each", checked: false },
                ],
            },
        ],
    },
};

const DOCUMENT: ShareDocument = {
    version: 1,
    name: "Lentil soup",
    portions: 4,
    instructions: "Simmer.",
    tags: ["dinner"],
    ingredients: [
        {
            food_name: "Lentils",
            amount: 300,
            unit: "g",
            food: {
                calories: 352,
                protein_g: null,
                carbs_g: null,
                fat_g: null,
                fiber_g: null,
                sugar_g: null,
                saturated_fat_g: null,
                alcohol_g: null,
                caffeine_mg: null,
                grams_per_ml: null,
                grams_per_each: null,
            },
        },
    ],
};

const REQUIRED_HEADERS = {
    "x-robots-tag": "noindex",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
} as const;

/** The api's share view: LIVE is a recipe, LIST the grocery list, anything else the one 404. */
function apiShares(over: { limited?: number } = {}) {
    const asked: { token: string; document: boolean; cookie: boolean }[] = [];
    const answer =
        (document: boolean) =>
        (req: { raw: Request }, p: Record<string, string>) => {
            asked.push({
                token: p.token!,
                document,
                cookie: req.raw.headers.has("cookie"),
            });
            if (over.limited) {
                return problem(
                    429,
                    "rate_limited",
                    undefined,
                    {},
                    { "retry-after": String(over.limited) },
                );
            }
            if (p.token === LIVE) {
                return { json: document ? DOCUMENT : RECIPE_VIEW };
            }
            if (p.token === LIST && !document) return { json: LIST_VIEW };
            return problem(404, "not_found");
        };
    fakeApi.on("GET", "/api/v1/recipes/share-views/{token}", answer(false));
    fakeApi.on(
        "GET",
        "/api/v1/recipes/share-views/{token}/document",
        answer(true),
    );
    return { app: new Hono().route("/", createShareLinksRoutes()), asked };
}

async function snapshot(res: Response) {
    return {
        status: res.status,
        body: await res.text(),
        headers: [...res.headers.entries()].sort(([a], [b]) =>
            a.localeCompare(b),
        ),
    };
}

afterEach(() => fakeApi.reset());

describe("GET /s/:token", () => {
    test("a live recipe token shows the recipe, with the privacy headers", async () => {
        const { app } = apiShares();
        const res = await app.request(`/s/${LIVE}`);
        expect(res.status).toBe(200);
        expect(res.headers.get("content-type")).toContain("text/html");
        for (const [name, value] of Object.entries(REQUIRED_HEADERS)) {
            expect(res.headers.get(name)).toBe(value);
        }
        const html = await res.text();
        expect(html).toContain("Lentil soup");
        expect(html).toContain("Lentils");
    });

    test("a grocery-list token shows the list by store", async () => {
        const { app } = apiShares();
        const html = await (await app.request(`/s/${LIST}`)).text();
        expect(html).toContain("Market");
        expect(html).toContain("Leeks");
    });

    test("the api is asked once, for the page, with no cookie", async () => {
        const { app, asked } = apiShares();
        await app.request(`/s/${LIVE}`, {
            headers: { cookie: "foodable_site=v1.someone.9999999999.sig" },
        });
        expect(asked).toEqual([
            { token: LIVE, document: false, cookie: false },
        ]);
    });

    test("no cookie is read: a stray session cookie changes nothing", async () => {
        const { app } = apiShares();
        const bare = await snapshot(await app.request(`/s/${LIVE}`));
        const withCookie = await snapshot(
            await app.request(`/s/${LIVE}`, {
                headers: {
                    cookie: "foodable_site=v1.someone-else.9999999999.sig; foodable_toast=x",
                },
            }),
        );
        expect(withCookie).toEqual(bare);
    });

    test("every refusal of the api, and every path that is no token, is the same 404", async () => {
        const { app } = apiShares();
        const cases = await Promise.all([
            app.request(`/s/${"A".repeat(43)}`), // well formed, unknown
            app.request("/s/short"), // malformed
            app.request(`/s/${"!".repeat(43)}`), // malformed, right length
            app.request("/s/"),
            app.request("/s"),
            app.request(`/s/${LIVE}/extra`),
            app.request(`/s/${LIVE}`, { method: "POST" }),
        ]);
        const shots = await Promise.all(cases.map(snapshot));
        for (const shot of shots) {
            expect(shot.status).toBe(404);
            expect(shot.body).toBe("Not found");
            expect(shot).toEqual(shots[0]!);
        }
        const names = shots[0]!.headers.map(([name]) => name);
        for (const name of Object.keys(REQUIRED_HEADERS)) {
            expect(names).toContain(name);
        }
        expect(shots[0]!.body).not.toMatch(/revoked|expired|disabled/i);
    });

    test("the api's 429 past the per-IP limit is relayed, with Retry-After and the same headers", async () => {
        const { app } = apiShares({ limited: 17 });
        const blocked = await app.request(`/s/${"B".repeat(43)}`);
        expect(blocked.status).toBe(429);
        expect(blocked.headers.get("retry-after")).toBe("17");
        for (const [name, value] of Object.entries(REQUIRED_HEADERS)) {
            expect(blocked.headers.get(name)).toBe(value);
        }
    });

    test("an api that fails is the app's error, not a 404", async () => {
        fakeApi.on("GET", "/api/v1/recipes/share-views/{token}", () =>
            problem(503, "unavailable"),
        );
        const app = new Hono().route("/", createShareLinksRoutes());
        app.onError((err, c) => c.text(err.name, 500));
        const res = await app.request(`/s/${LIVE}`);
        expect(res.status).toBe(500);
    });
});

describe("GET /s/:token.json", () => {
    test("a live recipe token answers the document as JSON, with the privacy headers and no CORS", async () => {
        const { app, asked } = apiShares();
        const res = await app.request(`/s/${LIVE}.json`);
        expect(res.status).toBe(200);
        expect(res.headers.get("content-type")).toContain("application/json");
        for (const [name, value] of Object.entries(REQUIRED_HEADERS)) {
            expect(res.headers.get(name)).toBe(value);
        }
        expect(res.headers.get("content-security-policy")).toContain(
            "default-src 'none'",
        );
        expect(res.headers.get("access-control-allow-origin")).toBeNull();
        expect(parseShareDocument(await res.text())).toEqual(DOCUMENT);
        expect(asked).toEqual([{ token: LIVE, document: true, cookie: false }]);
    });

    test("the HTML page and the JSON document are not confused", async () => {
        const { app } = apiShares();
        const html = await app.request(`/s/${LIVE}`);
        expect(html.headers.get("content-type")).toContain("text/html");
        const json = await app.request(`/s/${LIVE}.json`);
        expect(json.headers.get("content-type")).toContain("json");
    });

    test("every refusal is the HTML page's 404, byte for byte", async () => {
        const { app } = apiShares();
        const html404 = await snapshot(
            await app.request(`/s/${"A".repeat(43)}`),
        );
        const cases = await Promise.all([
            app.request(`/s/${"A".repeat(43)}.json`),
            app.request("/s/short.json"),
            app.request("/s/.json"),
            app.request(`/s/${LIVE}.JSON`),
            app.request(`/s/${LIVE}.json.json`),
            app.request(`/s/${LIVE}.jsonx`),
            app.request(`/s/${LIVE}.json/extra`),
            app.request(`/s/${LIVE}.`),
            app.request(`/s/${LIVE}.json`, { method: "POST" }),
            // A grocery-list link has no document.
            app.request(`/s/${LIST}.json`),
        ]);
        for (const res of cases) {
            expect(await snapshot(res)).toEqual(html404);
        }
    });

    test("the .json form asks the api for the document, and its 429 is relayed too", async () => {
        const { app, asked } = apiShares({ limited: 5 });
        const blocked = await app.request(`/s/${"B".repeat(43)}.json`);
        expect(blocked.status).toBe(429);
        expect(blocked.headers.get("retry-after")).toBe("5");
        expect(asked.map((a) => a.document)).toEqual([true]);
    });
});
