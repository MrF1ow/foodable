import { beforeEach, expect, test } from "bun:test";
import { Hono } from "hono";
import { describeDb, realApiAvailable } from "../support/db.js";
import { useRealApi } from "../support/web-db.js";
import {
    seedFridgeItem,
    seedFridgeLocation,
    seedGroceryLine,
    seedGrocerySection,
    seedGroceryStore,
    seedHousehold,
} from "../support/fixtures.js";
import { foodsRoutes } from "../../src/web/routes/foods.js";

process.env.SESSION_SECRET ||= "01234567890123456789012345678901";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";

const app = new Hono();
app.route("/", foodsRoutes);

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";
const { app: webApp } = await import("../../src/index.js");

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

describeDb(realApiAvailable, "the badges on the Kitchen pages", (getCtx) => {
    const web = useRealApi(getCtx);
    let userId: string;
    let householdId: string;
    let milk: string;
    let kirkland: string;
    let oats: string;

    async function food(
        name: string,
        fields: Record<string, unknown> = {},
    ): Promise<string> {
        const { sql } = getCtx();
        const id = crypto.randomUUID();
        const row = {
            id,
            household_id: householdId,
            kind: "food",
            name,
            normalized_name: name.toLowerCase(),
            default_unit: "g",
            allergens: sql.array([], "text"),
            ...fields,
        };
        await sql`insert into public.foods ${sql(row)}`;
        return id;
    }

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId, householdId } = await seedHousehold(sql));
        // A plain food whose usual product has quality data and a score, and
        // a plain food with neither.
        milk = await food("Milk");
        kirkland = await food("Kirkland 2% Milk", {
            generic_food_id: milk,
            nutriscore_grade: "c",
            nova_group: 3,
            ecoscore_grade: "d",
            off_quality_fetched_at: "2026-11-09T12:00:00.000Z",
        });
        await sql`update public.foods set usual_product_id = ${kirkland} where id = ${milk}`;
        oats = await food("Rolled oats");
        const place = await seedFridgeLocation(sql, householdId, "Fridge");
        await seedFridgeItem(sql, householdId, place, milk, {
            displayName: "Milk",
        });
        await seedFridgeItem(sql, householdId, place, oats, {
            displayName: "Rolled oats",
        });
        const store = await seedGroceryStore(sql, householdId, "Costco");
        const section = await seedGrocerySection(sql, householdId, store);
        for (const [id, name] of [
            [milk, "Milk"],
            [oats, "Rolled oats"],
        ] as const) {
            await seedGroceryLine(sql, {
                householdId,
                storeId: store,
                sectionId: section,
                foodId: id,
                displayName: name,
                amount: 1,
                unit: "each",
            });
        }
    });

    async function page(path: string): Promise<string> {
        const res = await webApp.request(`http://x${path}`, {
            headers: { cookie: await web.cookieOf(userId) },
        });
        expect(res.status).toBe(200);
        return res.text();
    }

    /** The score pills on a page, in order. */
    function pills(html: string): number[] {
        return [
            ...html.matchAll(/fd-score-pill__num" aria-hidden="true">(\d+)</g),
        ].map((m) => Number(m[1]));
    }

    test("the fridge shows the usual product's badge on the plain food and none on a food with nothing to score", async () => {
        const html = await page("/kitchen/fridge");
        const asked = await web.as(userId, "GET", "/api/v1/foods/food-rows");
        const usual = asked.foods.find(
            (f: { id: string }) => f.id === kirkland,
        ).score;
        expect(typeof usual).toBe("number");
        expect(pills(html)).toEqual([usual]);
    });

    test("the grocery list shows it on the plain food's line too", async () => {
        const asked = await web.as(userId, "GET", "/api/v1/foods/food-rows");
        const usual = asked.foods.find(
            (f: { id: string }) => f.id === kirkland,
        ).score;
        expect(pills(await page("/kitchen/groceries"))).toEqual([usual]);
    });

    test("a viewer's own weights change the badge the pages draw, as the api scored it", async () => {
        const before = pills(await page("/kitchen/fridge"));
        await web.as(userId, "PATCH", "/api/v1/foods/score-settings/me", {
            choice: { preset: "custom", weights: PROCESSING_ONLY },
        });
        const after = pills(await page("/kitchen/fridge"));
        expect(after).toHaveLength(1);
        expect(after).not.toEqual(before);
    });

    test("a score of 0 is drawn on the fridge and on the grocery list, not hidden as no score", async () => {
        const { sql } = getCtx();
        // NOVA 4 is the worst processing grade: weighted on processing alone
        // the score is the lowest there is.
        const cola = await food("Cola", {
            nutriscore_grade: "e",
            nova_group: 4,
            ecoscore_grade: "e",
            off_quality_fetched_at: "2026-11-09T12:00:00.000Z",
        });
        const [place] = await sql`select id from public.fridge_locations`;
        await seedFridgeItem(sql, householdId, place!.id, cola, {
            displayName: "Cola",
        });
        const [store] = await sql`select id from public.grocery_stores`;
        const [section] = await sql`select id from public.grocery_sections`;
        await seedGroceryLine(sql, {
            householdId,
            storeId: store!.id,
            sectionId: section!.id,
            foodId: cola,
            displayName: "Cola",
            amount: 1,
            unit: "each",
        });
        await web.as(userId, "PATCH", "/api/v1/foods/score-settings/me", {
            choice: { preset: "custom", weights: PROCESSING_ONLY },
        });
        for (const path of ["/kitchen/fridge", "/kitchen/groceries"]) {
            const drawn = pills(await page(path));
            expect(drawn).toHaveLength(2);
            expect(drawn).toContain(0);
        }
    });
});

describeDb(
    realApiAvailable,
    "the food page of a quick-logged food",
    (getCtx) => {
        const web = useRealApi(getCtx);
        let userId: string;
        let householdId: string;
        let foodId: string;

        beforeEach(async () => {
            const { sql, truncateAll } = getCtx();
            await truncateAll();
            ({ userId, householdId } = await seedHousehold(sql));
            await web.as(userId, "POST", "/api/v1/nutrition/meals", {
                description: "Burrito",
                meal_type: "dinner",
                calories: 850,
                protein_g: 35,
                carbs_g: 90,
                fat_g: 38,
            });
            const [row] = await sql`
            select id::text as id from public.foods
            where household_id = ${householdId} and name = 'Burrito'
        `;
            foodId = row.id as string;
        });

        async function page(): Promise<string> {
            const res = await webApp.request(`http://test/foods/${foodId}`, {
                headers: { cookie: await web.cookieOf(userId) },
            });
            expect(res.status).toBe(200);
            return res.text();
        }

        /** A usual product with numbers of its own stands behind the food. */
        async function underAUsual(): Promise<void> {
            const { sql } = getCtx();
            const [product] = await sql`
            insert into public.foods (
                household_id, kind, name, normalized_name, default_unit,
                allergens, calories, protein_g, carbs_g, fat_g,
                grams_per_each, generic_food_id, brand
            ) values (
                ${householdId}, 'food', 'Market burrito', 'market burrito',
                'g', ${sql.array([], "text")}, 200, 8, 25, 7, 250,
                ${foodId}, 'Market'
            ) returning id::text as id
        `;
            await sql`
            update public.foods set usual_product_id = ${product.id}
            where id = ${foodId}
        `;
        }

        /** The payload the Log button carries to the amount sheet. */
        function logPick(html: string): Record<string, any> {
            const raw = /data-fd-log-pick="([^"]*)"/.exec(html)?.[1];
            expect(raw).toBeDefined();
            return JSON.parse(
                raw!
                    .replaceAll("&quot;", '"')
                    .replaceAll("&#39;", "'")
                    .replaceAll("&amp;", "&"),
            );
        }

        test("its table is one column, a serving, not 100 g, and its Log button offers each from 1", async () => {
            const html = await page();
            expect(html).toContain("1 serving");
            expect(html).not.toMatch(/per 100 g|100 g serving|>100 g</i);
            const pick = logPick(html);
            expect(pick).toMatchObject({
                amount: 1,
                unit: "each",
                per_serving: true,
            });
            expect(pick.unit_hints).toEqual(["each"]);
            expect(pick.kcal_per_100g).toBe(850);
        });

        test("under a usual product with numbers it reads the usual's per 100 g, and the Log button starts from those in grams", async () => {
            await underAUsual();
            const html = await page();
            // The usual's own table: its 250 g piece and its per 100 g, never the
            // food's one serving.
            expect(html).toContain("1 serving · 250 g");
            expect(html).toContain(">100 g<");
            expect(html).toContain(">200<");
            expect(html).not.toContain(">850<");
            const pick = logPick(html);
            expect(pick).toMatchObject({ amount: 100, unit: "g" });
            expect(pick.kcal_per_100g).toBe(200);
            expect(pick).not.toHaveProperty("per_serving");
        });
    },
);
