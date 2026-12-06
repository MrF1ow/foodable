// Each Settings page is its view, with the viewer in it (I8), and the shell
// around every page (`views/app-pages/shell`: the bell, the badges, the notices; P18):
// the guard asks no `/me` of its own and the loader no part of the page. The
// web runs in front of the real api here, and every call it makes is counted.
import { afterAll, beforeAll, beforeEach, expect, test } from "bun:test";
import { setApiFetchForTests } from "../../src/web/api.js";
import { describeDb, realApiAvailable } from "../support/db.js";
import { seedHousehold, seedMember } from "../support/fixtures.js";
import { startRealApi, type RealApi } from "../support/real-api.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

describeDb(realApiAvailable, "Settings pages read one view", (getCtx) => {
    let api: RealApi;
    let owner: string;
    let member: string;
    const calls: string[] = [];
    const cookies = new Map<string, string>();

    beforeAll(async () => {
        api = await startRealApi({ databaseUrl: getCtx().pg.url });
        // Every call the web makes goes through, and is written down.
        setApiFetchForTests(((
            input: Request | string | URL,
            init?: RequestInit,
        ) => {
            const req =
                input instanceof Request
                    ? input
                    : new Request(String(input), init);
            calls.push(`${req.method} ${new URL(req.url).pathname}`);
            return fetch(req);
        }) as typeof fetch);
    }, 120_000);

    afterAll(async () => {
        await api?.stop();
    });

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        cookies.clear();
        const seeded = await seedHousehold(sql);
        owner = seeded.userId;
        member = await seedMember(sql, seeded.householdId, {
            displayName: "Bob",
        });
    });

    /** The api calls the web made for one page. */
    async function callsFor(path: string, userId: string | null) {
        let cookie: string | undefined;
        if (userId) {
            cookie = cookies.get(userId) ?? (await api.signIn(userId));
            cookies.set(userId, cookie);
        }
        calls.length = 0;
        const res = await app.request(`http://x${path}`, {
            headers: cookie ? { cookie } : {},
        });
        return {
            status: res.status,
            html: await res.text(),
            calls: [...calls],
        };
    }

    const PAGES: [string, string][] = [
        ["/settings", "/api/v1/views/settings"],
        ["/settings/account", "/api/v1/views/settings"],
        ["/settings/units", "/api/v1/views/settings"],
        ["/settings/nutrients", "/api/v1/views/settings"],
        ["/settings/help", "/api/v1/views/settings"],
        ["/settings/goals", "/api/v1/views/settings/goals"],
        ["/settings/ai-connections", "/api/v1/views/settings/ai-connections"],
        ["/settings/household", "/api/v1/views/settings/household"],
        [
            "/settings/household/invites",
            "/api/v1/views/settings/household/invites",
        ],
    ];

    for (const [page, view] of PAGES) {
        test(`${page} is its view and the shell: ${view}`, async () => {
            const got = await callsFor(page, owner);
            expect(got.status).toBe(200);
            expect(got.calls.sort()).toEqual(
                [`GET ${view}`, "GET /api/v1/views/app-pages/shell"].sort(),
            );
        });
    }

    test("Settings › Flags is its view and the flags, no `/me`", async () => {
        const got = await callsFor("/settings/flags", owner);
        expect(got.status).toBe(200);
        expect(got.calls.sort()).toEqual(
            [
                "GET /api/v1/views/settings",
                "GET /api/v1/flags",
                "GET /api/v1/views/app-pages/shell",
            ].sort(),
        );
    });

    test("a member refused Invites gets the gate from the view's viewer alone", async () => {
        const got = await callsFor("/settings/household/invites", member);
        expect(got.status).toBe(403);
        expect(got.html).toContain("Not allowed");
        expect(got.calls).toEqual([
            "GET /api/v1/views/settings/household/invites",
        ]);
    });

    test("signed out, the view's 401 is the sign-in page, with no `/me`", async () => {
        const got = await callsFor("/settings", null);
        expect(got.status).toBe(200);
        expect(got.html).toContain('action="/approve"');
        expect(got.calls).not.toContain("GET /api/v1/me");
        expect(got.calls[0]).toBe("GET /api/v1/views/settings");
    });
});
