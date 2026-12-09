// Missing for the plan · Add to groceries (POST /recipes/plan/add-missing)
// against real Postgres: the ticked foods the sheet posts, with and without its
// `food_ids_sent` marker, against the lines the server works out itself.
import { beforeEach, expect, test } from "bun:test";
import { SQL } from "bun";
import { Hono } from "hono";
import {
    seedFood,
    seedGroceryStore,
    seedHousehold,
} from "../support/fixtures.js";
import { describeDb, realApiAvailable } from "../support/db.js";
import { useRealApi } from "../support/web-db.js";
import { recipesRoutes } from "../../src/web/routes/recipes.js";

process.env.SESSION_SECRET ||= "01234567890123456789012345678901";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";

describeDb(realApiAvailable, "Missing for the plan, add ticked", (getCtx) => {
    let sql: SQL;
    let me: { userId: string; householdId: string };
    let foodIds: string[];

    const web = useRealApi(getCtx);
    const app = () => new Hono().route("/", recipesRoutes);

    beforeEach(async () => {
        const ctx = getCtx();
        sql = ctx.sql;
        await ctx.truncateAll();
        me = await seedHousehold(sql);
        const storeId = await seedGroceryStore(sql, me.householdId);
        await sql`
            insert into public.grocery_sections (
                id, household_id, store_id, name, sort_order, hidden, is_other
            )
            values (
                ${crypto.randomUUID()}, ${me.householdId}, ${storeId},
                ${"Other"}, ${0}, ${false}, ${true}
            )
        `;
        foodIds = [];
        for (const name of ["Flour", "Rice", "Beans", "Oats", "Salt"]) {
            foodIds.push(await seedFood(sql, me.householdId, { name }));
        }
        const recipeId = crypto.randomUUID();
        await sql`
            insert into public.recipes (
                id, household_id, creator_id, name, yield_portions
            )
            values (${recipeId}, ${me.householdId}, ${me.userId}, ${"Soup"}, ${2})
        `;
        for (const foodId of foodIds) {
            await web.as(
                me.userId,
                "POST",
                `/api/v1/recipes/recipes/${recipeId}/ingredients`,
                { food_id: foodId, amount: 200, unit: "g" },
            );
        }
        // Tomorrow in the household's zone (UTC: no profile zone is set).
        const tomorrow = new Date(Date.now() + 86_400_000)
            .toISOString()
            .slice(0, 10);
        await web.as(me.userId, "POST", "/api/v1/recipes/plans", {
            recipe_id: recipeId,
            date: tomorrow,
            slot: "dinner",
            servings: 2,
            member_ids: [me.userId],
        });
    });

    async function post(fields: [string, string][]) {
        const body = new URLSearchParams([["back", "recipes"], ...fields]);
        return app().request("http://test/recipes/plan/add-missing", {
            method: "POST",
            headers: {
                cookie: await web.cookieOf(me.userId),
                "content-type": "application/x-www-form-urlencoded",
            },
            body: body.toString(),
        });
    }

    const onList = async () =>
        (
            (await sql`
                select food_id, source from public.grocery_lines
                where household_id = ${me.householdId}
            `) as { food_id: string; source: string }[]
        ).sort((a, b) => a.food_id.localeCompare(b.food_id));

    const ticked = (ids: string[]): [string, string][] => [
        ["food_ids_sent", "1"],
        ...ids.map((id): [string, string] => ["food_ids[]", id]),
    ];

    test("two of five ticked, with the marker, add exactly those two", async () => {
        const res = await post(ticked([foodIds[1]!, foodIds[3]!]));
        expect(res.status).toBe(303);
        const rows = await onList();
        expect(rows.map((r) => r.food_id)).toEqual(
            [foodIds[1]!, foodIds[3]!].sort(),
        );
        expect(rows.every((r) => r.source === "plan")).toBe(true);
    });

    test("none ticked, with the marker, adds nothing", async () => {
        const res = await post(ticked([]));
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/recipes");
        expect(await onList()).toEqual([]);
    });

    test("an old form without the marker adds every missing food", async () => {
        const res = await post([]);
        expect(res.status).toBe(303);
        expect((await onList()).map((r) => r.food_id)).toEqual(
            [...foodIds].sort(),
        );
    });

    test("an id that is not among the missing foods is ignored", async () => {
        const other = await seedFood(sql, me.householdId, {
            name: "Pepper",
        });
        const res = await post(
            ticked([foodIds[0]!, other, crypto.randomUUID(), "not-an-id"]),
        );
        expect(res.status).toBe(303);
        expect((await onList()).map((r) => r.food_id)).toEqual([foodIds[0]!]);
    });
});
