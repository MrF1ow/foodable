// The Trends page through the web in front of the real api, on a test
// database: a household with one logged lunch.
import { beforeEach, expect, test } from "bun:test";
import { Hono } from "hono";
import { describeDb, realApiAvailable } from "../support/db.js";
import { seedHousehold } from "../support/fixtures.js";
import { useRealApi } from "../support/web-db.js";
import { trendsRoutes } from "../../src/web/routes/trends.js";

process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const hono = new Hono();
hono.route("/", trendsRoutes);

describeDb(realApiAvailable, "GET /trends", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    const cookie = (userId: string) => web.cookieOf(userId);

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ALICE } = await seedHousehold(sql));
        await web.as(ALICE, "POST", "/api/v1/nutrition/meals", {
            meal_type: "lunch",
            logged_at: "2026-11-10T12:00:00.000Z",
            description: "Test",
            calories: 2100,
            protein_g: 100,
            carbs_g: 200,
            fat_g: 70,
        });
    });

    test("renders the trends page", async () => {
        const res = await hono.request("http://test/trends", {
            headers: { cookie: await cookie(ALICE) },
        });
        expect(res.status).toBe(200);
        const html = await res.text();
        expect(html).toContain("fd-trends-page");
        expect(html).toContain('href="/trends"');
    });

    test("range query selects the default toggle", async () => {
        const res = await hono.request("http://test/trends?range=7", {
            headers: { cookie: await cookie(ALICE) },
        });
        expect(res.status).toBe(200);
        const html = await res.text();
        expect(html).toContain('data-fd-trends-range="7"');
        // The tab for the asked range is the current one.
        expect(html).toMatch(
            /aria-current="page"[^>]*data-fd-trends-range="7"/,
        );
    });

    test("a month query is still accepted and the page keeps the range", async () => {
        const res = await hono.request(
            "http://test/trends?month=2026-06&range=90",
            {
                headers: { cookie: await cookie(ALICE) },
            },
        );
        expect(res.status).toBe(200);
        const html = await res.text();
        expect(html).toMatch(
            /aria-current="page"[^>]*data-fd-trends-range="90"/,
        );
        // The page has no month card to page through.
        expect(html).not.toContain("fd-trends-month");
    });
});
