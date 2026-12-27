// The log sheet through the web in front of the real api: how the search
// shapes its groups (units, servings, scores, where a row opens), the Open
// Food Facts group (from a canned Open Food Facts, never the network), and
// what each log form writes. The forms' refusals, Again and
// meal edits are in real-api-log.db.test.ts.
import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describeDb, realApiAvailable, type DbCtx } from "../support/db.js";
import { seedFood, seedHousehold, seedRecipe } from "../support/fixtures.js";
import { useRealApi, type WebDb } from "../support/web-db.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

const BARCODE = "1111111111111";
/** A second product, with per-100 g figures, that the log tests file by barcode. */
const BARCODE_100G = "2222222222222";
const ZONE = "America/Los_Angeles";

type Item = Record<string, unknown>;
type Body = { groups: { kind: string; items: Item[] }[] };

const names = (body: Body) =>
    body.groups.flatMap((g) => g.items.map((i) => String(i.name)));
const group = (body: Body, kind: string) =>
    body.groups.find((g) => g.kind === kind);

/** The household and its catalog every test starts from. */
function setup(getCtx: () => DbCtx, web: WebDb) {
    const s = {
        alice: "",
        householdId: "",
        egg: "",
        eggplant: "",
        rice: "",
        sql: () => getCtx().sql,
        async food(
            name: string,
            fields: Record<string, unknown> = {},
        ): Promise<string> {
            const id = await seedFood(s.sql(), s.householdId, { name });
            const set = { default_unit: "g", ...fields };
            await s.sql()`update public.foods set ${s.sql()(set)} where id = ${id}::uuid`;
            return id;
        },
        /** Half & Half: per 100 ml, a 1 tbsp (30 ml) serving, 40 kcal a tbsp. */
        halfAndHalf(): Promise<string> {
            return s.food("Half & Half", {
                calories: (40 / 30) * 100,
                fat_g: 10,
                nutrition_basis: "100ml",
                serving_label: "1 tbsp (30 ml)",
                serving_amount: 30,
                serving_unit: "ml",
            });
        },
        async get(path: string) {
            return app.request(`http://x${path}`, {
                headers: { cookie: await web.cookieOf(s.alice) },
            });
        },
        async search(q: string, extra = ""): Promise<Body> {
            const res = await s.get(
                `/api/log/search?q=${encodeURIComponent(q)}${extra}`,
            );
            expect(res.status).toBe(200);
            return (await res.json()) as Body;
        },
        async post(path: string, fields: Record<string, string>) {
            const res = await app.request(`http://x${path}`, {
                method: "POST",
                headers: {
                    cookie: await web.cookieOf(s.alice),
                    "content-type": "application/x-www-form-urlencoded",
                },
                body: new URLSearchParams(fields).toString(),
            });
            return { status: res.status, html: await res.text() };
        },
        async meals() {
            return (await s.sql()`
                select id::text as id, logged_at, meal_type, description,
                    calories::float8 as calories, protein_g::float8 as protein_g,
                    carbs_g::float8 as carbs_g, fat_g::float8 as fat_g
                from public.meals where user_id = ${s.alice} order by logged_at, id
            `) as {
                id: string;
                logged_at: Date;
                meal_type: string;
                description: string;
                calories: number | null;
                protein_g: number | null;
                carbs_g: number | null;
                fat_g: number | null;
            }[];
        },
        async items() {
            return (await s.sql()`
                select food_id::text as food_id, recipe_id::text as recipe_id,
                    amount::float8 as amount, unit, grams::float8 as grams,
                    calories::float8 as calories
                from public.meal_items where user_id = ${s.alice} order by created_at
            `) as Item[];
        },
    };
    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: s.alice, householdId: s.householdId } =
            await seedHousehold(sql));
        await sql`
            insert into public.profiles (user_id, timezone, preferred_weight_unit)
            values (${s.alice}, ${ZONE}, 'lb')
            on conflict (user_id) do update set timezone = excluded.timezone,
                preferred_weight_unit = excluded.preferred_weight_unit
        `;
        s.egg = await s.food("Egg", { calories: 155 });
        s.eggplant = await s.food("Eggplant", { calories: 25 });
        s.rice = await s.food("Fried rice", { calories: 160 });
        await sql`
            insert into public.food_aliases (household_id, alias, food_id)
            values (${s.householdId}, 'aubergine', ${s.eggplant})
        `;
        await seedRecipe(sql, s.householdId, s.alice, {
            name: "Omelette",
            yieldPortions: 2,
            ingredients: [{ name: "Egg", amount: 100, unit: "g" }],
        });
    });
    return s;
}

/** Counts the web's calls to the api's Open Food Facts search, or fails them. */
function offSearchCalls() {
    const real = globalThis.fetch;
    const state = { calls: 0, fail: false };
    beforeEach(() => {
        state.calls = 0;
        state.fail = false;
        globalThis.fetch = (async (
            input: string | URL | Request,
            init?: RequestInit,
        ) => {
            const url = String(input instanceof Request ? input.url : input);
            if (url.includes("/api/v1/views/log-pages/search/off")) {
                state.calls += 1;
                if (state.fail) return new Response("{}", { status: 502 });
            }
            return real(input, init);
        }) as typeof fetch;
    });
    afterEach(() => {
        globalThis.fetch = real;
    });
    return state;
}

describeDb(realApiAvailable, "the log sheet", (getCtx) => {
    const web = useRealApi(getCtx);
    const s = setup(getCtx, web);

    describe("search", () => {
        test("signed out it is the sign-in page, as other member JSON routes are", async () => {
            const res = await app.request("http://x/api/log/search?q=egg");
            expect(res.status).toBe(200);
            expect(res.headers.get("content-type")).toContain("text/html");
            expect(await res.text()).toContain('name="session_id"');
        });

        test("the household's foods come first; plural, alias and word order still find them", async () => {
            expect(
                group(await s.search("egg"), "food")?.items.map((i) => i.name),
            ).toEqual(["Egg", "Eggplant"]);
            expect(names(await s.search("eggs"))).toContain("Egg");
            expect(names(await s.search("aubergine"))).toContain("Eggplant");
            expect(names(await s.search("rice fried"))).toContain("Fried rice");
        });

        test("a per-100 ml food with a pack serving leads with portion and ml", async () => {
            await s.halfAndHalf();
            const item = group(await s.search("half"), "food")?.items.find(
                (i) => i.name === "Half & Half",
            );
            expect(item?.unit_hints).toEqual(["portion", "ml"]);
            expect(item?.basis).toBe("100ml");
            expect(item?.serving).toEqual({
                label: "1 tbsp (30 ml)",
                amount: 30,
                unit: "ml",
            });
        });

        test("a per-100 g food keeps grams alone, or leads with its serving when it has one", async () => {
            const egg = group(await s.search("egg"), "food")?.items.find(
                (i) => i.name === "Egg",
            );
            expect(egg?.unit_hints).toEqual(["g"]);
            expect(egg?.serving).toBeUndefined();
            expect(egg?.basis).toBeUndefined();
            await s.food("Granola", {
                calories: 450,
                serving_label: "1/2 cup (45 g)",
                serving_amount: 45,
                serving_unit: "g",
            });
            expect(
                group(await s.search("granola"), "food")?.items[0]?.unit_hints,
            ).toEqual(["portion", "g"]);
        });

        test("a recipe is portions only and opens its page; a food opens its own", async () => {
            const recipe = group(await s.search("omelette"), "recipe")
                ?.items[0];
            expect(recipe).toMatchObject({
                name: "Omelette",
                unit_hints: ["portion"],
                source: "recipe",
                open: `/recipes/${String(recipe?.recipe_id)}`,
                loggable: true,
            });
            expect(recipe?.kcal_per_100g).toBeUndefined();
            for (const item of group(await s.search("egg"), "food")!.items) {
                expect(item.open).toBe(`/foods/${String(item.food_id)}`);
                expect(item.loggable).toBe(true);
            }
        });

        test("no words is the person's history, and a recipe meal carries what a re-log needs", async () => {
            const [recipe] =
                await s.sql()`select id::text as id from public.recipes where name = 'Omelette'`;
            await s.sql()`update public.foods set protein_g = 13, carbs_g = 1, fat_g = 11 where id = ${s.egg}::uuid`;
            const mealId = crypto.randomUUID();
            await s.sql()`
                insert into public.meals (id, user_id, logged_at, meal_type, description, calories, idempotency_key)
                values (${mealId}, ${s.alice}, now() - interval '1 day', 'dinner', 'Omelette night', 400, ${`auto:${mealId}`})
            `;
            await s.sql()`
                insert into public.meal_items (meal_id, user_id, household_id, recipe_id, label, amount, unit, portions, calories, sort_order)
                values (${mealId}, ${s.alice}, ${s.householdId}, ${recipe.id}, 'Omelette', 1, 'portion', 1, 400, 0)
            `;
            const empty = await s.search("");
            expect(empty.groups.map((g) => g.kind)).toEqual(["history"]);
            // A recipe line's figures are the recipe's own today (100 g of Egg
            // over 2 portions), not what the meal logged then.
            expect(empty.groups[0]!.items[0]).toMatchObject({
                id: mealId,
                meal_id: mealId,
                recipe_id: recipe.id,
                kcal: 77.5,
                meal_kcal: 400,
                amount: 1,
                unit: "portion",
                unit_hints: ["portion"],
                open: `/?log=meal:${mealId}`,
                loggable: true,
            });
            // The same meal read back for `/?log=meal:<id>` prefills the form.
            const res = await s.get(`/api/log/meal/${mealId}`);
            expect(res.status).toBe(200);
            expect(await res.json()).toMatchObject({
                id: mealId,
                meal_id: mealId,
                name: "Omelette night",
                recipe_id: recipe.id,
                amount: 1,
                unit: "portion",
                open: `/?log=meal:${mealId}`,
                loggable: true,
            });
            expect((await s.get("/api/log/meal/meal-1")).status).toBe(404);
        });

        test("a scored food's badge follows the viewer's own weights, in stock rows too", async () => {
            const yogurt = await s.food("Greek yogurt", {
                calories: 59,
                protein_g: 10,
                sugar_g: 4,
                saturated_fat_g: 2,
                grams_per_each: 170,
                nutriscore_grade: "a",
                nova_group: 4,
                ecoscore_grade: "b",
            });
            await s.sql()`update public.foods set off_quality_fetched_at = now() where id = ${yogurt}::uuid`;
            const place = await web.as(
                s.alice,
                "POST",
                "/api/v1/kitchen/fridge-locations",
                { name: "Fridge" },
            );
            await web.as(s.alice, "POST", "/api/v1/kitchen/fridge-items", {
                kind: "food",
                food_id: yogurt,
                amount: 2,
                unit: "each",
                location_id: place.id,
            });
            const scoreOf = async () =>
                group(await s.search("greek"), "food")?.items.find(
                    (i) => i.food_id === yogurt,
                )?.product_score;
            const byDefault = await scoreOf();
            expect(typeof byDefault).toBe("number");
            await web.as(s.alice, "PATCH", "/api/v1/foods/score-settings/me", {
                choice: {
                    preset: "custom",
                    weights: {
                        nutrition: 0,
                        processing: 100,
                        additives: 0,
                        environment: 0,
                    },
                },
            });
            const custom = await scoreOf();
            expect(typeof custom).toBe("number");
            expect(custom).not.toBe(byDefault);
            // NOVA 4 is the worst processing grade: weighted on processing alone
            // the score is the lowest there is.
            expect(custom).toBe(0);
        });

        test("a plain food shows its usual product's badge in a search and a past meal's prefill; a food with nothing to score shows none", async () => {
            const quality = {
                nutriscore_grade: "c",
                nova_group: 3,
                ecoscore_grade: "d",
                off_quality_fetched_at: new Date().toISOString(),
            };
            const milk = await s.food("Milk plain", { calories: 50 });
            const kirkland = await s.food("Kirkland milk", {
                calories: 50,
                generic_food_id: milk,
                ...quality,
            });
            await s.sql()`update public.foods set usual_product_id = ${kirkland}::uuid where id = ${milk}::uuid`;
            const plainDrink = await s.food("Plain drink", { calories: 30 });
            const place = await web.as(
                s.alice,
                "POST",
                "/api/v1/kitchen/fridge-locations",
                { name: "Fridge" },
            );
            await web.as(s.alice, "POST", "/api/v1/kitchen/fridge-items", {
                kind: "food",
                food_id: milk,
                amount: 1,
                unit: "each",
                location_id: place.id,
            });
            const mealId = crypto.randomUUID();
            await s.sql()`
                insert into public.meals (id, user_id, logged_at, meal_type, description, calories, idempotency_key)
                values (${mealId}, ${s.alice}, now() - interval '1 day', 'lunch', 'Milk plain', 50, ${`auto:${mealId}`})
            `;
            await s.sql()`
                insert into public.meal_items (meal_id, user_id, household_id, food_id, label, amount, unit, calories, sort_order)
                values (${mealId}, ${s.alice}, ${s.householdId}, ${milk}, 'Milk plain', 100, 'g', 50, 0)
            `;
            const body = await s.search("milk");
            const badge = (kind: string, foodId: string) =>
                group(body, kind)?.items.find((i) => i.food_id === foodId)
                    ?.product_score;
            const usual = badge("food", kirkland);
            expect(typeof usual).toBe("number");
            expect(badge("food", milk)).toBe(usual);
            const drink = group(await s.search("drink"), "food")?.items.find(
                (i) => i.food_id === plainDrink,
            );
            expect(drink).toBeDefined();
            expect(drink).not.toHaveProperty("product_score");
            const prefill = (await (
                await s.get(`/api/log/meal/${mealId}`)
            ).json()) as Item;
            expect(prefill.product_score).toBe(usual);
        });

        test("the api's rate-limit refusal is a 429 with its headers, not a 500", async () => {
            const real = globalThis.fetch;
            globalThis.fetch = (async (
                input: string | URL | Request,
                init?: RequestInit,
            ) => {
                const url = String(
                    input instanceof Request ? input.url : input,
                );
                if (url.includes("/api/v1/views/log-pages/search")) {
                    return Response.json(
                        {
                            type: "about:blank",
                            title: "Too Many Requests",
                            status: 429,
                            code: "rate_limited",
                            detail: "Rate limit exceeded (120 requests per minute)",
                        },
                        { status: 429, headers: { "retry-after": "17" } },
                    );
                }
                return real(input, init);
            }) as typeof fetch;
            try {
                const res = await s.get("/api/log/search?q=egg");
                expect(res.status).toBe(429);
                expect(res.headers.get("x-ratelimit-limit")).toBe("120");
                expect(res.headers.get("x-ratelimit-remaining")).toBe("0");
                expect(res.headers.get("retry-after")).toBe("17");
                expect(await res.json()).toMatchObject({
                    error: "rate_limited",
                });
            } finally {
                globalThis.fetch = real;
            }
            const ok = await s.get("/api/log/search?q=egg");
            expect(ok.status).toBe(200);
            expect(Number(ok.headers.get("x-ratelimit-limit"))).toBeGreaterThan(
                0,
            );
        });
    });

    describe("POST /log", () => {
        test("150 g of a food writes one meal at 1.5× its per-100 g figures", async () => {
            await s.sql()`update public.foods set calories = 100, protein_g = 10, carbs_g = 20, fat_g = 5 where id = ${s.rice}::uuid`;
            const res = await s.post("/log", {
                food_id: s.rice,
                amount: "150",
                unit: "g",
                meal_type: "lunch",
                day: "2026-11-01",
                time: "12:00",
            });
            expect(res.status).toBe(303);
            const [meal] = await s.meals();
            expect(meal).toMatchObject({
                calories: 150,
                protein_g: 15,
                carbs_g: 30,
                fat_g: 7.5,
            });
            expect((await s.items()).map((i) => i.food_id)).toEqual([s.rice]);
        });

        test("a recipe portion writes one meal with a recipe item", async () => {
            const [recipe] =
                await s.sql()`select id::text as id from public.recipes where name = 'Omelette'`;
            const res = await s.post("/log", {
                recipe_id: recipe.id,
                amount: "1",
                unit: "portion",
                meal_type: "dinner",
                day: "2026-11-01",
                time: "18:00",
            });
            expect(res.status).toBe(303);
            expect((await s.items()).map((i) => i.recipe_id)).toEqual([
                recipe.id,
            ]);
        });

        test("a local time with no offset stays on that day in the person's zone", async () => {
            await s.sql()`update public.foods set grams_per_each = 50 where id = ${s.egg}::uuid`;
            const res = await s.post("/log", {
                food_id: s.egg,
                amount: "1",
                unit: "each",
                meal_type: "dinner",
                day: "2026-11-01",
                time: "21:00",
            });
            expect(res.status).toBe(303);
            expect((await s.meals())[0]!.logged_at.toISOString()).toBe(
                "2026-11-02T05:00:00.000Z",
            );
        });

        test("an amount past the limit is refused once, inside the reopened sheet", async () => {
            const res = await s.post("/log", {
                food_id: s.egg,
                amount: "5001",
                unit: "g",
                meal_type: "lunch",
                day: "2026-11-01",
                time: "12:00",
            });
            expect(res.status).toBe(400);
            expect(res.html).toContain("fd-log-amount");
            expect(res.html).not.toContain("Adjust the amount and try again.");
            expect(res.html).not.toContain('class="error-banner');
            expect(await s.meals()).toEqual([]);
        });

        test("a meal type that is not one is refused", async () => {
            const res = await s.post("/log", {
                food_id: s.egg,
                amount: "50",
                unit: "g",
                meal_type: "brunch",
                day: "2026-11-01",
                time: "12:00",
            });
            expect(res.status).toBe(400);
            expect(await s.meals()).toEqual([]);
        });

        test("a per-100 ml food logs in ml and snapshots the amount, unit and figures, no density guessed", async () => {
            const food = await s.halfAndHalf();
            const res = await s.post("/log", {
                food_id: food,
                amount: "30",
                unit: "ml",
                meal_type: "breakfast",
                day: "2026-11-01",
                time: "08:00",
            });
            expect(res.status).toBe(303);
            expect((await s.meals())[0]!.calories).toBe(40);
            expect(await s.items()).toEqual([
                {
                    food_id: food,
                    recipe_id: null,
                    amount: 30,
                    unit: "ml",
                    grams: null,
                    calories: 40,
                },
            ]);
        });

        test("portions of a food log its pack serving in the serving's own unit", async () => {
            const food = await s.halfAndHalf();
            for (const [portions, ml, kcal] of [
                ["1", 30, 40],
                ["2", 60, 80],
            ] as const) {
                await s.sql()`delete from public.meal_items`;
                await s.sql()`delete from public.meals`;
                const res = await s.post("/log", {
                    food_id: food,
                    amount: portions,
                    unit: "portion",
                    meal_type: "breakfast",
                    day: "2026-11-01",
                    time: "08:00",
                });
                expect(res.status).toBe(303);
                expect((await s.meals())[0]!.calories).toBe(kcal);
                expect(
                    (await s.items()).map((i) => [i.amount, i.unit]),
                ).toEqual([[ml, "ml"]]);
            }
        });

        test("a portion of a food with no pack serving is refused", async () => {
            const res = await s.post("/log", {
                food_id: s.egg,
                amount: "1",
                unit: "portion",
                meal_type: "lunch",
                day: "2026-11-01",
                time: "12:00",
            });
            expect(res.status).toBe(400);
            expect(await s.meals()).toEqual([]);
        });
    });

    describe("a quick-logged food in the log form", () => {
        /** A burrito quick-logged through the api: one serving's numbers, no weight. */
        async function burrito(): Promise<string> {
            await web.as(s.alice, "POST", "/api/v1/nutrition/meals", {
                description: "Burrito",
                meal_type: "dinner",
                logged_at: "2026-10-30T12:00:00.000Z",
                calories: 850,
                protein_g: 35,
                carbs_g: 90,
                fat_g: 38,
            });
            const [row] = (await s.sql()`
                select id::text as id from public.foods
                where household_id = ${s.householdId} and name = 'Burrito'
            `) as { id: string }[];
            return row!.id;
        }

        function amountSheet(html: string): string {
            const start = html.indexOf('id="fd-log-amount"');
            expect(start).toBeGreaterThan(-1);
            return html.slice(start, html.indexOf("</dialog>", start));
        }

        const logged = async (fields: Record<string, string>) =>
            s.post("/log", {
                meal_type: "lunch",
                day: "2026-11-01",
                time: "12:00",
                ...fields,
            });
        const mealOn = async (day: string) =>
            (await s.meals()).find(
                (m) => m.logged_at.toISOString().slice(0, 10) === day,
            );

        test("2 each is written at twice the serving's numbers", async () => {
            const food = await burrito();
            const res = await logged({
                food_id: food,
                amount: "2",
                unit: "each",
            });
            expect(res.status).toBe(303);
            expect(await mealOn("2026-11-01")).toMatchObject({
                calories: 1700,
                protein_g: 70,
                carbs_g: 180,
                fat_g: 76,
            });
        });

        test("300 g is refused and writes nothing; the form opens again with each alone, from 1, at the serving's numbers", async () => {
            const food = await burrito();
            const res = await logged({
                food_id: food,
                amount: "300",
                unit: "g",
            });
            expect(res.status).toBe(400);
            expect(await mealOn("2026-11-01")).toBeUndefined();
            const sheet = amountSheet(res.html);
            expect(sheet).toContain("Unit “g” is not available for this food.");
            expect(sheet).toContain("Generic · 850 kcal per serving");
            expect(sheet).not.toContain("per 100 g");
            expect(sheet).toMatch(/name="amount" value="1"/);
            // One unit: nothing to choose between, and no gram chip.
            expect(sheet).toContain(
                '<div class="fd-log-units" data-fd-log-units><input type="hidden" name="unit" value="each"></div>',
            );
            expect(sheet).toContain(
                '<dd class="fd-macro-tile__value">850</dd>',
            );
        });

        test("a past meal of it opens the form on each alone, at its 2, with the serving's numbers", async () => {
            const food = await burrito();
            const res = await logged({
                food_id: food,
                amount: "2",
                unit: "each",
            });
            expect(res.status).toBe(303);
            const meal = await mealOn("2026-11-01");
            const prefill = await (
                await s.get(`/api/log/meal/${meal!.id}`)
            ).json();
            expect(prefill).toMatchObject({
                food_id: food,
                amount: 2,
                unit: "each",
                unit_hints: ["each"],
                per_serving: true,
                kcal_per_100g: 850,
                meal_kcal: 1700,
            });
        });

        test("under a usual product with numbers it logs in grams from the usual's per 100 g", async () => {
            const food = await burrito();
            const [product] = (await s.sql()`
                insert into public.foods (
                    household_id, kind, name, normalized_name, default_unit,
                    allergens, calories, protein_g, carbs_g, fat_g,
                    grams_per_each, generic_food_id, brand
                ) values (
                    ${s.householdId}, 'food', 'Market burrito', 'market burrito',
                    'g', ${s.sql().array([], "text")}, 200, 8, 25, 7, 250,
                    ${food}, 'Market'
                ) returning id::text as id
            `) as { id: string }[];
            await s.sql()`
                update public.foods set usual_product_id = ${product!.id}
                where id = ${food}
            `;
            const res = await logged({
                food_id: food,
                amount: "300",
                unit: "g",
            });
            expect(res.status).toBe(303);
            expect(await mealOn("2026-11-01")).toMatchObject({ calories: 600 });
        });
    });

    describe("When rows: Day and Through", () => {
        // LA is UTC-8 in January: noon there is 20:00Z.
        const noon = (day: string) => `${day}T20:00:00.000Z`;

        const batched = async () =>
            (
                (await s.sql()`
                    select logged_at, log_batch_id::text as batch
                    from public.meals where user_id = ${s.alice}
                    order by logged_at
                `) as { logged_at: Date; batch: string | null }[]
            ).map((m) => [m.logged_at.toISOString(), m.batch] as const);

        test("Day through Through writes one meal a day, all in one batch", async () => {
            const res = await s.post("/log", {
                food_id: s.rice,
                amount: "100",
                unit: "g",
                meal_type: "lunch",
                day: "2027-01-05",
                through: "2027-01-09",
                time: "12:00",
                submit_key: "range-1",
            });
            expect(res.status).toBe(303);
            const rows = await batched();
            expect(rows.map(([at]) => at)).toEqual([
                noon("2027-01-05"),
                noon("2027-01-06"),
                noon("2027-01-07"),
                noon("2027-01-08"),
                noon("2027-01-09"),
            ]);
            expect(new Set(rows.map(([, batch]) => batch)).size).toBe(1);
            expect(rows[0]![1]).not.toBeNull();
            expect((await s.items()).map((i) => i.food_id)).toEqual(
                Array(5).fill(s.rice),
            );
        });

        test("the same sheet posted twice writes the range once", async () => {
            const fields = {
                food_id: s.rice,
                amount: "100",
                unit: "g",
                meal_type: "lunch",
                day: "2027-01-05",
                through: "2027-01-07",
                time: "12:00",
                submit_key: "range-2",
            };
            expect((await s.post("/log", fields)).status).toBe(303);
            expect((await s.post("/log", fields)).status).toBe(303);
            expect(await s.meals()).toHaveLength(3);
        });

        test("a one-day meal first does not swallow a range starting that day", async () => {
            const same = {
                food_id: s.rice,
                amount: "100",
                unit: "g",
                meal_type: "lunch",
                day: "2027-01-05",
                time: "12:00",
            };
            expect((await s.post("/log", same)).status).toBe(303);
            expect(await s.meals()).toHaveLength(1);
            const range = await s.post("/log", {
                ...same,
                through: "2027-01-07",
                submit_key: "range-3",
            });
            expect(range.status).toBe(303);
            expect((await batched()).map(([at]) => at)).toEqual([
                noon("2027-01-05"),
                noon("2027-01-05"),
                noon("2027-01-06"),
                noon("2027-01-07"),
            ]);
        });

        test("quick calories over a range writes a meal a day", async () => {
            const res = await s.post("/log/quick", {
                calories: "300",
                meal_type: "dinner",
                description: "Soup",
                day: "2027-01-05",
                through: "2027-01-06",
                time: "12:00",
                submit_key: "quick-1",
            });
            expect(res.status).toBe(303);
            const meals = await s.meals();
            expect(meals.map((m) => [m.description, m.calories])).toEqual([
                ["Soup", 300],
                ["Soup", 300],
            ]);
            expect(new Set((await batched()).map(([, b]) => b)).size).toBe(1);
        });

        test("a range over 62 days is refused in the reopened sheet, nothing written", async () => {
            const res = await s.post("/log", {
                food_id: s.rice,
                amount: "100",
                unit: "g",
                meal_type: "lunch",
                day: "2027-01-05",
                through: "2027-04-05",
                time: "12:00",
                submit_key: "range-4",
            });
            expect(res.status).toBe(400);
            expect(res.html).toContain("through must be within 62 days");
            // What was typed comes back in the sheet.
            expect(res.html).toMatch(
                /name="through" type="date" value="2027-04-05"/,
            );
            expect(res.html).toContain('value="range-4"');
            expect(await s.meals()).toEqual([]);
        });

        test("a day past a year ahead is refused by name", async () => {
            const res = await s.post("/log/quick", {
                calories: "300",
                meal_type: "dinner",
                day: "2099-01-01",
                time: "12:00",
            });
            expect(res.status).toBe(400);
            expect(await s.meals()).toEqual([]);
        });

        test("Delete this and later removes that day and the rest of its range", async () => {
            await s.post("/log", {
                food_id: s.rice,
                amount: "100",
                unit: "g",
                meal_type: "lunch",
                day: "2027-01-05",
                through: "2027-01-09",
                time: "12:00",
                submit_key: "range-5",
            });
            const [, , third] = await s.meals();
            const res = await s.post(`/meals/${third!.id}/delete`, {
                return_to: "/?date=2027-01-07",
                scope: "following",
            });
            expect(res.status).toBe(303);
            expect((await batched()).map(([at]) => at)).toEqual([
                noon("2027-01-05"),
                noon("2027-01-06"),
            ]);
        });
    });

    describe("quick calories, water and weight", () => {
        test("quick calories with no time stay a totals-only meal, and a described meal with all four macros makes a food and one item of it", async () => {
            expect(
                (
                    await s.post("/log/quick", {
                        calories: "350",
                        meal_type: "snack",
                    })
                ).status,
            ).toBe(303);
            const res = await s.post("/log/quick", {
                calories: "350",
                protein_g: "12",
                carbs_g: "40",
                fat_g: "14",
                description: "Coffee",
                meal_type: "snack",
                day: "2026-11-01",
                time: "12:00",
            });
            expect(res.status).toBe(303);
            const meals = await s.meals();
            expect(meals).toHaveLength(2);
            const coffee = meals.find((m) => m.description === "Coffee")!;
            expect(coffee).toMatchObject({
                calories: 350,
                protein_g: 12,
                carbs_g: 40,
                fat_g: 14,
            });
            // Calories alone is no quick log: one meal, no food and no item. The
            // four macros are: a food named by the text, and one "each" of it.
            const foods = (await s.sql()`
                select id::text as id, calories::float8 as calories,
                    protein_g::float8 as protein_g, carbs_g::float8 as carbs_g,
                    fat_g::float8 as fat_g, quick_logged, grams_per_each::float8 as grams_per_each
                from public.foods
                where household_id = ${s.householdId} and name = 'Coffee'
            `) as {
                id: string;
                calories: number;
                protein_g: number;
                carbs_g: number;
                fat_g: number;
                quick_logged: boolean;
                grams_per_each: number | null;
            }[];
            expect(foods).toHaveLength(1);
            expect(foods[0]).toMatchObject({
                calories: 350,
                protein_g: 12,
                carbs_g: 40,
                fat_g: 14,
                quick_logged: true,
                // The numbers are one serving's: the food stores no weight per piece.
                grams_per_each: null,
            });
            expect(await s.items()).toEqual([
                {
                    food_id: foods[0]!.id,
                    recipe_id: null,
                    amount: 1,
                    unit: "each",
                    grams: null,
                    calories: 350,
                },
            ]);
            const counted = (await s.sql()`
                select count(*)::int as n from public.meal_items
                where meal_id = ${coffee.id}::uuid
            `) as { n: number }[];
            expect(counted[0]?.n).toBe(1);
        });

        test("with strict-macros off the placeholder name is no refusal: the totals-only meal it always was, and no food", async () => {
            const res = await s.post("/log/quick", {
                calories: "850",
                protein_g: "35",
                carbs_g: "90",
                fat_g: "38",
                description: "Quick calories",
                meal_type: "dinner",
            });
            expect(res.status).toBe(303);
            expect(await s.meals()).toHaveLength(1);
            expect(await s.items()).toEqual([]);
            const foods = (await s.sql()`
                select id from public.foods
                where household_id = ${s.householdId} and name = 'Quick calories'
            `) as unknown[];
            expect(foods).toHaveLength(0);
        });

        test("with strict-macros off a Name of spaces only is the placeholder name: a totals-only meal, no food, and a Name with text still makes its food", async () => {
            let at = 0;
            for (const blank of ["   ", "\u00a0", "\t", " \u00a0\t "]) {
                const res = await s.post("/log/quick", {
                    calories: "850",
                    protein_g: "35",
                    carbs_g: "90",
                    fat_g: "38",
                    description: blank,
                    meal_type: "dinner",
                    day: "2026-11-02",
                    time: `1${at}:00`,
                });
                expect(res.status).toBe(303);
                at += 1;
            }
            const meals = await s.meals();
            expect(meals).toHaveLength(4);
            // Each is the sheet's placeholder, saved as it always was: the
            // typed totals, no item, and no food made from spaces.
            expect(meals.map((m) => m.description)).toEqual(
                Array(4).fill("Quick calories"),
            );
            expect(meals.map((m) => m.calories)).toEqual(Array(4).fill(850));
            expect(await s.items()).toEqual([]);
            const none = (await s.sql()`
                select name from public.foods
                where household_id = ${s.householdId}
                    and (name ~ '^[[:space:]]*$' or lower(name) = 'quick calories')
            `) as unknown[];
            expect(none).toHaveLength(0);
            // A Name with text in it, spaces around it included, is a name: its
            // food is made under the trimmed text, and the meal has one item.
            const named = await s.post("/log/quick", {
                calories: "850",
                protein_g: "35",
                carbs_g: "90",
                fat_g: "38",
                description: " Burrito ",
                meal_type: "dinner",
                day: "2026-11-02",
                time: "20:00",
            });
            expect(named.status).toBe(303);
            const burrito = (await s.sql()`
                select id::text as id from public.foods
                where household_id = ${s.householdId} and name = 'Burrito'
            `) as { id: string }[];
            expect(burrito).toHaveLength(1);
            const items = await s.items();
            expect(items).toHaveLength(1);
            expect(items[0]).toMatchObject({
                food_id: burrito[0]!.id,
                amount: 1,
                unit: "each",
            });
        });

        test("quick calories at a local time stay on that local day", async () => {
            await s.post("/log/quick", {
                calories: "200",
                meal_type: "dinner",
                day: "2026-11-01",
                time: "21:00",
            });
            expect((await s.meals())[0]!.logged_at.toISOString()).toBe(
                "2026-11-02T05:00:00.000Z",
            );
        });

        test("water with a local time and with none", async () => {
            expect(
                (
                    await s.post("/log/water", {
                        amount_ml: "250",
                        logged_at: "2026-11-01T21:00",
                    })
                ).status,
            ).toBe(303);
            expect(
                (await s.post("/log/water", { amount_ml: "250" })).status,
            ).toBe(303);
            const rows = await s.sql()`
                select amount_ml::float8 as amount_ml, logged_at from public.water_log
                where user_id = ${s.alice} order by created_at
            `;
            expect(rows.map((r: { amount_ml: number }) => r.amount_ml)).toEqual(
                [250, 250],
            );
            expect(rows[0].logged_at.toISOString()).toBe(
                "2026-11-02T05:00:00.000Z",
            );
        });

        test("no water reopens the search with the reason", async () => {
            const res = await s.post("/log/water", { amount_ml: "0" });
            expect(res.status).toBe(400);
            expect(res.html).toContain(
                "Enter a water amount greater than zero.",
            );
            expect(res.html).toContain("data-sheet-open-on-load");
            expect(res.html).toContain('id="fd-log-search"');
        });

        test("a weight with no time, in lb as log_weight stores it, and at a local time", async () => {
            const weights = async () =>
                (await s.sql()`
                    select weight_g::float8 as weight_g, logged_at from public.weight_log
                    where user_id = ${s.alice} order by created_at
                `) as { weight_g: number; logged_at: Date }[];
            expect(
                (await s.post("/log/weight", { weight: "180", unit: "lb" }))
                    .status,
            ).toBe(303);
            expect(
                (
                    await s.post("/log/weight", {
                        weight: "180",
                        unit: "lb",
                        logged_at: "2026-11-01T08:00",
                    })
                ).status,
            ).toBe(303);
            expect(
                (
                    await s.post("/log/weight", {
                        weight: "75",
                        unit: "kg",
                        logged_at: "2026-11-01T21:00",
                    })
                ).status,
            ).toBe(303);
            const rows = await weights();
            expect(rows).toHaveLength(3);
            expect(rows[1]!.weight_g).toBeCloseTo(81646.6, 0);
            expect(rows[2]!.logged_at.toISOString()).toBe(
                "2026-11-02T05:00:00.000Z",
            );
        });

        test("a refused weight keeps the last weight in the person's unit", async () => {
            await s.sql()`
                insert into public.weight_log (user_id, weight_g, logged_at)
                values (${s.alice}, 83007, now() - interval '1 day')
            `;
            const res = await s.post("/log/weight", {
                weight: "0",
                unit: "kg",
            });
            expect(res.status).toBe(400);
            expect(res.html).toMatch(/Last: 183\.0 lb/);
        });
    });
});

describeDb(
    realApiAvailable,
    "the log sheet's Open Food Facts group",
    (getCtx) => {
        // The copy holds one document per code: a cookie with per-serving figures
        // only (no per-100 g), and a bar with per-100 g figures to log by barcode.
        const offDir = mkdtempSync(join(tmpdir(), "foodable-off-"));
        const product = {
            code: BARCODE,
            product_name: "Choco cookie",
            brands: "OE",
            nutriscore_grade: "e",
            nova_group: 4,
            serving_size: "30 g",
            serving_quantity: 30,
            nutriments: {
                "energy-kcal_serving": 150,
                proteins_serving: 3,
                carbohydrates_serving: 20,
                fat_serving: 6,
            },
        };
        const bar = {
            code: BARCODE_100G,
            product_name: "Oat bar",
            brands: "OE",
            nutriments: {
                "energy-kcal_100g": 500,
                proteins_100g: 10,
                carbohydrates_100g: 66,
                fat_100g: 20,
            },
        };
        writeFileSync(
            join(offDir, "search.json"),
            JSON.stringify({ count: 1, products: [product] }),
        );
        writeFileSync(
            join(offDir, `product-${BARCODE_100G}.json`),
            JSON.stringify({ code: BARCODE_100G, status: 1, product: bar }),
        );
        const web = useRealApi(getCtx, {
            env: {
                FOODABLE_PARITY_RUN: "1",
                FOODABLE_PARITY_OFF_DIR: offDir,
                OFF_USER_AGENT: "Foodable (test@example.invalid)",
            },
        });
        const s = setup(getCtx, web);
        beforeEach(async () => {
            // Each test starts from an emptied database, so the copy is put
            // back here; the api loaded the same products at boot.
            for (const doc of [product, bar]) {
                await getCtx().sql`
                    insert into public.off_products (code, product, last_modified_t)
                    values (${doc.code}, ${JSON.stringify(doc)}::jsonb, 0)
                    on conflict (code) do update set product = excluded.product
                `;
            }
            await getCtx().sql`
                insert into public.off_sync_state (id, region, ready)
                values (1, 'us', true)
                on conflict (id) do update set ready = true, region = excluded.region
            `;
        });
        const off = offSearchCalls();
        process.on("exit", () =>
            rmSync(offDir, { recursive: true, force: true }),
        );

        async function barcodeOn(foodId: string) {
            await s.sql()`
            insert into public.food_barcodes (household_id, barcode, food_id)
            values (${s.householdId}, ${BARCODE}, ${foodId})
        `;
        }

        test("a per-serving hit carries no kcal_per_100g, and opens by barcode", async () => {
            const hit = group(await s.search("cookie"), "off")?.items[0];
            expect(hit?.kcal_per_100g).toBeUndefined();
            expect(hit).toMatchObject({
                barcode: BARCODE,
                open: `/foods/by-barcode/${BARCODE}`,
                loggable: true,
            });
        });

        test("a hit carries the badge the api scored it with, drawn as it came", async () => {
            const hit = group(await s.search("cookie"), "off")?.items[0];
            const asked = (await web.as(
                s.alice,
                "GET",
                "/api/v1/views/log-pages/search/off?q=cookie",
            )) as { hits: { barcode: string; score: number | null }[] };
            const scored = asked.hits.find((h) => h.barcode === BARCODE);
            expect(typeof scored?.score).toBe("number");
            expect(hit?.product_score).toBe(scored?.score);
        });

        test("a barcode the household already saved shows that food, not the hit", async () => {
            const oreos = await s.food("Oreos");
            await barcodeOn(oreos);
            const body = await s.search("cookie");
            expect(group(body, "off")).toBeUndefined();
            expect(group(body, "food")?.items.map((i) => i.food_id)).toContain(
                oreos,
            );
        });

        test("a barcode on an archived food does not hide the hit", async () => {
            const oreos = await s.food("Oreos");
            await barcodeOn(oreos);
            await s.sql()`update public.foods set archived_at = now() where id = ${oreos}::uuid`;
            const body = await s.search("cookie");
            expect(group(body, "off")?.items.map((i) => i.barcode)).toEqual([
                BARCODE,
            ]);
            expect(names(body)).not.toContain("Oreos");
        });

        test("a failed Open Food Facts search still answers the household's foods", async () => {
            off.fail = true;
            const body = await s.search("egg");
            expect(names(body)).toEqual(["Egg", "Eggplant"]);
            expect(group(body, "off")).toBeUndefined();
            expect(off.calls).toBe(1);
        });

        test("five household hits skip Open Food Facts unless asked online; no words never ask", async () => {
            for (const name of [
                "Bean one",
                "Bean two",
                "Bean three",
                "Bean four",
                "Bean five",
            ]) {
                await s.food(name, { calories: 40 });
            }
            expect(group(await s.search("bean"), "off")).toBeUndefined();
            expect(off.calls).toBe(0);
            expect(
                group(await s.search("cookie", "&online=1"), "off"),
            ).toBeDefined();
            expect(off.calls).toBe(1);
            await s.search("");
            expect(off.calls).toBe(1);
        });

        test("logging a barcode files the product as a household food and logs it", async () => {
            const res = await s.post("/log", {
                barcode: BARCODE_100G,
                amount: "100",
                unit: "g",
                meal_type: "snack",
                day: "2026-11-01",
                time: "12:00",
            });
            expect(res.status).toBe(303);
            const [item] = await s.items();
            expect(item?.food_id).toBeTruthy();
            const [filed] = await s.sql()`
            select food_id::text as food_id from public.food_barcodes
            where household_id = ${s.householdId} and barcode = ${BARCODE_100G}
        `;
            expect(filed.food_id).toBe(item!.food_id);
            expect((await s.meals())[0]!.calories).toBe(500);
        });
    },
);

// strict-macros on for the api: its refusals for a quick log come back to the
// sheet by the field they are about.
describeDb(
    realApiAvailable,
    "quick calories with strict-macros on",
    (getCtx) => {
        const web = useRealApi(getCtx, {
            env: { FOODABLE_FLAGS: "strict-macros:all" },
        });
        const s = setup(getCtx, web);

        const ALL_FOUR = {
            calories: "850",
            protein_g: "35",
            carbs_g: "90",
            fat_g: "38",
        };
        const NAME_REFUSAL = "Name what you ate, so it can be saved as a food.";

        /** The quick-calories sheet of a page, up to the end of its dialog. */
        function quickSheet(html: string): string {
            const start = html.indexOf('id="fd-log-quick-cal"');
            expect(start).toBeGreaterThan(-1);
            return html.slice(start, html.indexOf("</dialog>", start));
        }

        const input = (sheet: string, name: string): string =>
            new RegExp(`<input[^>]*name="${name}"[^>]*>`).exec(sheet)?.[0] ??
            "";
        const valueOf = (tag: string): string | null =>
            /value="([^"]*)"/.exec(tag)?.[1] ?? null;

        test("the placeholder name is refused by the Name field, with every typed value, the meal, the day and the time kept", async () => {
            const res = await s.post("/log/quick", {
                ...ALL_FOUR,
                description: "Quick calories",
                meal_type: "dinner",
                day: "2026-11-03",
                time: "19:30",
                submit_key: "quick-1",
            });
            expect(res.status).toBe(400);
            const sheet = quickSheet(res.html);
            // The refusal sits by the Name field, in the field's own error slot,
            // and not as a line at the top of the sheet.
            expect(sheet).toContain(
                `<span class="fd-field__error" id="fd-log-quick-name-error">${NAME_REFUSAL}</span>`,
            );
            expect(sheet).not.toContain("fd-log-error");
            const name = input(sheet, "description");
            expect(name).toContain('aria-invalid="true"');
            expect(name).toContain(
                'aria-describedby="fd-log-quick-name-error"',
            );
            expect(valueOf(name)).toBe("Quick calories");
            expect(valueOf(input(sheet, "calories"))).toBe("850");
            expect(valueOf(input(sheet, "protein_g"))).toBe("35");
            expect(valueOf(input(sheet, "carbs_g"))).toBe("90");
            expect(valueOf(input(sheet, "fat_g"))).toBe("38");
            expect(sheet).toMatch(
                /name="meal_type" value="dinner"[^>]*checked/,
            );
            expect(valueOf(input(sheet, "day"))).toBe("2026-11-03");
            expect(valueOf(input(sheet, "time"))).toBe("19:30");
            expect(valueOf(input(sheet, "submit_key"))).toBe("quick-1");
            expect(await s.meals()).toHaveLength(0);
        });

        test("a Name of spaces only is refused by the Name field as the placeholder is, and nothing is written", async () => {
            for (const blank of ["   ", "\u00a0", "\t"]) {
                const res = await s.post("/log/quick", {
                    ...ALL_FOUR,
                    description: blank,
                    meal_type: "dinner",
                    submit_key: "quick-blank",
                });
                // Not "Enter a food name.": the api read it as the placeholder.
                expect(res.status).toBe(400);
                expect(res.html).not.toContain("Enter a food name.");
                const sheet = quickSheet(res.html);
                expect(sheet).toContain(
                    `<span class="fd-field__error" id="fd-log-quick-name-error">${NAME_REFUSAL}</span>`,
                );
                expect(sheet).not.toContain("fd-log-error");
                const name = input(sheet, "description");
                expect(name).toContain('aria-invalid="true"');
                expect(name).toContain('data-fd-autofocus=""');
                expect(valueOf(name)).toBe("Quick calories");
                expect(valueOf(input(sheet, "calories"))).toBe("850");
            }
            expect(await s.meals()).toHaveLength(0);
        });

        test("a Name with text in it is sent as typed: a food and one meal, spaces around it kept out of the food's name", async () => {
            const res = await s.post("/log/quick", {
                ...ALL_FOUR,
                description: " Burrito ",
                meal_type: "dinner",
                submit_key: "quick-text",
            });
            expect(res.status).toBe(303);
            expect(await s.meals()).toHaveLength(1);
            const foods = (await s.sql()`
                select name from public.foods
                where household_id = ${s.householdId} and name = 'Burrito'
            `) as unknown[];
            expect(foods).toHaveLength(1);
        });

        test("naming it and trying again logs exactly one meal, the refused try having written none", async () => {
            const refused = await s.post("/log/quick", {
                ...ALL_FOUR,
                description: "Quick calories",
                meal_type: "dinner",
                submit_key: "quick-2",
            });
            expect(refused.status).toBe(400);
            expect(await s.meals()).toHaveLength(0);
            // The second try is the reopened sheet's own form: its submit key
            // and the typed numbers are the ones it was drawn with.
            const sheet = quickSheet(refused.html);
            const named = {
                calories: valueOf(input(sheet, "calories"))!,
                protein_g: valueOf(input(sheet, "protein_g"))!,
                carbs_g: valueOf(input(sheet, "carbs_g"))!,
                fat_g: valueOf(input(sheet, "fat_g"))!,
                description: "Burrito",
                meal_type: "dinner",
                submit_key: valueOf(input(sheet, "submit_key"))!,
            };
            expect((await s.post("/log/quick", named)).status).toBe(303);
            const meals = await s.meals();
            expect(meals).toHaveLength(1);
            expect(meals[0]).toMatchObject({
                description: "Burrito",
                calories: 850,
                protein_g: 35,
                carbs_g: 90,
                fat_g: 38,
            });
        });

        test("calories alone is still refused in the api's own words (needs_macros keeps its place), and writes nothing", async () => {
            const res = await s.post("/log/quick", {
                calories: "350",
                description: "Coffee",
                meal_type: "snack",
                submit_key: "quick-3",
            });
            expect(res.status).toBe(400);
            expect(res.html).toContain(
                "This log needs protein, carbs and fat.",
            );
            // Never moved to the Name field, which it is not about.
            expect(res.html).not.toContain("fd-log-quick-name-error");
            expect(await s.meals()).toHaveLength(0);
        });
    },
);
