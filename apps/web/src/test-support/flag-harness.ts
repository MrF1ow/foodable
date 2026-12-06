// The household app's flag-gated routes: find them on a composed app and check
// each one is off while its flag is off. The flags are the api's (`/me`), so
// the check stands the signed-in person in the fake api with the flag off.
// (The MCP tools' flag gating is the api's and is tested there.)
import { expect } from "bun:test";
import type { Hono } from "hono";
import type { FlagName } from "../view/lib/flags.js";
import { gatedRouteInfo, type GatedRouteMeta } from "../web/gated.js";
import { fakeApi, testSessionCookie, type FakePerson } from "./fake-api.js";

export type GatedRouteRef = { method: string; path: string } & GatedRouteMeta;

export function gatedRoutesOf(app: Hono): GatedRouteRef[] {
    const found: GatedRouteRef[] = [];
    for (const route of app.routes) {
        const info = gatedRouteInfo(route.handler);
        if (!info) continue;
        const path =
            route.path === "/*" && route.basePath !== "/"
                ? route.basePath.replace(/\/$/, "")
                : route.path;
        found.push({
            method: route.method,
            path,
            ...info,
        });
    }
    return found;
}

function pathForRequest(template: string): string {
    return template.replace(/:[^/]+/g, "test-id");
}

export type AssertGatedRoutesOpts = {
    /** The signed-in person the requests come from. */
    userId: string;
    /** Who they are to the api (household, role); the gate's flag is set off. */
    person: FakePerson;
};

export async function assertGatedRoutesOff(
    app: Hono,
    opts: AssertGatedRoutesOpts,
): Promise<GatedRouteRef[]> {
    const routes = gatedRoutesOf(app);
    for (const route of routes) {
        fakeApi.person(opts.userId, {
            ...opts.person,
            flags: { ...opts.person.flags, [route.flag as FlagName]: false },
        });
        const url = `http://test${pathForRequest(route.path)}`;
        const headers = { cookie: testSessionCookie(opts.userId) };
        try {
            if (route.method === "ALL" || route.method === "GET") {
                const get = await app.request(url, { method: "GET", headers });
                expectGateOffGet(get, route);
            }
            if (route.method === "ALL" || route.method === "HEAD") {
                const head = await app.request(url, {
                    method: "HEAD",
                    headers,
                });
                expectGateOffGet(head, route);
            }
            // Only routes registered for POST: a GET-only gate never sees a
            // POST, and the same path may carry an ungated write.
            if (route.method === "ALL" || route.method === "POST") {
                const post = await app.request(url, {
                    method: "POST",
                    headers,
                });
                expect(post.status).toBe(404);
            }
        } finally {
            fakeApi.person(opts.userId, opts.person);
        }
    }
    return routes;
}

function expectGateOffGet(res: Response, route: GatedRouteRef): void {
    if (!("redirectTo" in route)) {
        expect(res.status).toBe(404);
        return;
    }
    // The exact target, so a login redirect from a bad cookie (which runs
    // before the gate) cannot pass for the gate's own redirect.
    expect(res.status).toBe(302);
    expect(res.headers.get("location")).toBe(route.redirectTo);
}
