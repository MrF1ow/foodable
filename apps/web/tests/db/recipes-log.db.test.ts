// Recipes › Log for people, through the web in front of the real api: the Log
// sheet, its form (POST /recipes/:id/log), what a refusal looks like, the cook
// sheet's people rows, and the Logged line's Add to groceries
// (POST /recipes/:id/log/add-missing, over the api's missing-foods routes).
import { beforeEach, describe, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import {
    seedFood,
    seedGroceryStore,
    seedHousehold,
    seedMember,
    seedRecipe,
} from "../support/fixtures.js";
import { useRealApi } from "../support/web-db.js";
import {
    decodeToastFlash,
    readToastCookie,
    TOAST_COOKIE,
} from "../../src/web/components/toast.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

type Res = {
    status: number;
    location: string | null;
    html: string;
    toast: ReturnType<typeof decodeToastFlash> | null;
};

function toastOf(res: Response) {
    const cookie = res.headers
        .getSetCookie()
        .map((h) => h.split(";")[0] ?? "")
        .find((h) => h.startsWith(`${TOAST_COOKIE}=`));
    return cookie ? decodeToastFlash(readToastCookie(cookie) ?? "") : null;
}

/** The markup of one sheet (a `<dialog>`), so a check cannot read another sheet's rows. */
function sheetOf(html: string, id: string): string {
    const at = html.indexOf(`id="${id}"`);
    if (at < 0) throw new Error(`no sheet ${id} in the page`);
    return html.slice(at, html.indexOf("</dialog>", at));
}

/** A day in the household's zone (UTC here: no profile zone is set). */
function dayFromToday(offset: number): string {
    return new Date(Date.now() + offset * 86_400_000)
        .toISOString()
        .slice(0, 10);
}

describeDb(realApiAvailable, "Recipes › Log for people", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let BOB: string;
    let householdId: string;
    let recipeId: string;
    let rice: string;
    const sql = () => getCtx().sql;

    beforeEach(async () => {
        const { truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql()));
        BOB = await seedMember(sql(), householdId, { displayName: "Bob" });
        const flour = await seedFood(sql(), householdId, { name: "Flour" });
        rice = await seedFood(sql(), householdId, { name: "Rice" });
        await sql()`
            update public.foods set default_unit = 'g', calories = 364, protein_g = 10,
                carbs_g = 76, fat_g = 1
            where id in (${flour}::uuid, ${rice}::uuid)
        `;
        ({ id: recipeId } = await seedRecipe(sql(), householdId, ALICE, {
            name: "Pancakes",
            yieldPortions: 2,
            ingredients: [
                { name: "Flour", amount: 100, unit: "g" },
                { name: "Rice", amount: 200, unit: "g" },
            ],
        }));
        // The grocery list needs a store and its Other section to take a line.
        const storeId = await seedGroceryStore(sql(), householdId);
        await sql()`
            insert into public.grocery_sections (
                id, household_id, store_id, name, sort_order, hidden, is_other
            )
            values (
                ${crypto.randomUUID()}, ${householdId}, ${storeId},
                ${"Other"}, ${0}, ${false}, ${true}
            )
        `;
        // Flour is in the fridge; the rice is not.
        const pantry = await web.as(
            ALICE,
            "POST",
            "/api/v1/kitchen/fridge-locations",
            { name: "Pantry" },
        );
        await web.as(ALICE, "POST", "/api/v1/kitchen/fridge-items", {
            kind: "food",
            food_id: flour,
            amount: 500,
            unit: "g",
            location_id: pantry.id,
        });
    });

    async function get(path: string, who = ALICE): Promise<Res> {
        const res = await app.request(`http://x${path}`, {
            headers: { cookie: await web.cookieOf(who) },
        });
        return {
            status: res.status,
            location: res.headers.get("location"),
            html: await res.text(),
            toast: toastOf(res),
        };
    }

    async function post(
        path: string,
        fields: [string, string][],
        who = ALICE,
    ): Promise<Res> {
        const res = await app.request(`http://x${path}`, {
            method: "POST",
            headers: {
                cookie: await web.cookieOf(who),
                "content-type": "application/x-www-form-urlencoded",
            },
            body: new URLSearchParams(fields).toString(),
        });
        return {
            status: res.status,
            location: res.headers.get("location"),
            html: await res.text(),
            toast: toastOf(res),
        };
    }

    /** What the Log sheet posts for these days and people. */
    function logForm(
        date: string,
        people: [string, string][],
        extra: [string, string][] = [],
    ): [string, string][] {
        return [
            ["date", date],
            ["meal_type", "dinner"],
            ...people.flatMap(([id, portions]): [string, string][] => [
                ["person", id],
                [`portions_${id}`, portions],
            ]),
            ...extra,
        ];
    }

    async function mealsOf(userId: string) {
        return (await sql()`
            select to_char(m.logged_at at time zone 'UTC', 'YYYY-MM-DD') as day,
                m.meal_type, m.idempotency_key, m.log_batch_id::text as batch,
                i.recipe_id::text as recipe_id, i.portions::float8 as portions
            from public.meals m join public.meal_items i on i.meal_id = m.id
            where m.user_id = ${userId}
            order by m.logged_at
        `) as {
            day: string;
            meal_type: string;
            idempotency_key: string;
            batch: string | null;
            recipe_id: string;
            portions: number;
        }[];
    }

    const groceryFoods = async () =>
        (
            await sql()`select food_id::text as id from public.grocery_lines order by food_id`
        ).map((r: { id: string }) => r.id);

    describe("the Log sheet", () => {
        test("the recipe page has a Log button and a sheet with Day, Through, Meal and a row per person", async () => {
            const page = await get(`/recipes/${recipeId}`);
            expect(page.status).toBe(200);
            expect(page.html).toContain('id="fd-recipe-log-sheet"');
            expect(page.html).toContain(`action="/recipes/${recipeId}/log"`);
            expect(page.html).toContain('name="date"');
            expect(page.html).toContain('name="through"');
            expect(page.html).toContain('name="meal_type"');
            for (const id of [ALICE, BOB]) {
                expect(page.html).toMatch(
                    new RegExp(`name="person" value="${id}"[^>]*checked`),
                );
                expect(page.html).toContain(`name="portions_${id}"`);
            }
            expect(page.html).toContain('commandfor="fd-recipe-log-sheet"');
        });

        test("?log=1 opens it", async () => {
            const page = await get(`/recipes/${recipeId}?log=1`);
            expect(page.html).toContain("data-sheet-open-on-load");
        });
    });

    describe("Log", () => {
        const people = (): [string, string][] => [
            [ALICE, "1"],
            [BOB, "2"],
        ];

        test("writes each ticked person their own meal on that day and goes back to the page with the days", async () => {
            const tomorrow = dayFromToday(1);
            const res = await post(
                `/recipes/${recipeId}/log`,
                logForm(tomorrow, people(), [["submit_key", "k1"]]),
            );
            expect(res.status).toBe(303);
            // The log's key goes beside the days: the page asks the api for
            // the meals just logged by it.
            expect(res.location).toBe(
                `/recipes/${recipeId}?logged=${tomorrow}&log_key=k1`,
            );
            expect(res.toast).toBeNull();
            const [alice, ...aliceMore] = await mealsOf(ALICE);
            const [bob, ...bobMore] = await mealsOf(BOB);
            expect([aliceMore, bobMore]).toEqual([[], []]);
            expect(alice).toMatchObject({
                day: tomorrow,
                meal_type: "dinner",
                recipe_id: recipeId,
                portions: 1,
                batch: null,
            });
            expect(bob).toMatchObject({
                day: tomorrow,
                recipe_id: recipeId,
                portions: 2,
            });
            expect(alice!.idempotency_key).toBe(`k1:${ALICE}:${tomorrow}`);
        });

        test("a double submit writes once", async () => {
            const tomorrow = dayFromToday(1);
            const form = logForm(tomorrow, people(), [["submit_key", "k2"]]);
            const first = await post(`/recipes/${recipeId}/log`, form);
            const second = await post(`/recipes/${recipeId}/log`, form);
            expect([first.status, second.status]).toEqual([303, 303]);
            expect(await mealsOf(ALICE)).toHaveLength(1);
            expect(await mealsOf(BOB)).toHaveLength(1);
        });

        test("a range writes a meal a day for each person, in one batch", async () => {
            const res = await post(
                `/recipes/${recipeId}/log`,
                logForm(dayFromToday(1), people(), [
                    ["through", dayFromToday(3)],
                    ["submit_key", "k3"],
                ]),
            );
            expect(res.status).toBe(303);
            expect(res.location).toBe(
                `/recipes/${recipeId}?logged=${dayFromToday(1)}&logged_through=${dayFromToday(3)}&log_key=k3`,
            );
            const mine = await mealsOf(ALICE);
            expect(mine.map((m) => m.day)).toEqual([
                dayFromToday(1),
                dayFromToday(2),
                dayFromToday(3),
            ]);
            expect(new Set(mine.map((m) => m.batch)).size).toBe(1);
            expect(mine[0]!.batch).not.toBeNull();
            expect(await mealsOf(BOB)).toHaveLength(3);
        });

        test("one ticked person is the only one logged", async () => {
            const res = await post(
                `/recipes/${recipeId}/log`,
                logForm(dayFromToday(1), [[BOB, "1.5"]]),
            );
            expect(res.status).toBe(303);
            expect(await mealsOf(ALICE)).toEqual([]);
            expect((await mealsOf(BOB))[0]).toMatchObject({ portions: 1.5 });
        });

        test("a refusal re-renders the page in place with the sheet open and the api's words, and writes nothing", async () => {
            const cases: { name: string; fields: [string, string][] }[] = [
                {
                    name: "no day",
                    fields: logForm("", people()),
                },
                {
                    name: "through before the day",
                    fields: logForm(dayFromToday(3), people(), [
                        ["through", dayFromToday(1)],
                    ]),
                },
                {
                    name: "no one ticked",
                    fields: logForm(dayFromToday(1), []),
                },
                {
                    name: "a person with 0 portions",
                    fields: logForm(dayFromToday(1), [[ALICE, "0"]]),
                },
                {
                    name: "junk in a portions box",
                    fields: logForm(dayFromToday(1), [[ALICE, "abc"]]),
                },
                {
                    name: "a portions box left blank",
                    fields: logForm(dayFromToday(1), [[ALICE, ""]]),
                },
                {
                    name: "someone outside the household",
                    fields: logForm(dayFromToday(1), [
                        [crypto.randomUUID(), "1"],
                    ]),
                },
            ];
            for (const { name, fields } of cases) {
                const res = await post(`/recipes/${recipeId}/log`, fields);
                expect(res.status, name).toBeGreaterThanOrEqual(400);
                expect(res.status, name).toBeLessThan(500);
                // In place: the page again, the Log sheet open with the api's words.
                const sheet = sheetOf(res.html, "fd-recipe-log-sheet");
                expect(sheet, name).toContain("data-sheet-open-on-load");
                expect(sheet, name).toContain('role="alert"');
            }
            expect(await mealsOf(ALICE)).toEqual([]);
            expect(await mealsOf(BOB)).toEqual([]);
        });

        test("what the person typed stays in the sheet after a refusal", async () => {
            const res = await post(
                `/recipes/${recipeId}/log`,
                logForm(
                    dayFromToday(3),
                    [[BOB, "2.5"]],
                    [["through", dayFromToday(1)]],
                ),
            );
            expect(res.status).toBeGreaterThanOrEqual(400);
            const sheet = sheetOf(res.html, "fd-recipe-log-sheet");
            expect(sheet).toContain(`value="${dayFromToday(3)}"`);
            expect(sheet).toContain('value="2.5"');
            expect(sheet).toMatch(
                new RegExp(`name="person" value="${BOB}"[^>]*checked`),
            );
            expect(sheet).not.toMatch(
                new RegExp(`name="person" value="${ALICE}"[^>]*checked`),
            );
        });

        test("a recipe that is not there is not found", async () => {
            const res = await post(
                `/recipes/${crypto.randomUUID()}/log`,
                logForm(dayFromToday(1), people()),
            );
            expect([404, 400]).toContain(res.status);
            expect(await mealsOf(ALICE)).toEqual([]);
        });

        test("the old week-plan routes answer 404 and write nothing, and ?plan_date= is ignored", async () => {
            const planId = crypto.randomUUID();
            const day = dayFromToday(1);
            for (const path of [
                `/recipes/${recipeId}/plan`,
                `/recipes/plan/${planId}/move`,
                `/recipes/plan/${planId}/remove`,
                `/recipes/plan/${planId}/add-missing`,
            ]) {
                const res = await post(path, [["date", day]]);
                expect([path, res.status]).toEqual([path, 404]);
            }
            expect((await get(`/recipes/${recipeId}/plan`)).status).toBe(404);
            expect(await mealsOf(ALICE)).toEqual([]);
            const page = await get(`/recipes/${recipeId}?plan_date=${day}`);
            expect(page.status).toBe(200);
            expect(page.html).not.toContain("fd-plan");
            // The Log door beside them still works: the 404s are the plan's absence.
            const logged = await post(
                `/recipes/${recipeId}/log`,
                logForm(day, people()),
            );
            expect(logged.status).toBe(303);
            expect(await mealsOf(ALICE)).toHaveLength(1);
        });

        test("a member logs for the household too: the recipe log is its own door", async () => {
            const res = await post(
                `/recipes/${recipeId}/log`,
                logForm(dayFromToday(1), people()),
                BOB,
            );
            expect(res.status).toBe(303);
            expect(await mealsOf(ALICE)).toHaveLength(1);
            expect(await mealsOf(BOB)).toHaveLength(1);
        });
    });

    describe("Logged · Add to groceries", () => {
        const logTomorrow = () =>
            post(
                `/recipes/${recipeId}/log`,
                logForm(dayFromToday(1), [
                    [ALICE, "1"],
                    [BOB, "2"],
                ]),
            );

        test("the page names the days and how many foods they lack, with the button", async () => {
            const tomorrow = dayFromToday(1);
            expect((await logTomorrow()).status).toBe(303);
            const page = await get(`/recipes/${recipeId}?logged=${tomorrow}`);
            expect(page.status).toBe(200);
            expect(page.html).toContain("Logged ·");
            // The rice is not in the fridge: one food is missing, the flour is covered.
            expect(page.html).toContain("1 missing");
            expect(page.html).toContain("Add to groceries");
            const sheet = sheetOf(page.html, "fd-recipe-grocery-sheet");
            expect(sheet).toContain(
                `action="/recipes/${recipeId}/log/add-missing"`,
            );
            // Every ingredient has a row; the missing one starts ticked.
            expect(sheet).toContain("Flour");
            expect(sheet).toContain("Rice");
            expect(sheet).toMatch(
                /<input[^>]*name="pick"[^>]*checked[^>]*>(?:(?!<\/li>)[\s\S])*Rice/,
            );
            // The hidden form of foods is gone.
            expect(page.html).not.toContain("food_ids[]");
        });

        test("with nothing missing the line says so, and the button stays", async () => {
            await sql()`delete from public.recipe_ingredients where food_id = ${rice}::uuid`;
            const tomorrow = dayFromToday(1);
            expect((await logTomorrow()).status).toBe(303);
            const page = await get(`/recipes/${recipeId}?logged=${tomorrow}`);
            expect(page.html).toContain("Logged ·");
            expect(page.html).toContain("Nothing missing");
            expect(page.html).toContain("Add to groceries");
            expect(page.html).toContain("fd-recipe-grocery-sheet");
        });

        test("a day that is not a date shows no Logged line", async () => {
            const page = await get(`/recipes/${recipeId}?logged=soon`);
            expect(page.status).toBe(200);
            expect(page.html).not.toContain("Logged ·");
        });

        test("an old page's Add (no key) puts what the logged days lack on the list, once", async () => {
            const tomorrow = dayFromToday(1);
            await logTomorrow();
            const form: [string, string][] = [
                ["from", tomorrow],
                ["to", tomorrow],
                ["food_ids[]", rice],
            ];
            const first = await post(
                `/recipes/${recipeId}/log/add-missing`,
                form,
            );
            expect(first.status).toBe(303);
            expect(first.location).toBe(`/recipes/${recipeId}`);
            expect(await groceryFoods()).toEqual([rice]);
            const second = await post(
                `/recipes/${recipeId}/log/add-missing`,
                form,
            );
            expect(second.status).toBe(303);
            // The food is on the list now: the answer says so and adds no line.
            expect(second.toast?.key).toBe("fridge.item.already-on-grocery");
            expect(await groceryFoods()).toEqual([rice]);
        });

        test("a food the logged days do not lack is not added", async () => {
            const tomorrow = dayFromToday(1);
            await logTomorrow();
            const flour = (
                await sql()`select id::text as id from public.foods where name = 'Flour'`
            )[0]!.id as string;
            const res = await post(`/recipes/${recipeId}/log/add-missing`, [
                ["from", tomorrow],
                ["to", tomorrow],
                ["food_ids[]", flour],
            ]);
            expect(res.status).toBe(303);
            expect(await groceryFoods()).toEqual([]);
        });

        test("a bad range is answered with the api's words in a toast", async () => {
            const res = await post(`/recipes/${recipeId}/log/add-missing`, [
                ["from", "soon"],
                ["to", "later"],
                ["food_ids[]", rice],
            ]);
            expect(res.status).toBe(303);
            expect(res.toast?.key).toBe("missing.notice");
            expect(await groceryFoods()).toEqual([]);
        });
    });

    describe("the cook sheet's people", () => {
        const cookSheet = async (query = "") =>
            (await get(`/recipes/${recipeId}?cook=1${query}`)).html;
        /** Whether the chip for a member is on, and whether the form would post them. */
        const chip = (html: string, id: string) => ({
            on: new RegExp(`aria-pressed="true" data-value="${id}"`).test(html),
            posts: new RegExp(
                `name="person" value="${id}" data-fd-cook-person>`,
            ).test(html),
        });

        /** What a browser would post from the cook sheet, with the button pressed. */
        const sheet = (html: string, logMeals: string) => {
            const form = html.match(
                /<form\b[^>]*\bid="fd-recipe-cook-form"[^>]*>[\s\S]*?<\/form>/,
            )![0];
            const params = new URLSearchParams();
            for (const m of form.matchAll(/<input\b([^>]*)>/gi)) {
                const attrs = m[1] ?? "";
                const name = /name="([^"]+)"/.exec(attrs)?.[1];
                if (!name) continue;
                // A browser posts no disabled control (a chip that is off).
                if (/\bdisabled\b/.test(attrs)) continue;
                const type = /type="([^"]+)"/.exec(attrs)?.[1] ?? "text";
                if (
                    (type === "checkbox" || type === "radio") &&
                    !/\bchecked\b/.test(attrs)
                )
                    continue;
                params.append(name, /value="([^"]*)"/.exec(attrs)?.[1] ?? "on");
            }
            params.set("log_meals", logMeals);
            return [...params.entries()];
        };

        test("a chip per member, on, and the servings start at what they hold", async () => {
            const html = sheetOf(await cookSheet(), "fd-recipe-cook-sheet");
            for (const id of [ALICE, BOB]) {
                expect(chip(html, id)).toEqual({ on: true, posts: true });
            }
            expect(html).toContain("Ate it logs a portion for");
            expect(html).not.toContain('name="meal_type"');
            expect(html).toContain(">Ate it</span>");
            expect(html).toContain(">Cooked it</span>");
            expect(html).toMatch(/name="servings"[^>]*value="2"/);
        });

        test("a person who already has the recipe today starts off", async () => {
            expect(
                (
                    await post(
                        `/recipes/${recipeId}/log`,
                        logForm(dayFromToday(0), [[ALICE, "1"]]),
                    )
                ).status,
            ).toBe(303);
            const html = sheetOf(await cookSheet(), "fd-recipe-cook-sheet");
            expect(chip(html, ALICE)).toEqual({ on: false, posts: false });
            expect(html).toContain(
                `name="person" value="${ALICE}" data-fd-cook-person disabled>`,
            );
            expect(chip(html, BOB)).toEqual({ on: true, posts: true });
        });

        test("from Today's Cooked it the sheet only cooks, and says who that meal was logged for", async () => {
            const today = dayFromToday(0);
            expect(
                (
                    await post(
                        `/recipes/${recipeId}/log`,
                        logForm(today, [[BOB, "1.5"]]),
                    )
                ).status,
            ).toBe(303);
            const html = sheetOf(
                await cookSheet(`&meal_date=${today}&meal_type=dinner&log=0`),
                "fd-recipe-cook-sheet",
            );
            expect(html).toContain(">Cooked it</span>");
            expect(html).not.toContain(">Ate it</span>");
            expect(html).toContain("Dinner today · Bob · only takes stock");
            expect(html).toContain("Already logged at Dinner for");
            // Nobody is posted: the chips only say who the meal was logged for.
            expect(html).not.toContain('name="person"');
            expect(html).toMatch(
                new RegExp(
                    `fd-pill-chip--on" data-value="${BOB}"><span class="fd-pill-chip__label">Bob`,
                ),
            );
            expect(html).not.toMatch(
                new RegExp(`fd-pill-chip--on" data-value="${ALICE}"`),
            );
            // The servings start at what that meal holds.
            expect(html).toMatch(/name="servings"[^>]*value="1.5"/);
        });

        /** The meal each ledger row of a cook names (`null`: none), distinct. */
        const cookedFor = async (): Promise<(string | null)[]> =>
            (
                await sql()`
                    select distinct meal_id::text as meal_id
                    from public.stock_movements where reason = 'cook'
                `
            ).map((r: { meal_id: string | null }) => r.meal_id);

        test("Today's Cooked it carries its meal's id through the sheet, and the cook is made for that meal", async () => {
            const tomorrow = dayFromToday(1);
            expect(
                (
                    await post(
                        `/recipes/${recipeId}/log`,
                        logForm(tomorrow, [[BOB, "1"]]),
                    )
                ).status,
            ).toBe(303);
            const mealId = (
                await sql()`select id::text as id from public.meals where user_id = ${BOB}`
            )[0]!.id as string;
            const page = await cookSheet(
                `&meal_date=${tomorrow}&meal_type=dinner&log=0&meal_id=${mealId}`,
            );
            const posted = sheet(page, "0");
            expect(posted).toContainEqual(["meal_id", mealId]);
            const cooked = await post(
                `/recipes/${recipeId}/cook/confirm`,
                posted,
            );
            expect(cooked.status).toBe(303);
            expect(await cookedFor()).toEqual([mealId]);
        });

        test("a refused Cooked it from Today opens the sheet again still holding that meal", async () => {
            const tomorrow = dayFromToday(1);
            await post(
                `/recipes/${recipeId}/log`,
                logForm(tomorrow, [[BOB, "1"]]),
            );
            const mealId = (
                await sql()`select id::text as id from public.meals where user_id = ${BOB}`
            )[0]!.id as string;
            const page = await cookSheet(
                `&meal_date=${tomorrow}&meal_type=dinner&log=0&meal_id=${mealId}`,
            );
            const refused = await post(
                `/recipes/${recipeId}/cook/confirm`,
                sheet(page, "0").map(([k, v]) =>
                    k === "servings" ? [k, "0"] : [k, v],
                ),
            );
            expect(refused.status).toBe(400);
            expect(refused.html).toContain(`name="meal_id" value="${mealId}"`);
            expect(await cookedFor()).toEqual([]);
        });

        test("a meal id that is not an id, or that rides with Ate it, is not sent to the api", async () => {
            const posted = sheet(await cookSheet(), "0");
            const garbled = await post(`/recipes/${recipeId}/cook/confirm`, [
                ...posted,
                ["meal_id", "not-a-meal"],
            ]);
            expect(garbled.status).toBe(303);
            expect(await cookedFor()).toEqual([null]);
            const ate = await post(`/recipes/${recipeId}/cook/confirm`, [
                ...sheet(await cookSheet(), "1"),
                ["meal_id", "8f14e45f-ceea-467a-9575-1f5d1a1c8c10"],
            ]);
            expect(ate.status).toBe(303);
            const [logged] = await mealsOf(ALICE);
            expect(logged).toMatchObject({ recipe_id: recipeId });
            // Ate it's cook rows name no meal, the stray id included.
            expect((await cookedFor()).filter((id) => id !== null)).toEqual([]);
        });

        test("Ate it logs the ticked people at their own portions; Cooked it logs none", async () => {
            const cooked = await post(
                `/recipes/${recipeId}/cook/confirm`,
                sheet(await cookSheet(), "0"),
            );
            expect(cooked.status).toBe(303);
            expect(await mealsOf(ALICE)).toEqual([]);
            expect(await mealsOf(BOB)).toEqual([]);
            const body = sheet(await cookSheet(), "1")
                .filter(([k]) => k !== `portions_${BOB}`)
                .concat([[`portions_${BOB}`, "2"]]);
            const ate = await post(`/recipes/${recipeId}/cook/confirm`, body);
            expect(ate.status).toBe(303);
            const [alice] = await mealsOf(ALICE);
            const [bob] = await mealsOf(BOB);
            expect(alice).toMatchObject({ recipe_id: recipeId, portions: 1 });
            expect(bob).toMatchObject({ recipe_id: recipeId, portions: 2 });
        });

        test("Ate it logs only the people whose chip is on", async () => {
            expect(
                (
                    await post(
                        `/recipes/${recipeId}/log`,
                        logForm(dayFromToday(0), [[ALICE, "1"]]),
                    )
                ).status,
            ).toBe(303);
            const before = (await mealsOf(ALICE)).length;
            const ate = await post(
                `/recipes/${recipeId}/cook/confirm`,
                sheet(await cookSheet(), "1"),
            );
            expect(ate.status).toBe(303);
            // Alice starts off, so the form does not post her; Bob is logged.
            expect(await mealsOf(ALICE)).toHaveLength(before);
            expect(await mealsOf(BOB)).toHaveLength(1);
        });

        test("a cook sheet loaded before the people rows still logs its one serving for the cook", async () => {
            const old = await post(`/recipes/${recipeId}/cook/confirm`, [
                ["servings", "2"],
                ["log_serving", "1"],
                ["meal_type", "dinner"],
            ]);
            expect(old.status).toBe(303);
            const [alice] = await mealsOf(ALICE);
            expect(alice).toMatchObject({ recipe_id: recipeId, portions: 1 });
            expect(await mealsOf(ALICE)).toHaveLength(1);
            expect(await mealsOf(BOB)).toEqual([]);
            // Without it, and with Cooked it's own field, nothing is logged.
            const plain = await post(`/recipes/${recipeId}/cook/confirm`, [
                ["servings", "2"],
                ["log_meals", "0"],
                ["log_serving", "1"],
            ]);
            expect(plain.status).toBe(303);
            expect(await mealsOf(ALICE)).toHaveLength(1);
        });
    });
});
