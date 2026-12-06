// The shell's read (the household's notices, kept up to date by the api) runs
// beside a page's own view, not after it: a page starts it, then reads its view,
// and both requests are in flight before either answers. The inbox's rows are
// what the shell's sync leaves, so its one call reads the shell, then the rows.
import { describe, expect, test } from "bun:test";
import { Hono } from "hono";
import { shellPage, startShell } from "./attention.js";
import { apiView, NOTIFICATIONS_VIEW, SHELL_VIEW } from "./views-api.js";
import { createNotificationsRoutes } from "./routes/notifications.js";

type Asked = { path: string; query?: Record<string, string> };

/** A web api whose GETs wait until `answerAll`, recording what was asked. */
function heldApi(answer: (path: string) => unknown) {
    const asked: Asked[] = [];
    const waiting: (() => void)[] = [];
    const api = {
        GET(
            path: string,
            opts?: { params?: { query?: Record<string, string> } },
        ) {
            asked.push({ path, query: opts?.params?.query });
            return new Promise((resolve) => {
                waiting.push(() =>
                    resolve({
                        data: answer(path),
                        error: undefined,
                        response: new Response(null, { status: 200 }),
                    }),
                );
            });
        },
    };
    return {
        api,
        asked,
        answerAll() {
            for (const go of waiting.splice(0)) go();
        },
    };
}

const SHELL = { viewer: {}, page: { notices: [], unread: 0 } };

const SHELL_PAGE = {
    household_name: "Flowhouse",
    member_count: 2,
    avatar_versions: {},
    notifications_unread: false,
    notices: [],
    possible_duplicate_pairs: 0,
    today: "2026-12-05",
    timezone: "UTC",
};

const INBOX_WITH_SHELL = {
    viewer: {},
    page: {
        profile: { user_id: "u1", display_name: "Max", timezone: "UTC" },
        timezone: "UTC",
        rows: [],
        prefs: [],
        dismissals: [],
        member_names: {},
        shell: SHELL_PAGE,
    },
};

describe("a page's shell read", () => {
    test("starts before the page's own view and is read once", async () => {
        const held = heldApi(() => SHELL);
        const app = new Hono();
        app.get("/", async (c) => {
            c.set("webApi", held.api as never);
            c.set("siteViewer", {} as never);
            startShell(c);
            const view = apiView(c, NOTIFICATIONS_VIEW);
            // both asked before either answers
            expect(held.asked.map((a) => a.path)).toEqual([
                SHELL_VIEW,
                NOTIFICATIONS_VIEW,
            ]);
            held.answerAll();
            await view;
            await shellPage(c);
            await shellPage(c);
            return c.text("ok");
        });
        expect((await app.request("/")).status).toBe(200);
        expect(held.asked).toHaveLength(2);
    });

    test("the inbox reads its rows and the shell, which syncs them first, in one call", async () => {
        const held = heldApi((path) =>
            path === NOTIFICATIONS_VIEW ? INBOX_WITH_SHELL : SHELL,
        );
        const app = new Hono();
        app.use("*", async (c, next) => {
            c.set("webApi", held.api as never);
            c.set("siteViewer", {} as never);
            await next();
        });
        app.route(
            "/",
            createNotificationsRoutes({
                auth: async (c, next) => {
                    c.set("member", {
                        userId: "u1",
                        householdId: "h1",
                        role: "member",
                        displayName: "Max",
                    } as never);
                    await next();
                },
            }),
        );
        const settled = async () => {
            // No real I/O comes before the reads: microtasks are enough.
            for (let i = 0; i < 100; i++) await Promise.resolve();
        };
        const answered = Promise.resolve(app.request("/notifications"));
        await settled();
        expect(held.asked).toEqual([
            { path: NOTIFICATIONS_VIEW, query: { shell: "true" } },
        ]);
        held.answerAll();
        const page = await answered;
        expect(page.status).toBe(200);
        // The chrome is the shell the inbox's call answered: no second read.
        expect(held.asked).toHaveLength(1);
        expect(await page.text()).toContain("Flowhouse");
    });
    test("the inbox's call goes before its guard, so the page costs one api call", async () => {
        const me = {
            user: { id: "u1", email: null, display_name: "Max" },
            household: { id: "h1", name: "Flowhouse" },
            role: "member",
            allowed_actions: [],
            flags: { api: {}, ui: {} },
        };
        const held = heldApi((path) =>
            path === NOTIFICATIONS_VIEW
                ? { ...INBOX_WITH_SHELL, viewer: me }
                : me,
        );
        const app = new Hono();
        app.use("*", async (c, next) => {
            c.set("webApi", held.api as never);
            await next();
        });
        app.route("/", createNotificationsRoutes());
        const answered = Promise.resolve(app.request("/notifications"));
        for (let i = 0; i < 100; i++) await Promise.resolve();
        held.answerAll();
        for (let i = 0; i < 100; i++) await Promise.resolve();
        held.answerAll();
        const page = await answered;
        expect(page.status).toBe(200);
        expect(held.asked.map((a) => a.path)).toEqual([NOTIFICATIONS_VIEW]);
    });
});
