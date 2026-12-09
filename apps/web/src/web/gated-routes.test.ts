// The household app's flag-gated routes, through the real route table with
// the fake api standing in: the flags are the ones the api evaluated for the
// viewer (`/me`), so each test says who the viewer is and which flags are on.
import { afterEach, describe, expect, test } from "bun:test";
import { Hono } from "hono";
import {
    fakeApi,
    testSessionCookie,
    type FakePerson,
} from "../test-support/fake-api.js";
import {
    assertGatedRoutesOff,
    gatedRoutesOf,
} from "../test-support/flag-harness.js";
import { gatedRoute } from "./gated.js";
import { requireMember, requireSiteUser } from "./middleware.js";
import { viewerChromeWithAttention } from "./attention.js";
import { Context } from "hono";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../index.js");

const ALICE = "11111111-1111-4111-8111-111111111111";
const BOB = "22222222-2222-4222-8222-222222222222";
const HOUSEHOLD = { id: "33333333-3333-4333-8333-333333333333", name: "Home" };

const alice: FakePerson = {
    displayName: "Alice",
    household: HOUSEHOLD,
    role: "owner",
};
const bob: FakePerson = {
    displayName: "Bob",
    household: HOUSEHOLD,
    role: "member",
};

const meCalls = () =>
    fakeApi.calls.filter((r) => r.method === "GET" && r.path === "/api/v1/me")
        .length;

afterEach(() => {
    fakeApi.reset();
});

describe("gated route harness on composed app", () => {
    // The household app has no gated routes left but the sharing ones (the
    // share and revoke routes and the shared-recipe import): they follow
    // `mcp-share-links`, which stays off on this deploy.
    test("gated routes are off while their flag is off", async () => {
        const routes = await assertGatedRoutesOff(app, {
            userId: ALICE,
            person: alice,
        });
        expect(routes).toEqual([
            {
                method: "POST",
                path: "/recipes/import-shared",
                flag: "mcp-share-links",
                notFound: true,
            },
            {
                method: "POST",
                path: "/recipes/:id/share",
                flag: "mcp-share-links",
                notFound: true,
            },
            {
                method: "POST",
                path: "/kitchen/groceries/share",
                flag: "mcp-share-links",
                notFound: true,
            },
            {
                method: "GET",
                path: "/settings/household/shared-links",
                flag: "mcp-share-links",
                notFound: true,
            },
            {
                method: "POST",
                path: "/settings/household/shared-links/:id/revoke",
                flag: "mcp-share-links",
                notFound: true,
            },
        ]);
    });
});

describe("household product score, owner and admin only", () => {
    const PATH = "http://test/settings/product-score/household";

    test("a plain member is refused with 403", async () => {
        fakeApi.person(BOB, bob);
        for (const method of ["GET", "POST"] as const) {
            const res = await app.request(PATH, {
                method,
                headers: { cookie: testSessionCookie(BOB) },
            });
            expect(res.status).toBe(403);
        }
    });
});

describe("invite revoke", () => {
    test("a malformed invite id is a 400, not a uuid cast error", async () => {
        fakeApi.person(ALICE, alice);
        const errors: unknown[] = [];
        const realError = console.error;
        console.error = (...args: unknown[]) => void errors.push(args);
        try {
            const res = await app.request(
                "/settings/household/invites/revoke",
                {
                    method: "POST",
                    headers: {
                        cookie: testSessionCookie(ALICE),
                        "content-type": "application/x-www-form-urlencoded",
                        origin: "http://localhost",
                    },
                    body: "invite_id=notauuid",
                },
            );
            expect(res.status).toBe(400);
        } finally {
            console.error = realError;
        }
        expect(errors).toEqual([]);
    });
});

describe("gated route harness on test routes", () => {
    test("redirect and notFound routes with requireMember", async () => {
        fakeApi.person(ALICE, alice);
        let hits = 0;
        const sub = new Hono();
        sub.get(
            "/redirect",
            requireMember,
            gatedRoute("mcp-share-links", { redirectTo: "/" }),
            () => {
                hits += 1;
                return new Response("ok");
            },
        );
        sub.get(
            "/missing",
            requireMember,
            gatedRoute("mcp-share-links", { notFound: true }),
            () => {
                hits += 1;
                return new Response("ok");
            },
        );
        sub.post(
            "/redirect",
            requireMember,
            gatedRoute("mcp-share-links", { redirectTo: "/" }),
            () => {
                hits += 1;
                return new Response("ok");
            },
        );
        const routes = gatedRoutesOf(sub);
        expect(routes.map((r) => r.path).sort()).toEqual(
            ["/missing", "/redirect", "/redirect"].sort(),
        );
        await assertGatedRoutesOff(sub, { userId: ALICE, person: alice });
        expect(hits).toBe(0);

        fakeApi.person(ALICE, { ...alice, flags: { "mcp-share-links": true } });
        const on = await sub.request("http://x/redirect", {
            method: "GET",
            headers: { cookie: testSessionCookie(ALICE) },
        });
        expect(on.status).toBe(200);
        const postOn = await sub.request("http://x/redirect", {
            method: "POST",
            headers: { cookie: testSessionCookie(ALICE) },
        });
        expect(postOn.status).toBe(200);
        expect(hits).toBe(2);
    });
});

describe("gatedRoute after requireSiteUser", () => {
    test("asks the api who is signed in once and gates on the flags it evaluated", async () => {
        const sub = new Hono();
        sub.get(
            "/site",
            requireSiteUser,
            gatedRoute("mcp-share-links", { redirectTo: "/" }),
            (c) => c.text(c.get("viewerFlags").mcpShareLinks ? "on" : "off"),
        );
        fakeApi.person(ALICE, { ...alice, flags: { "mcp-share-links": true } });
        const res = await sub.request("http://x/site", {
            headers: { cookie: testSessionCookie(ALICE) },
        });
        expect(res.status).toBe(200);
        expect(await res.text()).toBe("on");
        expect(meCalls()).toBe(1);

        // The same route for a person the api has the flag off for.
        fakeApi.person(BOB, bob);
        const off = await sub.request("http://x/site", {
            headers: { cookie: testSessionCookie(BOB) },
        });
        expect(off.status).toBe(302);
        expect(off.headers.get("location")).toBe("/");
    });
});

describe("viewerChromeWithAttention", () => {
    const shell = (over: Record<string, unknown> = {}) => ({
        household_name: "The Test household",
        member_count: 3,
        // As the api writes a timestamp (Python `str(datetime)`).
        avatar_versions: { [ALICE]: "2023-11-14 22:13:20.250000+00:00" },
        notices: [],
        notifications_unread: false,
        possible_duplicate_pairs: 0,
        timezone: "UTC",
        today: "2026-11-12",
        ...over,
    });

    /** The chrome for Alice's request, the shell view answered by `page`. */
    async function chromeFor(page: unknown, person: FakePerson = alice) {
        fakeApi.person(ALICE, person);
        fakeApi.on("GET", "/api/v1/views/app-pages/shell", async (req) => ({
            json: {
                page,
                viewer: await fakeApi.me(req.userId!),
            },
        }));
        const sub = new Hono();
        let chrome:
            Awaited<ReturnType<typeof viewerChromeWithAttention>> | undefined;
        sub.get("/page", requireMember, async (c) => {
            chrome = await viewerChromeWithAttention(
                c,
                { theme: "light" },
                c.get("member")!,
            );
            return c.text("ok");
        });
        const res = await sub.request("http://x/page", {
            headers: { cookie: testSessionCookie(ALICE) },
        });
        expect(res.status).toBe(200);
        return chrome!;
    }

    const shellCalls = () =>
        fakeApi.calls.filter((r) => r.path === "/api/v1/views/app-pages/shell")
            .length;

    test("carries the shell's identity and the flags the api evaluated", async () => {
        const chrome = await chromeFor(shell(), {
            ...alice,
            flags: { "mcp-share-links": true },
        });
        expect(chrome.flags.mcpShareLinks).toBe(true);
        expect(chrome.identity?.householdName).toBe("The Test household");
        expect(chrome.identity?.memberCount).toBe(3);
        expect(chrome.identity?.viewerName).toBe("Alice");
        expect(shellCalls()).toBe(1);
    });

    test("the picture versions come from the shell view", async () => {
        const chrome = await chromeFor(shell());
        expect(chrome.identity?.avatarVersions?.get(ALICE)?.getTime()).toBe(
            Date.parse("2023-11-14T22:13:20.250Z"),
        );
    });

    test("the one-tap notices light no tab: the chrome carries no notice dots", async () => {
        const chrome = await chromeFor(
            shell({
                notices: [
                    {
                        code: "grocery.running_low",
                        severity: "warn",
                        subject: { kind: "food", id: "f1", recipeId: null },
                        related: [],
                        params: { name: "Eggs", reason: "0 left, below 4" },
                    },
                    {
                        code: "nutrition.weigh_in_due",
                        severity: "info",
                        subject: { kind: "member", id: ALICE, recipeId: null },
                        related: [],
                        params: { name: "Alice", days: 9 },
                    },
                ],
            }),
        );
        // Notices reach a person through the bell, never a tab dot or a count.
        expect("attention" in chrome).toBe(false);
    });

    test("without a household's shell the identity is empty, not a failed page", async () => {
        const chrome = await chromeFor(null);
        expect(chrome.identity?.householdName).toBe("");
        expect(chrome.identity?.memberCount).toBe(0);
        expect(chrome.identity?.avatarVersions?.size).toBe(0);
    });

    test("the viewer's flags take their fallbacks when the api leaves one out", async () => {
        const chrome = await chromeFor(shell());
        expect(chrome.flags.mcpShareLinks).toBe(false);
    });
});
