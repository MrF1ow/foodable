import { beforeEach, expect, test } from "bun:test";
import { Hono } from "hono";
import { describeDb, realApiAvailable } from "../support/db.js";
import { useRealApi } from "../support/web-db.js";
import { seedHousehold } from "../support/fixtures.js";
import { foodsRoutes } from "../../src/web/routes/foods.js";

process.env.SESSION_SECRET ||= "01234567890123456789012345678901";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";

const app = new Hono();
app.route("/", foodsRoutes);

const PROCESSING_ONLY = {
    nutrition: 0,
    processing: 100,
    additives: 0,
    environment: 0,
};

describeDb(realApiAvailable, "product screen score", (getCtx) => {
    const web = useRealApi(getCtx);
    let userId: string;
    let householdId: string;
    let peerId: string;
    let foodId: string;

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId, householdId } = await seedHousehold(sql));
        peerId = crypto.randomUUID();
        await sql`
            insert into public.users (id, email)
            values (${peerId}, ${`peer-${peerId}@foodable.test`})
        `;
        await sql`
            insert into public.household_members (
                household_id, user_id, role, display_name
            )
            values (${householdId}, ${peerId}, ${"member"}, ${"Peer"})
        `;
        // Nutri-Score A but NOVA 4: a nutrition-only view loves it, a
        // processing-only view does not. It may contain peanut traces, and
        // 40 g of it holds 20 g of sugar against a 30 g goal.
        foodId = crypto.randomUUID();
        await sql`
            insert into public.foods (
                id, household_id, kind, name, normalized_name, default_unit,
                sugar_g, grams_per_each, allergens, nutriscore_grade, nova_group,
                ecoscore_grade, additives_tags, traces_tags, off_quality_fetched_at
            )
            values (
                ${foodId}, ${householdId}, ${"food"}, ${"Crunch Bar"}, ${"crunch bar"},
                ${"g"}, ${50}, ${40}, ${sql.array([], "text")}, ${"a"}, ${4}, ${"b"},
                ${sql.array([], "text")}, ${sql.array(["en:peanuts"], "text")},
                ${"2026-11-09T12:00:00.000Z"}
            )
        `;
        const owner = await web.cookieOf(userId);
        expect(
            (
                await web.api.call(
                    owner,
                    "POST",
                    `/api/v1/rules/members/${userId}/allergens`,
                    {
                        allergen: "peanut",
                    },
                )
            ).status,
        ).toBeLessThan(300);
        expect(
            (
                await web.api.call(
                    owner,
                    "PATCH",
                    "/api/v1/goals/daily-goals/me",
                    {
                        daily_sugar_g: 30,
                    },
                )
            ).status,
        ).toBe(200);
    });

    async function screen(user = userId): Promise<string> {
        const res = await app.request(`http://test/foods/${foodId}`, {
            headers: { cookie: await web.cookieOf(user) },
        });
        expect(res.status).toBe(200);
        return res.text();
    }

    async function mine(body: Record<string, unknown>): Promise<void> {
        const res = await web.api.call(
            await web.cookieOf(userId),
            "PATCH",
            "/api/v1/foods/score-settings/me",
            body,
        );
        expect(res.status).toBe(200);
    }

    function score(html: string): number {
        const match = html.match(/fd-score-card__num"[^>]*>(\d+)</);
        expect(match).not.toBeNull();
        return Number(match![1]);
    }

    test("a viewer with custom weights sees a different score than one on the default", async () => {
        const byDefault = await screen();
        expect(byDefault).toContain("Your weights: Balanced");
        await mine({ choice: { preset: "custom", weights: PROCESSING_ONLY } });
        const custom = await screen();
        expect(custom).toContain("Your weights: Custom");
        expect(score(custom)).not.toBe(score(byDefault));
        // The peer has no choice of their own: their view is unchanged.
        expect(score(await screen(peerId))).toBe(score(byDefault));
    });

    test("a member without a choice sees the household default's weights", async () => {
        const byDefault = score(await screen());
        expect(
            (
                await web.api.call(
                    await web.cookieOf(userId),
                    "PUT",
                    "/api/v1/foods/score-settings/household",
                    { choice: { preset: "custom", weights: PROCESSING_ONLY } },
                )
            ).status,
        ).toBe(200);
        const html = await screen();
        expect(html).toContain("Your weights: Custom");
        expect(score(html)).not.toBe(byDefault);
    });

    test("turning off may-contain removes the trace line and only that", async () => {
        expect(await screen()).toContain("May contain peanut");
        await mine({ warn_traces: false });
        const html = await screen();
        expect(html).not.toContain("May contain traces");
        // Own weights unchanged by a switch.
        expect(html).toContain("Your weights: Balanced");
    });

    test("turning off the goals comparison removes the goals line", async () => {
        // Traces off so the goals notice is the member's first line.
        await mine({ warn_traces: false });
        expect(await screen()).toContain("Fits today");
        await mine({ compare_goals: false });
        const html = await screen();
        expect(html).not.toContain("Fits today");
        expect(html).not.toContain("No issues found");
    });
});
