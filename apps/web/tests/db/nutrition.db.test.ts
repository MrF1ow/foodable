// Today (`GET /`) through the web in front of the real api, on a test
// database: an owner (Alice) and a member (Bob) of one household.
import { beforeEach, expect, test } from "bun:test";
import { Context, Hono } from "hono";
import { describeDb, realApiAvailable } from "../support/db.js";
import { seedHousehold, seedMember } from "../support/fixtures.js";
import { useRealApi } from "../support/web-db.js";
import { renderDashboardPage } from "../../src/web/loaders.js";
import { nutritionRoutes } from "../../src/web/routes/nutrition.js";

process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const hono = new Hono();
hono.route("/", nutritionRoutes);

describeDb(realApiAvailable, "GET /", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let BOB: string;
    const cookie = (userId: string) => web.cookieOf(userId);

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        let householdId: string;
        ({ userId: ALICE, householdId } = await seedHousehold(sql));
        await sql`update public.household_members set display_name = ${"Alice"} where user_id = ${ALICE}`;
        BOB = await seedMember(sql, householdId, { displayName: "Bob" });
    });

    test("flag on renders v2 today", async () => {
        const res = await hono.request("http://test/", {
            headers: { cookie: await cookie(ALICE) },
        });
        const html = await res.text();
        expect(res.status).toBe(200);
        expect(html).toContain("fd-today-page");
        expect(html).not.toContain('title="nutrition-summary"');
    });

    test("?date= selects the day", async () => {
        const res = await hono.request("http://test/?date=2026-08-03", {
            headers: { cookie: await cookie(ALICE) },
        });
        const html = await res.text();
        expect(html).toContain('fd-page-header__title">Monday</');
        expect(html).toContain("3 August");
    });

    test("invalid date falls back to calendar today weekday title", async () => {
        const res = await hono.request("http://test/?date=2026-99-99", {
            headers: { cookie: await cookie(ALICE) },
        });
        const html = await res.text();
        // Falls back to the calendar today in the member's zone (UTC here).
        const now = new Date();
        const weekday = now.toLocaleDateString("en-GB", {
            weekday: "long",
            timeZone: "UTC",
        });
        const dayMonth = now.toLocaleDateString("en-GB", {
            day: "numeric",
            month: "long",
            timeZone: "UTC",
        });
        expect(html).toContain(`fd-page-header__title">${weekday}</`);
        expect(html).toContain(dayMonth);
    });

    test("owner can view member day", async () => {
        const res = await hono.request(
            `http://test/?member=${encodeURIComponent(BOB)}`,
            { headers: { cookie: await cookie(ALICE) } },
        );
        expect(res.status).toBe(200);
        const html = await res.text();
        expect(html).toContain('role="status"');
        expect(html).toContain("Viewing Bob");
        const meals =
            html.match(
                /<div class="fd-today-meals">[\s\S]*?<\/div><\/main>/,
            )?.[0] ?? "";
        expect(meals).not.toContain("fd-item-row__add");
        expect(meals).not.toContain("data-fd-open-sheet");
        expect(meals).not.toContain("fd-menu");
    });

    test("member can view owner day in peer mode", async () => {
        const res = await hono.request(
            `http://test/?member=${encodeURIComponent(ALICE)}`,
            { headers: { cookie: await cookie(BOB) } },
        );
        expect(res.status).toBe(200);
        const html = await res.text();
        expect(html).toContain("Viewing Alice");
        const meals =
            html.match(
                /<div class="fd-today-meals">[\s\S]*?<\/div><\/main>/,
            )?.[0] ?? "";
        expect(meals).not.toContain("fd-item-row__add");
        expect(meals).not.toContain("fd-menu");
    });

    test("stranger member query is forbidden", async () => {
        const stranger = "33333333-3333-4333-8333-333333333333";
        const res = await hono.request(
            `http://test/?member=${encodeURIComponent(stranger)}`,
            { headers: { cookie: await cookie(ALICE) } },
        );
        expect(res.status).toBe(403);
    });

    test("the retired Nutrition page forms are gone: POST log-meal, log-water, log-weight and card layout answer 404", async () => {
        for (const path of [
            "/log-meal",
            "/log-water",
            "/log-weight",
            "/nutrition/layout",
        ]) {
            const res = await hono.request(`http://test${path}`, {
                method: "POST",
                headers: {
                    cookie: await cookie(ALICE),
                    "content-type": "application/x-www-form-urlencoded",
                },
                body: "description=&meal_type=lunch",
            });
            expect(res.status).toBe(404);
        }
    });

    test("a bookmarked /nutrition/layout lands on Today", async () => {
        const res = await hono.request("http://test/nutrition/layout");
        expect(res.status).toBe(301);
        expect(res.headers.get("location")).toBe("/");
    });

    test("v2 log sheet validation error re-renders today with sheet open", async () => {
        const c = new Context(
            new Request("http://test/", {
                headers: { cookie: await cookie(ALICE) },
            }),
        );
        c.set("userId", ALICE);
        const page = await renderDashboardPage(c, undefined, undefined, {
            amountOpenOnLoad: true,
            amountError: "Enter a valid amount",
        });
        expect(page.html).toContain("fd-today-page");
        expect(page.html).toContain('id="fd-log-amount"');
        expect(page.html).toContain("Enter a valid amount");
    });
});
