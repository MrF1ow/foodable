import { describe, expect, test } from "bun:test";
import { Hono } from "hono";
import { createMiddleware } from "hono/factory";
import { defaultViewerFlags, type ViewerFlags } from "../view/lib/flags.js";
import { gatedRoute, gatedRouteInfo, GATED_ROUTE } from "./gated.js";

// The gate reads the flags the api evaluated for the signed-in viewer (the
// site viewer the auth middleware sets); this stands in that viewer.
let shareLinks = false;

const authMiddleware = createMiddleware(async (c, next) => {
    const flags: ViewerFlags = {
        ...defaultViewerFlags(),
        mcpShareLinks: shareLinks,
    };
    c.set("userId", "u1");
    c.set("siteViewer", {
        userId: "u1",
        email: null,
        displayName: "Alice",
        householdId: "hh-1",
        householdName: null,
        role: "owner",
        allowedActions: new Set<string>(),
        flags,
    });
    await next();
});

describe("gatedRoute", () => {
    test("GET flag off redirects", async () => {
        shareLinks = false;
        let hit = false;
        const app = new Hono();
        app.get(
            "/new",
            authMiddleware,
            gatedRoute("mcp-share-links", { redirectTo: "/" }),
            (c) => {
                hit = true;
                return c.text("ok", 200);
            },
        );
        const res = await app.request("http://x/new", { method: "GET" });
        expect(res.status).toBe(302);
        expect(res.headers.get("location")).toBe("/");
        expect(hit).toBe(false);
    });

    test("GET flag off with notFound", async () => {
        shareLinks = false;
        const app = new Hono();
        app.get(
            "/hidden",
            authMiddleware,
            gatedRoute("mcp-share-links", { notFound: true }),
            (c) => c.text("ok", 200),
        );
        const res = await app.request("http://x/hidden", { method: "GET" });
        expect(res.status).toBe(404);
    });

    test("HEAD flag off redirects", async () => {
        shareLinks = false;
        const app = new Hono();
        app.get(
            "/new",
            authMiddleware,
            gatedRoute("mcp-share-links", { redirectTo: "/dash" }),
            () => new Response(null, { status: 200 }),
        );
        const res = await app.request("http://x/new", { method: "HEAD" });
        expect(res.status).toBe(302);
    });

    test("POST flag off is always 404", async () => {
        shareLinks = false;
        let hit = false;
        const app = new Hono();
        app.post(
            "/new",
            authMiddleware,
            gatedRoute("mcp-share-links", { redirectTo: "/" }),
            (c) => {
                hit = true;
                return c.text("ok", 200);
            },
        );
        const res = await app.request("http://x/new", { method: "POST" });
        expect(res.status).toBe(404);
        expect(hit).toBe(false);
    });

    test("flag on runs handler for GET and POST", async () => {
        shareLinks = true;
        const app = new Hono();
        app.get(
            "/new",
            authMiddleware,
            gatedRoute("mcp-share-links", { redirectTo: "/" }),
            (c) => c.text("ok", 200),
        );
        app.post(
            "/new",
            authMiddleware,
            gatedRoute("mcp-share-links", { redirectTo: "/" }),
            (c) => c.text("posted", 200),
        );
        expect((await app.request("http://x/new")).status).toBe(200);
        expect(
            (await app.request("http://x/new", { method: "POST" })).status,
        ).toBe(200);
    });

    test("missing userId throws", async () => {
        shareLinks = false;
        const app = new Hono();
        app.onError((err, c) => c.text(err.message, 500));
        app.get(
            "/new",
            gatedRoute("mcp-share-links", { redirectTo: "/" }),
            (c) => c.text("ok", 200),
        );
        const res = await app.request("http://x/new");
        expect(res.status).toBe(500);
    });

    test("gatedRouteInfo returns metadata", () => {
        const gate = gatedRoute("mcp-share-links", { redirectTo: "/a" });
        expect(gatedRouteInfo(gate)).toEqual({
            flag: "mcp-share-links",
            redirectTo: "/a",
        });
        expect(gatedRouteInfo(() => {})).toBeUndefined();
        expect(
            Object.prototype.propertyIsEnumerable.call(gate, GATED_ROUTE),
        ).toBe(false);
    });
});
