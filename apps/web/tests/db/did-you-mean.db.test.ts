// "Did you mean …?" on the Kitchen's by-hand add forms, through the web in
// front of the real api: the question, each answer (new food, this food,
// this food and remember the name), the allergen check a picked food still
// gets, and what the question carries back into the form.
import { beforeEach, describe, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import { seedFood, seedHousehold } from "../support/fixtures.js";
import { useRealApi } from "../support/web-db.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

describeDb(realApiAvailable, "did you mean", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let householdId: string;
    let eggs: string;

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql));
        eggs = await seedFood(sql, householdId, { name: "Eggs" });
    });

    async function post(path: string, fields: Record<string, string>) {
        const res = await app.request(`http://x${path}`, {
            method: "POST",
            headers: {
                cookie: await web.cookieOf(ALICE),
                "content-type": "application/x-www-form-urlencoded",
            },
            body: new URLSearchParams(fields).toString(),
        });
        return { status: res.status, html: await res.text() };
    }

    async function store(): Promise<{
        id: string;
        sections: { id: string; is_other: boolean; hidden: boolean }[];
    }> {
        return web.as(ALICE, "POST", "/api/v1/kitchen/stores", {
            name: "Shop",
        });
    }

    const sql = () => getCtx().sql;
    const liveFoods = async () =>
        // collate "C": byte order, whatever locale the test cluster has.
        (
            await sql()`select name from public.foods where archived_at is null order by name collate "C"`
        ).map((r: { name: string }) => r.name);
    const aliases = async () =>
        (await sql()`select alias from public.food_aliases`).map(
            (r: { alias: string }) => r.alias,
        );
    const lineFoods = async () =>
        (
            await sql()`select food_id::text as food_id from public.grocery_lines order by created_at`
        ).map((r: { food_id: string }) => r.food_id);
    const itemFoods = async () =>
        (
            await sql()`select food_id::text as food_id from public.fridge_items order by created_at`
        ).map((r: { food_id: string }) => r.food_id);
    async function archive(name: string) {
        await sql()`update public.foods set archived_at = now() where name = ${name} and archived_at is null`;
    }

    function expectQuestion(
        html: string,
        foodId: string,
        replayed: Record<string, string>,
    ): void {
        expect(html).toContain("Did you mean");
        expect(html).toContain(`name="food_id" value="${foodId}"`);
        expect(html).toContain('name="new_food" value="1"');
        expect(html).toContain('name="remember_alias" value="1"');
        expect(html).toContain('name="alias_name" value="chicken egg"');
        for (const [name, value] of Object.entries(replayed)) {
            expect(html).toContain(`name="${name}" value="${value}"`);
        }
    }

    test("grocery by-hand add: ask, add as new, pick, pick and remember, then no question", async () => {
        const shop = await store();
        const LINES = "/kitchen/groceries/lines";
        const base = {
            kind: "food",
            store_id: shop.id,
            food_name: "chicken egg",
            qty_amount: "2",
            qty_unit: "each",
        };
        const ask = await post(LINES, base);
        expect(ask.status).toBe(409);
        expect(ask.html).toContain("fd-grocery-add");
        expect(ask.html).toContain("data-sheet-open-on-load");
        // The question sits in the Add sheet beside the open by-hand form.
        expect(ask.html).toContain('<details class="fd-kitchen-hand" open>');
        expectQuestion(ask.html, eggs, { qty_amount: "2" });
        expect(await liveFoods()).toEqual(["Eggs"]);
        expect(await lineFoods()).toEqual([]);

        expect((await post(LINES, { ...base, new_food: "1" })).status).toBe(
            303,
        );
        expect(await liveFoods()).toEqual(["Eggs", "chicken egg"]);
        await archive("chicken egg");
        await sql()`delete from public.grocery_lines`;

        const pick = await post(LINES, {
            ...base,
            food_id: eggs,
            alias_name: "chicken egg",
        });
        expect(pick.status).toBe(303);
        expect(await lineFoods()).toEqual([eggs]);
        expect(await aliases()).toEqual([]);
        await sql()`delete from public.grocery_lines`;

        const remember = await post(LINES, {
            ...base,
            food_id: eggs,
            alias_name: "chicken egg",
            remember_alias: "1",
        });
        expect(remember.status).toBe(303);
        expect(await aliases()).toContain("chicken egg");

        // Remembered: the typed name now goes straight to Eggs.
        expect((await post(LINES, base)).status).toBe(303);
        expect(await liveFoods()).toEqual(["Eggs"]);

        // A name like nothing in the catalog is a new food without a question.
        const tofu = await post(LINES, {
            kind: "food",
            store_id: shop.id,
            food_name: "tofu",
            qty_amount: "1",
            qty_unit: "g",
        });
        expect(tofu.status).toBe(303);
        expect(await liveFoods()).toContain("tofu");
    });

    test("fridge by-hand add: ask, add as new, pick, pick and remember, then no question", async () => {
        const place = await web.as(
            ALICE,
            "POST",
            "/api/v1/kitchen/fridge-locations",
            {
                name: "Fridge",
            },
        );
        const ITEMS = "/kitchen/fridge/items";
        const base = {
            kind: "food",
            location_id: place.id,
            food_name: "chicken egg",
            qty_amount: "3",
            qty_unit: "each",
        };
        const ask = await post(ITEMS, base);
        expect(ask.status).toBe(409);
        expect(ask.html).toContain("fd-fridge-add");
        expect(ask.html).toContain("data-sheet-open-on-load");
        expectQuestion(ask.html, eggs, base);
        expect(await itemFoods()).toEqual([]);
        expect(await liveFoods()).toEqual(["Eggs"]);

        // new_food=1 before any alias exists: the flag alone creates the row.
        expect((await post(ITEMS, { ...base, new_food: "1" })).status).toBe(
            303,
        );
        const [fresh] = await itemFoods();
        expect(fresh).not.toBe(eggs);
        await web.as(
            ALICE,
            "DELETE",
            `/api/v1/kitchen/fridge-items/${
                (await sql()`select id::text as id from public.fridge_items`)[0]
                    .id
            }`,
        );
        await archive("chicken egg");

        const pick = await post(ITEMS, {
            ...base,
            food_id: eggs,
            alias_name: "chicken egg",
        });
        expect(pick.status).toBe(303);
        expect(await itemFoods()).toEqual([eggs]);

        const remember = await post(ITEMS, {
            ...base,
            food_id: eggs,
            alias_name: "chicken egg",
            remember_alias: "1",
        });
        expect(remember.status).toBe(303);
        expect((await post(ITEMS, base)).status).toBe(303);
        expect((await post(ITEMS, { ...base, new_food: "1" })).status).toBe(
            303,
        );
        const tofu = await post(ITEMS, {
            kind: "food",
            location_id: place.id,
            food_name: "tofu",
            qty_amount: "100",
            qty_unit: "g",
        });
        expect(tofu.status).toBe(303);
    });

    describe("the allergen check on a picked food", () => {
        let noodles: string;
        beforeEach(async () => {
            noodles = await seedFood(sql(), householdId, { name: "Noodles" });
            await sql()`update public.foods set allergens = array['wheat'] where id = ${noodles}::uuid`;
            await sql()`
                insert into public.member_allergens (household_id, user_id, allergen)
                values (${householdId}, ${ALICE}, 'wheat')
            `;
        });

        test("the question never carries a confirm, so the pick is still checked", async () => {
            const shop = await store();
            const base = {
                kind: "food",
                store_id: shop.id,
                food_name: "egg noodles",
                qty_amount: "1",
                qty_unit: "g",
            };
            const ask = await post("/kitchen/groceries/lines", {
                ...base,
                confirm_allergen: "1",
            });
            expect(ask.status).toBe(409);
            const question = ask.html.match(
                /<div data-fill-transient class="fd-did-you-mean-block">[\s\S]*?<\/form>\s*<\/div>/,
            )?.[0];
            expect(question).toBeDefined();
            expect(question!).not.toContain('name="confirm_allergen"');
            const block = await post("/kitchen/groceries/lines", {
                ...base,
                food_id: noodles,
                alias_name: "egg noodles",
            });
            expect(block.status).toBe(400);
            expect(block.html.toLowerCase()).toContain("wheat");
            expect(await lineFoods()).toEqual([]);
        });

        test("Add anyway keeps remember the name", async () => {
            const shop = await store();
            const fields = {
                kind: "food",
                store_id: shop.id,
                food_name: "egg noodles",
                qty_amount: "1",
                qty_unit: "g",
                food_id: noodles,
                alias_name: "egg noodles",
                remember_alias: "1",
            };
            const block = await post("/kitchen/groceries/lines", fields);
            expect(block.status).toBe(400);
            expect(block.html.toLowerCase()).toContain("wheat");
            const ok = await post("/kitchen/groceries/lines", {
                ...fields,
                confirm_allergen: "1",
            });
            expect(ok.status).toBe(303);
            expect(await aliases()).toContain("egg noodles");
            expect(await lineFoods()).toEqual([noodles]);
        });
    });

    test("the grocery question carries the filtered page and the section back", async () => {
        const shop = await store();
        const section = shop.sections.find((s) => !s.is_other && !s.hidden)!;
        expect(section).toBeDefined();
        const filtered = `/kitchen/groceries?store=${shop.id}`;
        const res = await post("/kitchen/groceries/lines", {
            kind: "food",
            store_id: shop.id,
            section_id: section.id,
            food_name: "chicken egg",
            qty_amount: "2",
            qty_unit: "each",
            return_to: filtered,
        });
        expect(res.status).toBe(409);
        expectQuestion(res.html, eggs, {
            section_id: section.id,
            return_to: filtered,
        });
    });
});
