// An api failure no route answers is a page, never a JSON 500 (Q11, Q42): the
// whole app's error handler, through the real route table, with the fake api
// standing in for a refusing, failing, down or stalled api.
import { afterEach, describe, expect, test } from "bun:test";
import {
    fakeApi,
    problem,
    testSessionCookie,
} from "../test-support/fake-api.js";
import { setApiTimeoutForTests } from "./api.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../index.js");

// The first api read of a Settings page after the guard's `/me`: the Settings
// view (`viewFirst`), which the fake api answers only when a test says how.
const PROFILE = "/api/v1/views/settings";
const OWNER = "00000000-0000-4000-8000-0000000000a1";
const HOUSEHOLD = "00000000-0000-4000-8000-0000000000b1";

function signedInOwner(): void {
    fakeApi.me = async (userId) => ({
        user: {
            id: userId,
            email: "olive@example.test",
            display_name: "Olive",
        },
        household: { id: HOUSEHOLD, name: "Home" },
        role: "owner",
        allowed_actions: ["flags.manage", "household.manage"],
        flags: { ui: {}, api: {} },
        settings: {},
    });
}

function get(path: string) {
    return app.request(`http://x${path}`, {
        headers: { cookie: testSessionCookie(OWNER) },
    });
}

function post(path: string, form: Record<string, string>) {
    return app.request(`http://x${path}`, {
        method: "POST",
        headers: {
            cookie: testSessionCookie(OWNER),
            "content-type": "application/x-www-form-urlencoded",
        },
        body: new URLSearchParams(form).toString(),
    });
}

afterEach(() => {
    fakeApi.reset();
    setApiTimeoutForTests(null);
});

describe("an api failure the route did not answer", () => {
    test("a stalled api is the error page within the timeout, not a page that never loads", async () => {
        signedInOwner();
        setApiTimeoutForTests(50);
        fakeApi.on("GET", PROFILE, () => new Promise(() => {}));
        const started = performance.now();
        const res = await get("/settings/flags");
        expect(performance.now() - started).toBeLessThan(2_000);
        expect(res.status).toBe(504);
        expect(res.headers.get("content-type")).toContain("text/html");
        expect(await res.text()).toContain("Something went wrong");
    });

    test("an api that cannot be reached is the error page", async () => {
        signedInOwner();
        fakeApi.on("GET", PROFILE, () => {
            throw new TypeError("fetch failed");
        });
        const res = await get("/settings/flags");
        expect(res.status).toBe(502);
        expect(await res.text()).toContain("Something went wrong");
    });

    test("an api 500 is the error page, never a JSON body", async () => {
        signedInOwner();
        fakeApi.on("GET", PROFILE, () => problem(500, "internal_error"));
        const res = await get("/settings/flags");
        expect(res.status).toBe(502);
        expect(res.headers.get("content-type")).toContain("text/html");
        const html = await res.text();
        expect(html).toContain("Something went wrong");
        expect(html).not.toContain("internal_server_error");
    });

    test("a 401 after the guard is the sign-in page: 200 for a GET, 401 for a POST", async () => {
        signedInOwner();
        fakeApi.on("GET", PROFILE, () => problem(401, "unauthenticated"));
        fakeApi.on("POST", "/api/v1/household/tokens", () =>
            problem(401, "unauthenticated"),
        );
        const page = await get("/settings/flags");
        expect(page.status).toBe(200);
        expect(await page.text()).toContain('action="/approve"');
        const form = await post("/settings/household/rotate-token", {});
        expect(form.status).toBe(401);
        expect(await form.text()).toContain('action="/approve"');
    });

    test("a 403 is the Not allowed gate with the api's reason, no_household the no-household gate", async () => {
        signedInOwner();
        fakeApi.on("GET", PROFILE, () =>
            problem(403, "forbidden", "Only the household owner can do that."),
        );
        const refused = await get("/settings/flags");
        expect(refused.status).toBe(403);
        const html = await refused.text();
        expect(html).toContain("Not allowed");
        expect(html).toContain("Only the household owner can do that.");
        fakeApi.on("GET", PROFILE, () => problem(403, "no_household"));
        const none = await get("/settings/flags");
        expect(none.status).toBe(403);
        expect(await none.text()).toContain("No household yet");
    });

    test("a 404 is the Not found gate", async () => {
        signedInOwner();
        fakeApi.on("GET", PROFILE, () => problem(404, "not_found"));
        const res = await get("/settings/flags");
        expect(res.status).toBe(404);
        expect(await res.text()).toContain("Page not found");
    });

    test("a 422 or 409 a form did not expect renders in place as a 4xx with the api's words", async () => {
        signedInOwner();
        fakeApi.on("POST", "/api/v1/household/tokens", () =>
            problem(422, "invalid_input", "That cannot be done right now."),
        );
        const invalid = await post("/settings/household/rotate-token", {});
        expect(invalid.status).toBe(400);
        expect(await invalid.text()).toContain(
            "That cannot be done right now.",
        );
        fakeApi.on("POST", "/api/v1/household/tokens", () =>
            problem(409, "conflict", "Someone changed this first."),
        );
        const conflict = await post("/settings/household/rotate-token", {});
        expect(conflict.status).toBe(409);
        expect(await conflict.text()).toContain("Someone changed this first.");
    });
});
