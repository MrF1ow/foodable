// Each Settings page is one api call, its view, with the viewer in it (I8):
// the guard asks no `/me` of its own and the loader no part of the page. The
// fake api composes each view from its own parts, which are left out of the
// count (`VIEW_PART_HEADER`).
import { afterEach, beforeEach, expect, test } from "bun:test";
import { setSqlForTests } from "../db/sql.js";
import { describeDb } from "../db/testing/pg.js";
import { seedHousehold, seedMember } from "../db/testing/fixtures.js";
import { findPgBin } from "../db/testing/pg-temp.js";
import { resetFlagsForTests } from "../flags.js";
import { fakeApi, testSessionCookie } from "../test-support/fake-api.js";
import { VIEW_PART_HEADER } from "../test-support/ts-backed-api.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../index.js");
const pgAvailable = await findPgBin();

/** The api calls the web made for one page, without the fake's own view parts. */
async function callsFor(path: string, userId: string | null) {
    fakeApi.calls.length = 0;
    const res = await app.request(`http://x${path}`, {
        headers: userId ? { cookie: testSessionCookie(userId) } : {},
    });
    const calls = fakeApi.calls
        .filter((c) => !c.raw.headers.get(VIEW_PART_HEADER))
        .map((c) => `${c.method} ${c.path}`);
    return { status: res.status, html: await res.text(), calls };
}

describeDb(pgAvailable !== null, "Settings pages read one view", (getCtx) => {
    let owner: string;
    let member: string;

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        setSqlForTests(sql);
        const seeded = await seedHousehold(sql);
        owner = seeded.userId;
        member = await seedMember(sql, seeded.householdId, {
            displayName: "Bob",
        });
    });

    afterEach(() => {
        fakeApi.reset();
        setSqlForTests(null);
        resetFlagsForTests();
    });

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
        test(`${page} is one call: ${view}`, async () => {
            const got = await callsFor(page, owner);
            expect(got.status).toBe(200);
            expect(got.calls).toEqual([`GET ${view}`]);
        });
    }

    test("Settings › Flags is its view and the flags, no `/me`", async () => {
        fakeApi.on("GET", "/api/v1/flags", () => ({ json: { flags: [] } }));
        const got = await callsFor("/settings/flags", owner);
        expect(got.status).toBe(200);
        expect(got.calls).toEqual([
            "GET /api/v1/views/settings",
            "GET /api/v1/flags",
        ]);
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
