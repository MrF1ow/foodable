// Today, Log, Trends, the notices and notifications forms and the export, with
// the web in front of the real api, on this test's database. Each
// rewired POST and JSON route gets a success and a refusal, asserting the
// status, the redirect, the words the person sees and the rows written, as
// d3bb0311 (the TS app) answered. These replace the TS-backed log.db,
// log-relog.db, today-again(.db) and today-meals(.db) tests: every assertion
// of theirs that still applies to what a person sees is kept here.
import {
    afterAll,
    beforeAll,
    beforeEach,
    describe,
    expect,
    test,
} from "bun:test";
import { SQL } from "bun";
import { dateInTz } from "../../src/view/lib/tz.js";
import {
    decodeToastFlash,
    TOAST_COOKIE,
} from "../../src/web/components/toast.js";
import { describeDb, realApiAvailable } from "../support/db.js";
import { seedHousehold, seedMember } from "../support/fixtures.js";
import { ledgerMismatches } from "../support/ledger.js";
import { startRealApi, type RealApi } from "../support/real-api.js";

process.env.OAUTH_CLIENT_ID ||= "test-client";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";
process.env.SESSION_SECRET ||= "test-session-secret-0123456789abcdef";

const { app } = await import("../../src/index.js");

const FORM = { "content-type": "application/x-www-form-urlencoded" };

type Answer = {
    status: number;
    location: string | null;
    cookies: string[];
    html: string;
};

async function answer(res: Response): Promise<Answer> {
    return {
        status: res.status,
        location: res.headers.get("location"),
        cookies: res.headers.getSetCookie(),
        html: await res.text(),
    };
}

function toastKey(res: Answer): string | null {
    const line = res.cookies.find((c) => c.startsWith(`${TOAST_COOKIE}=`));
    if (!line) return null;
    const encoded = line.split(";")[0]!.split("=")[1]!;
    return decodeToastFlash(decodeURIComponent(encoded))?.key ?? null;
}

type MealRow = {
    id: string;
    meal_type: string | null;
    description: string;
    calories: number | null;
    protein_g: number | null;
    carbs_g: number | null;
    fat_g: number | null;
    fiber_g: number | null;
    servings: number | null;
    logged_at: string;
    idempotency_key: string | null;
    items: {
        id: string;
        food_id: string | null;
        recipe_id: string | null;
        label: string;
        amount: number | null;
        unit: string | null;
        portions: number | null;
        calories: number | null;
        fat_g: number | null;
    }[];
};

describeDb(
    realApiAvailable,
    "Today, Log and notices against the real api",
    (getCtx) => {
        let api: RealApi;
        let owner: string;
        let member: string;
        let householdId: string;
        const cookies = new Map<string, string>();

        beforeAll(async () => {
            api = await startRealApi({
                databaseUrl: getCtx().pg.url,
            });
        }, 120_000);

        afterAll(async () => {
            await api?.stop();
        });

        beforeEach(async () => {
            const { sql, truncateAll } = getCtx();
            await truncateAll();
            ({ userId: owner, householdId } = await seedHousehold(sql));
            member = await seedMember(sql, householdId, { displayName: "Bob" });
            cookies.clear();
        });

        async function cookieOf(userId: string): Promise<string> {
            let cookie = cookies.get(userId);
            if (!cookie) {
                cookie = await api.signIn(userId);
                cookies.set(userId, cookie);
            }
            return cookie;
        }

        async function get(
            userId: string | null,
            path: string,
        ): Promise<Answer> {
            return answer(
                await app.request(`http://x${path}`, {
                    headers: userId ? { cookie: await cookieOf(userId) } : {},
                }),
            );
        }

        async function post(
            userId: string | null,
            path: string,
            form: Record<string, string> | [string, string][] = {},
        ): Promise<Answer> {
            return answer(
                await app.request(`http://x${path}`, {
                    method: "POST",
                    headers: {
                        ...FORM,
                        ...(userId ? { cookie: await cookieOf(userId) } : {}),
                    },
                    body: new URLSearchParams(form).toString(),
                }),
            );
        }

        async function setTimezone(userId: string, tz: string): Promise<void> {
            await getCtx().sql`
            insert into public.profiles (user_id, timezone) values (${userId}, ${tz})
            on conflict (user_id) do update set timezone = excluded.timezone
        `;
        }

        async function seedFood(opts: {
            name: string;
            calories: number | null;
            protein_g?: number | null;
            grams_per_each?: number;
            default_unit?: string;
            generic_food_id?: string;
        }): Promise<string> {
            const id = crypto.randomUUID();
            const { sql } = getCtx();
            await sql`
            insert into public.foods (
                id, household_id, kind, name, normalized_name, default_unit,
                grams_per_each, calories, protein_g, generic_food_id, allergens
            )
            values (
                ${id}, ${householdId}, ${"food"}, ${opts.name},
                ${opts.name.toLowerCase()}, ${opts.default_unit ?? "each"},
                ${opts.grams_per_each ?? 50}, ${opts.calories},
                ${opts.protein_g ?? null}, ${opts.generic_food_id ?? null},
                ${sql.array([], "text")}
            )
        `;
            return id;
        }

        /** Half & Half as OFF hands it over: per 100 ml, no density, default unit grams. */
        async function seedPerMlFood(): Promise<string> {
            const { sql } = getCtx();
            const id = crypto.randomUUID();
            await sql`
            insert into public.foods (
                id, household_id, kind, name, normalized_name, default_unit,
                nutrition_basis, calories, fat_g, allergens
            )
            values (
                ${id}, ${householdId}, ${"food"}, ${"Half & Half"},
                ${"half & half"}, ${"g"}, ${"100ml"}, ${130}, ${11},
                ${sql.array([], "text")}
            )
        `;
            return id;
        }

        /** A meal logged through the api (the agent's `log_meal`, the log sheet's write). */
        async function logMeal(
            userId: string,
            body: Record<string, unknown>,
        ): Promise<{ status: number; meal: MealRow }> {
            const res = await api.call(
                await cookieOf(userId),
                "POST",
                "/api/v1/nutrition/meals",
                body,
            );
            if (res.status !== 201 && res.status !== 200) {
                throw new Error(
                    `log failed ${res.status}: ${JSON.stringify(res.json)}`,
                );
            }
            return { status: res.status, meal: res.json.meal as MealRow };
        }

        /** A meal row written as an older sheet did (snapshot items given as is). */
        async function insertMealRow(
            userId: string,
            meal: {
                meal_type: string | null;
                logged_at: string;
                description: string;
                calories?: number | null;
                protein_g?: number | null;
                fat_g?: number | null;
                items?: {
                    food_id?: string | null;
                    recipe_id?: string | null;
                    label: string;
                    amount?: number | null;
                    unit?: string | null;
                    grams?: number | null;
                    portions?: number | null;
                    calories?: number | null;
                    fat_g?: number | null;
                }[];
            },
        ): Promise<string> {
            const { sql } = getCtx();
            const id = crypto.randomUUID();
            await sql`
            insert into public.meals (
                id, user_id, logged_at, meal_type, description, calories,
                protein_g, fat_g, idempotency_key
            )
            values (
                ${id}, ${userId}, ${meal.logged_at}::timestamptz,
                ${meal.meal_type}, ${meal.description}, ${meal.calories ?? null},
                ${meal.protein_g ?? null}, ${meal.fat_g ?? null}, ${`auto:${id}`}
            )
        `;
            let order = 0;
            for (const item of meal.items ?? []) {
                await sql`
                insert into public.meal_items (
                    meal_id, user_id, household_id, food_id, recipe_id, label,
                    amount, unit, grams, portions, calories, fat_g, sort_order
                )
                values (
                    ${id}, ${userId}, ${householdId}, ${item.food_id ?? null},
                    ${item.recipe_id ?? null}, ${item.label}, ${item.amount ?? null},
                    ${item.unit ?? null}, ${item.grams ?? null},
                    ${item.portions ?? null}, ${item.calories ?? null},
                    ${item.fat_g ?? null}, ${order++}
                )
            `;
            }
            return id;
        }

        async function mealOf(
            userId: string,
            id: string,
        ): Promise<MealRow | null> {
            const res = await api.call(
                await cookieOf(userId),
                "GET",
                `/api/v1/nutrition/meals/${id}`,
            );
            return res.status === 200 ? (res.json as MealRow) : null;
        }

        async function mealsOf(
            userId: string,
        ): Promise<{ id: string; logged_at: string }[]> {
            return (await getCtx().sql`
            select id::text as id, logged_at::text as logged_at
            from public.meals where user_id = ${userId}
            order by logged_at desc, id
        `) as { id: string; logged_at: string }[];
        }

        async function mealCount(userId: string): Promise<number> {
            const [row] = await getCtx().sql`
            select count(*)::int as n from public.meals where user_id = ${userId}
        `;
            return row.n as number;
        }

        async function verifiedRecipe(
            name: string,
            ingredients: { food_id: string; amount: number; unit: string }[],
            yieldPortions = 2,
        ): Promise<{ id: string; ingredientIds: string[] }> {
            const cookie = await cookieOf(owner);
            const made = await api.call(
                cookie,
                "POST",
                "/api/v1/recipes/recipes",
                {
                    name,
                    yield_portions: yieldPortions,
                },
            );
            expect(made.status).toBe(201);
            const id = made.json.id as string;
            const ingredientIds: string[] = [];
            for (const ing of ingredients) {
                const added = await api.call(
                    cookie,
                    "POST",
                    `/api/v1/recipes/recipes/${id}/ingredients`,
                    ing,
                );
                expect(added.status).toBeLessThan(300);
                const [row] = await getCtx().sql`
                select id::text as id from public.recipe_ingredients
                where recipe_id = ${id} order by created_at desc limit 1
            `;
                ingredientIds.push(row.id as string);
            }
            return { id, ingredientIds };
        }

        // ---- Log sheet ---------------------------------------------------------

        describe("Log › a food or recipe", () => {
            test("a food logs its items and goes back where it came from", async () => {
                const eggs = await seedFood({
                    name: "Egg",
                    calories: 160,
                    protein_g: 12,
                });
                const res = await post(member, "/log", {
                    food_id: eggs,
                    amount: "2",
                    unit: "each",
                    meal_type: "breakfast",
                    display_name: "Egg",
                    return_to: "/?date=2026-03-01",
                });
                expect(res.status).toBe(303);
                expect(res.location).toBe("/?date=2026-03-01");
                expect(toastKey(res)).toBeNull();
                const id = (await mealsOf(member))[0]!.id;
                const meal = (await mealOf(member, id!))!;
                expect(meal.meal_type).toBe("breakfast");
                expect(meal.items).toHaveLength(1);
                expect(meal.items[0]!.amount).toBe(2);
                expect(meal.items[0]!.unit).toBe("each");
                // 2 × 50 g at 160 kcal per 100 g.
                expect(meal.calories).toBe(160);
            });

            test("a unit the food cannot take is refused in the reopened sheet and writes nothing", async () => {
                const eggs = await seedFood({ name: "Egg", calories: 160 });
                const res = await post(member, "/log", {
                    food_id: eggs,
                    amount: "2",
                    unit: "cup",
                    meal_type: "breakfast",
                    display_name: "Egg",
                    return_to: "/",
                });
                expect(res.status).toBe(400);
                expect(res.html).toContain(
                    "Unit “cup” is not available for this food.",
                );
                expect(await mealCount(member)).toBe(0);
            });

            test("a draft (an unsaved import) is not a search result, and logging it is refused", async () => {
                const { sql } = getCtx();
                const draft = crypto.randomUUID();
                await sql`
                insert into public.recipes (id, household_id, creator_id, name, yield_portions, verification)
                values (${draft}, ${householdId}, ${owner}, ${"Zorbo stew"}, ${2}, ${"unverified"})
            `;
                const search = await get(owner, "/api/log/search?q=zorbo");
                expect(search.status).toBe(200);
                const groups = JSON.parse(search.html).groups as {
                    kind: string;
                    items: unknown[];
                }[];
                expect(
                    groups.find((g) => g.kind === "recipe")?.items ?? [],
                ).toHaveLength(0);
                const res = await post(owner, "/log", {
                    recipe_id: draft,
                    amount: "1",
                    unit: "portion",
                    meal_type: "dinner",
                    display_name: "Zorbo stew",
                    return_to: "/",
                });
                expect(res.status).toBe(400);
                expect(await mealCount(owner)).toBe(0);
            });

            test("a verified recipe is a loggable search result", async () => {
                const oats = await seedFood({
                    name: "Oats",
                    calories: 380,
                    default_unit: "g",
                });
                await verifiedRecipe("Zorbo soup", [
                    { food_id: oats, amount: 100, unit: "g" },
                ]);
                const search = await get(owner, "/api/log/search?q=zorbo");
                const groups = JSON.parse(search.html).groups as {
                    kind: string;
                    items: { name: string; loggable: boolean }[];
                }[];
                const rows =
                    groups.find((g) => g.kind === "recipe")?.items ?? [];
                expect(rows).toHaveLength(1);
                expect(rows[0]!.loggable).toBe(true);
            });

            test("a recipe logs the household's base recipe, for the owner and for a member with a version of their own", async () => {
                const oats = await seedFood({
                    name: "Oats",
                    calories: 400,
                    default_unit: "g",
                });
                await getCtx()
                    .sql`update public.foods set protein_g = 10, carbs_g = 60, fat_g = 6 where id = ${oats}`;
                const { id: recipeId, ingredientIds } = await verifiedRecipe(
                    "Porridge",
                    [{ food_id: oats, amount: 100, unit: "g" }],
                    2,
                );
                // Bob's own version has twice the oats.
                const changed = await api.call(
                    await cookieOf(member),
                    "POST",
                    `/api/v1/recipes/recipes/${recipeId}/variants/me/changes`,
                    {
                        action: "amount",
                        ingredient_id: ingredientIds[0],
                        amount: 200,
                        unit: "g",
                    },
                );
                expect(changed.status).toBeLessThan(300);
                for (const who of [owner, member]) {
                    const res = await post(who, "/log", {
                        recipe_id: recipeId,
                        amount: "1",
                        unit: "portion",
                        meal_type: "dinner",
                        display_name: "Porridge",
                        return_to: "/",
                    });
                    expect(res.status).toBe(303);
                    const id = (await mealsOf(who))[0]!.id;
                    const meal = (await mealOf(who, id!))!;
                    // One portion of two from 100 g of oats at 400 kcal / 100 g:
                    // the base recipe, as the TS log sheet logged it for anyone.
                    expect(meal.calories).toBe(200);
                    expect(meal.items[0]!.recipe_id).toBe(recipeId);
                    expect(meal.items[0]!.portions).toBe(1);
                }
            });

            test("a recipe in anything but portions is refused", async () => {
                const oats = await seedFood({
                    name: "Oats",
                    calories: 400,
                    default_unit: "g",
                });
                const { id } = await verifiedRecipe("Porridge", [
                    { food_id: oats, amount: 100, unit: "g" },
                ]);
                const res = await post(owner, "/log", {
                    recipe_id: id,
                    amount: "1",
                    unit: "g",
                    meal_type: "dinner",
                    display_name: "Porridge",
                    return_to: "/",
                });
                expect(res.status).toBe(400);
                expect(res.html).toContain("Recipes are logged in portions.");
                expect(await mealCount(owner)).toBe(0);
            });

            test("signed out, the log is a 401 for Turbo, not a write", async () => {
                const res = await post(null, "/log", {
                    food_id: crypto.randomUUID(),
                    amount: "1",
                    unit: "each",
                    meal_type: "lunch",
                });
                expect(res.status).toBe(401);
                expect(await mealCount(member)).toBe(0);
            });
        });

        describe("Log › quick calories, water and weight", () => {
            test("quick calories logs a free-text meal", async () => {
                const res = await post(member, "/log/quick", {
                    calories: "420",
                    protein_g: "20",
                    description: "Sandwich",
                    meal_type: "lunch",
                    return_to: "/",
                });
                expect(res.status).toBe(303);
                const id = (await mealsOf(member))[0]!.id;
                const meal = (await mealOf(member, id!))!;
                expect(meal.description).toBe("Sandwich");
                expect(meal.calories).toBe(420);
                expect(meal.protein_g).toBe(20);
                expect(meal.items).toHaveLength(0);
            });

            test("quick calories of zero is refused on its sheet", async () => {
                const res = await post(member, "/log/quick", {
                    calories: "0",
                    meal_type: "lunch",
                    return_to: "/",
                });
                expect(res.status).toBe(400);
                expect(res.html).toContain("Enter calories greater than zero.");
                expect(await mealCount(member)).toBe(0);
            });

            test("water logs the millilitres given", async () => {
                const res = await post(member, "/log/water", {
                    amount_ml: "250",
                    return_to: "/",
                });
                expect(res.status).toBe(303);
                const rows = await getCtx().sql`
                select amount_ml::float as ml from public.water_log where user_id = ${member}
            `;
                expect(rows.map((r: { ml: number }) => r.ml)).toEqual([250]);
            });

            test("water of nothing is refused and writes nothing", async () => {
                const res = await post(member, "/log/water", {
                    amount_ml: "0",
                    return_to: "/",
                });
                expect(res.status).toBe(400);
                const rows = await getCtx().sql`
                select 1 from public.water_log where user_id = ${member}
            `;
                expect(rows).toHaveLength(0);
            });

            test("a weight logs in the unit chosen", async () => {
                const res = await post(member, "/log/weight", {
                    weight: "70",
                    unit: "kg",
                    return_to: "/",
                });
                expect(res.status).toBe(303);
                const rows = await getCtx().sql`
                select weight_g::float as g from public.weight_log where user_id = ${member}
            `;
                expect(rows.map((r: { g: number }) => r.g)).toEqual([70000]);
            });

            test("an implausible weight is refused on its sheet with the plausibility words", async () => {
                const res = await post(member, "/log/weight", {
                    weight: "5",
                    unit: "kg",
                    return_to: "/",
                });
                expect(res.status).toBe(400);
                expect(res.html).toContain(
                    "outside the plausible body-weight range",
                );
                const rows = await getCtx().sql`
                select 1 from public.weight_log where user_id = ${member}
            `;
                expect(rows).toHaveLength(0);
            });

            // D3bb0311 answered a weigh-in of 0, or a blank field, with
            // the plausibility sentence on the open sheet, never the api's
            // schema refusal ("Could not log weight.").
            test("a weight of 0 or a blank field gets the plausibility sentence", async () => {
                for (const weight of ["0", ""]) {
                    const res = await post(member, "/log/weight", {
                        weight,
                        unit: "kg",
                        return_to: "/",
                    });
                    expect(res.status).toBe(400);
                    expect(res.html).toContain(
                        "0 kg is outside the plausible body-weight range (20–500 kg / 44–1102 lb). Double-check the number and unit.",
                    );
                    expect(res.html).not.toContain("Could not log weight.");
                    expect(res.html).toContain("fd-log-weigh-in");
                }
                const rows = await getCtx().sql`
                select 1 from public.weight_log where user_id = ${member}
            `;
                expect(rows).toHaveLength(0);
            });
        });

        // ---- Today › Again -------------------------------------------------------

        describe("Today › Again", () => {
            beforeEach(async () => {
                await setTimezone(owner, "America/Los_Angeles");
            });

            test("again logs a copy with the same items", async () => {
                const egg = await seedFood({
                    name: "Egg",
                    calories: 160,
                    protein_g: 12,
                });
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T12:00:00.000Z",
                    items: [{ food_id: egg, amount: 2, unit: "each" }],
                });
                const res = await post(owner, `/meals/${meal.id}/again`, {
                    return_to: "/",
                    date: "2026-03-15",
                });
                expect(res.status).toBe(303);
                expect(res.location).toBe("/");
                expect(toastKey(res)).toBeNull();
                expect(await mealCount(owner)).toBe(2);
                const [newest] = await mealsOf(owner);
                const copy = (await mealOf(owner, newest!.id))!;
                expect(copy.meal_type).toBe("lunch");
                expect(copy.items).toHaveLength(1);
                expect(copy.items[0]!.label).toBe(meal.items[0]!.label);
                expect(copy.calories).toBe(meal.calories);
            });

            test("again on grams of a per-100 ml food logs the figures it was logged with", async () => {
                const food = await seedPerMlFood();
                const id = await insertMealRow(owner, {
                    meal_type: "breakfast",
                    logged_at: "2026-03-01T12:00:00.000Z",
                    description: "30 g Half & Half",
                    calories: 39,
                    fat_g: 3.3,
                    items: [
                        {
                            food_id: food,
                            label: "Half & Half",
                            amount: 30,
                            unit: "g",
                            grams: 30,
                            calories: 39,
                            fat_g: 3.3,
                        },
                    ],
                });
                const res = await post(owner, `/meals/${id}/again`, {
                    return_to: "/",
                    date: "2026-03-15",
                });
                expect(res.status).toBe(303);
                const rows = (await mealsOf(owner)).filter((m) => m.id !== id);
                expect(rows).toHaveLength(1);
                const copy = (await mealOf(owner, rows[0]!.id))!;
                expect(copy.calories).toBe(39);
                expect(copy.items[0]!.calories).toBe(39);
                expect(copy.items[0]!.unit).toBe("g");
            });

            test("the same Again tapped twice logs one meal, a fresh tap logs another", async () => {
                const egg = await seedFood({ name: "Egg", calories: 160 });
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T12:00:00.000Z",
                    items: [{ food_id: egg, amount: 2, unit: "each" }],
                });
                const today = dateInTz(new Date(), "America/Los_Angeles");
                const again = (key: string) =>
                    post(owner, `/meals/${meal.id}/again`, {
                        return_to: "/",
                        date: today,
                        submit_key: key,
                    });
                const before = await mealCount(owner);
                const taps = await Promise.all([
                    again("tap-1"),
                    again("tap-1"),
                ]);
                expect(taps.map((r) => r.status)).toEqual([303, 303]);
                expect((await again("tap-1")).status).toBe(303);
                expect(await mealCount(owner)).toBe(before + 1);
                expect((await again("tap-2")).status).toBe(303);
                expect(await mealCount(owner)).toBe(before + 2);
            });

            test("again picks up edited food nutrition", async () => {
                const egg = await seedFood({
                    name: "Egg",
                    calories: 160,
                    protein_g: 12,
                });
                const { meal } = await logMeal(owner, {
                    meal_type: "breakfast",
                    logged_at: "2026-03-01T08:00:00.000Z",
                    items: [{ food_id: egg, amount: 1, unit: "each" }],
                });
                await getCtx().sql`
                update public.foods set calories = ${120}, protein_g = ${10} where id = ${egg}
            `;
                const res = await post(owner, `/meals/${meal.id}/again`, {
                    return_to: "/",
                    date: "2026-03-15",
                });
                expect(res.status).toBe(303);
                const [newest] = await mealsOf(owner);
                const copy = (await mealOf(owner, newest!.id))!;
                expect(copy.calories).toBe(60);
                expect(copy.protein_g).toBe(5);
            });

            test("again uses the usual product's nutrition like a fresh log", async () => {
                const plain = await seedFood({ name: "Eggs", calories: 80 });
                const product = await seedFood({
                    name: "Cage Free Eggs",
                    calories: 140,
                    generic_food_id: plain,
                });
                await getCtx()
                    .sql`update public.foods set usual_product_id = ${product} where id = ${plain}`;
                const { meal } = await logMeal(owner, {
                    meal_type: "breakfast",
                    logged_at: "2026-03-01T08:00:00.000Z",
                    items: [{ food_id: plain, amount: 2, unit: "each" }],
                });
                const res = await post(owner, `/meals/${meal.id}/again`, {
                    return_to: "/",
                    date: "2026-03-15",
                });
                expect(res.status).toBe(303);
                const [newest] = await mealsOf(owner);
                expect((await mealOf(owner, newest!.id))!.calories).toBe(
                    meal.calories,
                );
            });

            test("again keeps the logged snapshot when the food was archived", async () => {
                const egg = await seedFood({ name: "Eggs", calories: 160 });
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T12:00:00.000Z",
                    items: [{ food_id: egg, amount: 1, unit: "each" }],
                });
                await getCtx().sql`
                update public.foods set archived_at = now(), calories = ${200} where id = ${egg}
            `;
                const res = await post(owner, `/meals/${meal.id}/again`, {
                    return_to: "/",
                    date: "2026-03-15",
                });
                expect(res.status).toBe(303);
                const [newest] = await mealsOf(owner);
                expect((await mealOf(owner, newest!.id))!.calories).toBe(
                    meal.calories,
                );
            });

            test("again on a quick meal saved at 2 servings copies it at 2", async () => {
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T12:00:00.000Z",
                    description: "Soup",
                    calories: 300,
                    protein_g: 10,
                });
                const saved = await post(owner, `/meals/${meal.id}/edit`, {
                    meal_type: "lunch",
                    logged_time: "04:00",
                    date: "2026-03-01",
                    servings: "2",
                    return_to: "/",
                });
                expect(saved.status).toBe(303);
                const res = await post(owner, `/meals/${meal.id}/again`, {
                    return_to: "/",
                    date: "2026-03-15",
                });
                expect(res.status).toBe(303);
                const rows = (await mealsOf(owner)).filter(
                    (m) => m.id !== meal.id,
                );
                const copy = (await mealOf(owner, rows[0]!.id))!;
                expect(copy.calories).toBe(600);
                expect(copy.servings).toBe(2);
            });

            test("again leaves the stock ledger whole", async () => {
                const egg = await seedFood({ name: "Egg", calories: 160 });
                const { sql } = getCtx();
                const [loc] = await sql`
                insert into public.fridge_locations (household_id, name, sort_order)
                values (${householdId}, ${"Fridge"}, ${0}) returning id::text as id
            `;
                const added = await post(owner, "/kitchen/fridge/items", {
                    location_id: loc.id as string,
                    kind: "food",
                    food_id: egg,
                    qty_amount: "6",
                    qty_unit: "each",
                });
                expect(added.status).toBe(303);
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T12:00:00.000Z",
                    items: [{ food_id: egg, amount: 2, unit: "each" }],
                });
                expect(
                    (
                        await post(owner, `/meals/${meal.id}/again`, {
                            return_to: "/",
                        })
                    ).status,
                ).toBe(303);
                expect(await ledgerMismatches(sql, householdId)).toEqual([]);
            });

            test("another person's meal, or an id that is no uuid, is a 404", async () => {
                const { meal } = await logMeal(member, {
                    meal_type: "dinner",
                    logged_at: "2026-03-01T18:00:00.000Z",
                    description: "Peer meal",
                    calories: 400,
                });
                const res = await post(owner, `/meals/${meal.id}/again`, {
                    return_to: "/",
                    date: "2026-03-01",
                });
                expect(res.status).toBe(404);
                expect(
                    (
                        await post(owner, "/meals/not-a-uuid/again", {
                            return_to: "/",
                        })
                    ).status,
                ).toBe(404);
                expect(await mealCount(owner)).toBe(0);
            });
        });

        // ---- Today › the edit sheet and delete ------------------------------------

        describe("Today › edit and delete a meal", () => {
            const LOGGED = "2026-03-02T12:34:56.789Z";

            function editForm(
                fields: Record<string, string>,
            ): Record<string, string> {
                return {
                    logged_time: "12:34",
                    date: "2026-03-02",
                    return_to: "/?date=2026-03-02",
                    ...fields,
                };
            }

            /** What a fresh log of `items` at LOGGED answers: 200 when it found the meal (a dedupe). */
            async function relogStatus(
                items: Record<string, unknown>[],
                extra: Record<string, unknown> = {},
            ): Promise<number> {
                return (
                    await logMeal(owner, {
                        meal_type: "lunch",
                        logged_at: LOGGED,
                        items,
                        ...extra,
                    })
                ).status;
            }

            test("a time-only edit keeps logged_at's precision and the meal's key", async () => {
                const egg = await seedFood({
                    name: "Egg",
                    calories: 160,
                    protein_g: 12,
                });
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: LOGGED,
                    items: [{ food_id: egg, amount: 1, unit: "each" }],
                });
                const res = await post(
                    owner,
                    `/meals/${meal.id}/edit`,
                    editForm({
                        meal_type: "lunch",
                        [`item_amount_${meal.items[0]!.id}`]: "1",
                    }),
                );
                expect(res.status).toBe(303);
                expect(res.location).toBe("/?date=2026-03-02");
                const [after] = await getCtx().sql`
                select logged_at, idempotency_key from public.meals where id = ${meal.id}
            `;
                expect(new Date(after.logged_at).toISOString()).toBe(LOGGED);
                expect(after.idempotency_key).toBe(meal.idempotency_key);
                expect(
                    await relogStatus([
                        { food_id: egg, amount: 1, unit: "each" },
                    ]),
                ).toBe(200);
            });

            test("a no-op save keeps the key of a meal logged without a unit", async () => {
                const egg = await seedFood({ name: "Egg", calories: 160 });
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: LOGGED,
                    items: [{ food_id: egg, amount: 2 }],
                });
                const res = await post(
                    owner,
                    `/meals/${meal.id}/edit`,
                    editForm({
                        meal_type: "lunch",
                        [`item_amount_${meal.items[0]!.id}`]: "2",
                    }),
                );
                expect(res.status).toBe(303);
                const [after] = await getCtx().sql`
                select idempotency_key from public.meals where id = ${meal.id}
            `;
                expect(after.idempotency_key).toBe(meal.idempotency_key);
                expect(await relogStatus([{ food_id: egg, amount: 2 }])).toBe(
                    200,
                );
                expect(await mealCount(owner)).toBe(1);
            });

            test("an amount edit keeps the item's logged name and stores the key a re-log at the new amount writes", async () => {
                const egg = await seedFood({ name: "Egg", calories: 160 });
                const spec = (amount: number) => [
                    {
                        food_id: egg,
                        name: "Scrambled eggs",
                        amount,
                        unit: "each",
                    },
                ];
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: LOGGED,
                    items: spec(1),
                });
                const res = await post(
                    owner,
                    `/meals/${meal.id}/edit`,
                    editForm({
                        meal_type: "lunch",
                        [`item_amount_${meal.items[0]!.id}`]: "2",
                    }),
                );
                expect(res.status).toBe(303);
                const after = (await mealOf(owner, meal.id))!;
                expect(after.items[0]!.label).toBe("Scrambled eggs");
                expect(after.items[0]!.amount).toBe(2);
                expect(await relogStatus(spec(2))).toBe(200);
            });

            test("omitted-unit amount and meal-type edits each dedupe a re-log", async () => {
                const egg = await seedFood({ name: "Egg", calories: 160 });
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: LOGGED,
                    items: [{ food_id: egg, amount: 1 }],
                });
                expect(
                    (
                        await post(
                            owner,
                            `/meals/${meal.id}/edit`,
                            editForm({
                                meal_type: "lunch",
                                [`item_amount_${meal.items[0]!.id}`]: "2",
                            }),
                        )
                    ).status,
                ).toBe(303);
                expect(await relogStatus([{ food_id: egg, amount: 2 }])).toBe(
                    200,
                );
                const now = (await mealOf(owner, meal.id))!;
                expect(
                    (
                        await post(
                            owner,
                            `/meals/${meal.id}/edit`,
                            editForm({
                                meal_type: "snack",
                                [`item_amount_${now.items[0]!.id}`]: "2",
                            }),
                        )
                    ).status,
                ).toBe(303);
                const again = await logMeal(owner, {
                    meal_type: "snack",
                    logged_at: LOGGED,
                    items: [{ food_id: egg, amount: 2 }],
                });
                expect(again.status).toBe(200);
                const [row] = await getCtx().sql`
                select count(*)::int as n, sum(calories)::int as kcal from public.meals where user_id = ${owner}
            `;
                expect(row.n).toBe(1);
                expect(row.kcal).toBe(160);
            });

            test("an amount edit keeps the caller's description and a log_meal replay dedupes", async () => {
                const egg = await seedFood({ name: "Egg", calories: 160 });
                const spec = (amount: number) => [
                    { food_id: egg, amount, unit: "each" },
                ];
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: LOGGED,
                    description: "Omelette",
                    items: spec(1),
                });
                expect(
                    (
                        await post(
                            owner,
                            `/meals/${meal.id}/edit`,
                            editForm({
                                meal_type: "lunch",
                                [`item_amount_${meal.items[0]!.id}`]: "2",
                            }),
                        )
                    ).status,
                ).toBe(303);
                expect((await mealOf(owner, meal.id))!.description).toBe(
                    "Omelette",
                );
                expect(
                    await relogStatus(spec(2), { description: "Omelette" }),
                ).toBe(200);
                expect(await mealCount(owner)).toBe(1);
            });

            test("a partial edit keeps an untouched item's snapshot when its food changed, or was deleted", async () => {
                const rice = await seedFood({
                    name: "Rice",
                    calories: 100,
                    default_unit: "g",
                });
                const beans = await seedFood({
                    name: "Beans",
                    calories: 100,
                    default_unit: "g",
                });
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T12:00:00.000Z",
                    items: [
                        { food_id: rice, amount: 100, unit: "g" },
                        { food_id: beans, amount: 100, unit: "g" },
                    ],
                });
                await getCtx()
                    .sql`update public.foods set calories = ${300} where id = ${beans}`;
                const riceItem = meal.items.find((i) => i.food_id === rice)!;
                const beansItem = meal.items.find((i) => i.food_id === beans)!;
                const res = await post(owner, `/meals/${meal.id}/edit`, {
                    meal_type: "lunch",
                    logged_time: "12:00",
                    date: "2026-03-01",
                    return_to: "/?date=2026-03-01",
                    [`item_amount_${riceItem.id}`]: "200",
                    [`item_amount_${beansItem.id}`]: "100",
                });
                expect(res.status).toBe(303);
                const after = (await mealOf(owner, meal.id))!;
                expect(after.calories).toBe(300);
                expect(
                    after.items.find((i) => i.food_id === beans)?.calories,
                ).toBe(100);

                // And with the food gone, its line keeps its snapshot with no food.
                await getCtx()
                    .sql`delete from public.foods where id = ${beans}`;
                const again = (await mealOf(owner, meal.id))!;
                const res2 = await post(owner, `/meals/${meal.id}/edit`, {
                    meal_type: "lunch",
                    logged_time: "12:00",
                    date: "2026-03-01",
                    return_to: "/?date=2026-03-01",
                    [`item_amount_${again.items.find((i) => i.label === "Rice")!.id}`]:
                        "100",
                    [`item_amount_${again.items.find((i) => i.label === "Beans")!.id}`]:
                        "100",
                });
                expect(res2.status).toBe(303);
                const last = (await mealOf(owner, meal.id))!;
                expect(last.calories).toBe(200);
                const beansRow = last.items.find((i) => i.label === "Beans");
                expect(beansRow?.calories).toBe(100);
                expect(beansRow?.food_id).toBeNull();
            });

            test("a time edit lands on the same calendar day in Pacific/Auckland", async () => {
                await setTimezone(owner, "Pacific/Auckland");
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T00:30:00.000Z",
                    description: "Tz meal",
                    calories: 300,
                });
                const res = await post(owner, `/meals/${meal.id}/edit`, {
                    meal_type: "lunch",
                    logged_time: "12:40",
                    date: "2026-03-01",
                    servings: "1",
                    return_to: "/?date=2026-03-01",
                });
                expect(res.status).toBe(303);
                const after = (await mealOf(owner, meal.id))!;
                expect(dateInTz(after.logged_at, "Pacific/Auckland")).toBe(
                    "2026-03-01",
                );
                const hour = new Intl.DateTimeFormat("en-GB", {
                    hour: "2-digit",
                    minute: "2-digit",
                    hour12: false,
                    timeZone: "Pacific/Auckland",
                }).format(new Date(after.logged_at));
                expect(hour).toBe("12:40");
            });

            test("a recipe line's time-only edit keeps its portions and totals", async () => {
                const oats = await seedFood({
                    name: "Oats",
                    calories: 400,
                    default_unit: "g",
                });
                const { id: recipeId } = await verifiedRecipe("Chili", [
                    { food_id: oats, amount: 100, unit: "g" },
                ]);
                const id = await insertMealRow(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T12:00:00.000Z",
                    description: "Chili bowl",
                    calories: 500,
                    items: [
                        {
                            recipe_id: recipeId,
                            label: "Chili",
                            portions: 2,
                            calories: 500,
                        },
                    ],
                });
                const meal = (await mealOf(owner, id))!;
                const res = await post(owner, `/meals/${id}/edit`, {
                    meal_type: "lunch",
                    logged_time: "13:15",
                    date: "2026-03-01",
                    return_to: "/?date=2026-03-01",
                    [`item_amount_${meal.items[0]!.id}`]: "2",
                });
                expect(res.status).toBe(303);
                const after = (await mealOf(owner, id))!;
                expect(after.items[0]!.portions).toBe(2);
                expect(after.calories).toBe(500);
                expect(
                    new Date(after.logged_at).toISOString().slice(11, 16),
                ).toBe("13:15");
            });

            test("a recipe portion edit keeps the logged name and a re-log dedupes", async () => {
                const oats = await seedFood({
                    name: "Oats",
                    calories: 400,
                    default_unit: "g",
                });
                const { id: recipeId } = await verifiedRecipe("Chili", [
                    { food_id: oats, amount: 100, unit: "g" },
                ]);
                const spec = (portions: number) => [
                    { recipe_id: recipeId, name: "Chili night", portions },
                ];
                const { meal } = await logMeal(owner, {
                    meal_type: "dinner",
                    logged_at: LOGGED,
                    items: spec(1),
                });
                const res = await post(
                    owner,
                    `/meals/${meal.id}/edit`,
                    editForm({
                        meal_type: "dinner",
                        [`item_amount_${meal.items[0]!.id}`]: "2",
                    }),
                );
                expect(res.status).toBe(303);
                expect((await mealOf(owner, meal.id))!.items[0]!.label).toBe(
                    "Chili night",
                );
                const again = await logMeal(owner, {
                    meal_type: "dinner",
                    logged_at: LOGGED,
                    items: spec(2),
                });
                expect(again.status).toBe(200);
            });

            test("an amount edit clears the meal's calories when the food's became unknown", async () => {
                const egg = await seedFood({
                    name: "Egg",
                    calories: 160,
                    protein_g: 12,
                });
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: LOGGED,
                    items: [{ food_id: egg, amount: 1, unit: "each" }],
                });
                await getCtx()
                    .sql`update public.foods set calories = null where id = ${egg}`;
                const res = await post(
                    owner,
                    `/meals/${meal.id}/edit`,
                    editForm({
                        meal_type: "lunch",
                        [`item_amount_${meal.items[0]!.id}`]: "2",
                    }),
                );
                expect(res.status).toBe(303);
                const after = (await mealOf(owner, meal.id))!;
                expect(after.items[0]!.amount).toBe(2);
                expect(after.items[0]!.calories).toBeNull();
                expect(after.calories).toBeNull();
                expect(
                    await relogStatus([
                        { food_id: egg, amount: 2, unit: "each" },
                    ]),
                ).toBe(200);
            });

            test("editing the grams of a per-100 ml item rescales what was logged", async () => {
                const food = await seedPerMlFood();
                for (const loggedAt of [LOGGED, "2026-03-02T12:34:57.789Z"]) {
                    const id = await insertMealRow(owner, {
                        meal_type: "breakfast",
                        logged_at: loggedAt,
                        description: "30 g Half & Half",
                        calories: 39,
                        fat_g: 3.3,
                        items: [
                            {
                                food_id: food,
                                label: "Half & Half",
                                amount: 30,
                                unit: "g",
                                grams: 30,
                                calories: 39,
                                fat_g: 3.3,
                            },
                        ],
                    });
                    const meal = (await mealOf(owner, id))!;
                    const res = await post(
                        owner,
                        `/meals/${id}/edit`,
                        editForm({
                            meal_type: "breakfast",
                            [`item_amount_${meal.items[0]!.id}`]: "60",
                        }),
                    );
                    expect(res.status).toBe(303);
                    const after = (await mealOf(owner, id))!;
                    expect(after.items[0]!.amount).toBe(60);
                    expect(after.items[0]!.unit).toBe("g");
                    expect(after.items[0]!.calories).toBe(78);
                    expect(after.items[0]!.fat_g).toBe(6.6);
                    expect(after.calories).toBe(78);
                }
            });

            test("an edit without a meal type is refused in the sheet, on the meal's own UTC day, and writes nothing", async () => {
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T23:30:00.000Z",
                    description: "No type edit",
                    calories: 300,
                });
                // No date in the form: the sheet reopens on the meal's own UTC day.
                const res = await post(owner, `/meals/${meal.id}/edit`, {
                    logged_time: "12:00",
                    return_to: "/",
                });
                expect(res.status).toBe(400);
                expect(res.html).toContain("Choose a meal type.");
                expect(res.html).toContain("2026-03-01");
                expect((await mealOf(owner, meal.id))!.meal_type).toBe("lunch");
            });

            test("another person's meal is a 404 for edit and delete, and so is an id that is no uuid", async () => {
                const { meal } = await logMeal(member, {
                    meal_type: "dinner",
                    logged_at: "2026-03-01T18:00:00.000Z",
                    description: "Peer meal",
                    calories: 400,
                });
                for (const action of ["edit", "delete"]) {
                    const res = await post(
                        owner,
                        `/meals/${meal.id}/${action}`,
                        {
                            meal_type: "lunch",
                            logged_time: "12:00",
                            date: "2026-03-01",
                            return_to: "/",
                        },
                    );
                    expect(res.status).toBe(404);
                    const bad = await post(
                        owner,
                        `/meals/not-a-uuid/${action}`,
                        {
                            return_to: "/",
                            date: "2026-03-01",
                        },
                    );
                    expect(bad.status).toBe(404);
                }
                expect((await mealOf(member, meal.id))!.meal_type).toBe(
                    "dinner",
                );
            });

            test("delete removes the meal and sets no cookie at all", async () => {
                const { meal } = await logMeal(owner, {
                    meal_type: "dinner",
                    logged_at: "2026-03-01T18:00:00.000Z",
                    description: "Db delete",
                    calories: 250,
                });
                const res = await post(owner, `/meals/${meal.id}/delete`, {
                    return_to: "/?date=2026-03-01",
                });
                expect(res.status).toBe(303);
                expect(res.location).toBe("/?date=2026-03-01");
                expect(res.cookies).toEqual([]);
                expect(await mealOf(owner, meal.id)).toBeNull();
            });

            test("a lost lock race says try again in the sheet, never a gate page", async () => {
                // Another session holds the egg; the edit updates the meal, then
                // waits for the egg; that session then wants the meal: a deadlock
                // the edit loses, which the api answers 409 and the sheet shows in
                // place. Postgres breaks the cycle on the side whose wait times out
                // first, so this side waits ten times longer than the api's default
                // second, and asks for the meal only once the edit is blocked on it.
                const { sql, pg } = getCtx();
                const egg = await seedFood({ name: "Egg", calories: 160 });
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: LOGGED,
                    items: [{ food_id: egg, amount: 1, unit: "each" }],
                });
                const cookie = await cookieOf(owner);
                let res: Answer | undefined;
                const other = new SQL(pg.url);
                await other.begin(async (tx) => {
                    await tx`set local deadlock_timeout = '10s'`;
                    const [{ pid: held }] =
                        await tx`select pg_backend_pid() as pid`;
                    await tx`select 1 from public.foods where id = ${egg} for update`;
                    const sent = Promise.resolve(
                        app.request(`http://x/meals/${meal.id}/edit`, {
                            method: "POST",
                            headers: { ...FORM, cookie },
                            body: new URLSearchParams(
                                editForm({
                                    meal_type: "lunch",
                                    [`item_amount_${meal.items[0]!.id}`]: "3",
                                }),
                            ).toString(),
                        }),
                    ).then(answer);
                    let waiting = 0;
                    while (waiting === 0) {
                        const [row] = await sql`
                            select count(*)::int as n from pg_stat_activity
                            where datname = current_database()
                            and wait_event_type = 'Lock'
                            and ${held}::int = any(pg_blocking_pids(pid))`;
                        waiting = row.n as number;
                    }
                    await tx`select 1 from public.meals where id = ${meal.id} for update`;
                    res = await sent;
                });
                await other.close();
                expect(res?.status).toBe(400);
                expect(res?.html).toContain(
                    "Someone else changed this at the same time. Try again.",
                );
                expect(res?.html).toContain("fd-sheet");
                expect((await mealOf(owner, meal.id))!.items[0]!.amount).toBe(
                    1,
                );
            });
        });

        /** The sheet's save for a meal, as the edit form posts it. */
        function saveSheet(id: string, fields: Record<string, string>) {
            return post(owner, `/meals/${id}/edit`, {
                meal_type: "dinner",
                logged_time: "18:00",
                date: "2026-03-01",
                return_to: "/?date=2026-03-01",
                ...fields,
            });
        }

        describe("Today › a meal with no items: its servings", () => {
            /** Calories and two macros typed: fewer than four, so it makes no food and keeps no item. */
            async function totalsOnlyMeal(): Promise<MealRow> {
                const { meal } = await logMeal(owner, {
                    meal_type: "dinner",
                    logged_at: "2026-03-01T18:00:00.000Z",
                    description: "Pasta plate",
                    calories: 300,
                    protein_g: 20,
                    fiber_g: 4,
                });
                expect(meal.items ?? []).toEqual([]);
                return meal;
            }

            const save = saveSheet;

            test("saved at 2 servings it is twice one serving, and 3 is three times one", async () => {
                const meal = await totalsOnlyMeal();
                expect((await save(meal.id, { servings: "2" })).status).toBe(
                    303,
                );
                const two = (await mealOf(owner, meal.id))!;
                expect(two.servings).toBe(2);
                expect(two.calories).toBe(600);
                expect(two.protein_g).toBe(40);
                expect((await save(meal.id, { servings: "3" })).status).toBe(
                    303,
                );
                const three = (await mealOf(owner, meal.id))!;
                expect(three.servings).toBe(3);
                expect(three.calories).toBe(900);
                expect(three.protein_g).toBe(60);
                expect(three.fiber_g).toBe(12);
            });

            test("saving again at the servings it opened with changes nothing, and 1 goes back", async () => {
                const meal = await totalsOnlyMeal();
                await save(meal.id, { servings: "2" });
                await save(meal.id, { servings: "2", meal_type: "lunch" });
                const after = (await mealOf(owner, meal.id))!;
                expect(after.calories).toBe(600);
                expect(after.meal_type).toBe("lunch");
                await save(meal.id, { servings: "1" });
                const one = (await mealOf(owner, meal.id))!;
                expect(one.calories).toBe(300);
                expect(one.protein_g).toBe(20);
                expect(one.fiber_g).toBe(4);
                expect(one.servings).toBe(1);
            });

            test("a save at one serving leaves an untouched meal's figures and servings alone; a form with no servings field reads 0 and is refused", async () => {
                const { meal } = await logMeal(owner, {
                    meal_type: "dinner",
                    logged_at: "2026-03-01T18:00:00.000Z",
                    description: "Odd figures",
                    calories: 301,
                    protein_g: 20.123,
                });
                await save(meal.id, { servings: "1" });
                const after = (await mealOf(owner, meal.id))!;
                expect(after.protein_g).toBe(20.123);
                expect(after.servings).toBeNull();
                const absent = await save(meal.id, {});
                expect(absent.status).toBe(400);
                expect((await mealOf(owner, meal.id))!.calories).toBe(301);
            });

            test("servings past the limit are refused on the sheet", async () => {
                const meal = await totalsOnlyMeal();
                const res = await save(meal.id, { servings: "1000" });
                expect(res.status).toBe(400);
                expect((await mealOf(owner, meal.id))!.calories).toBe(300);
            });
        });

        describe("Today › a quick log's amount", () => {
            /** All four macros typed with a description: a quick log, one "each" of its own food. */
            async function quickLog(): Promise<MealRow> {
                const { meal } = await logMeal(owner, {
                    meal_type: "dinner",
                    logged_at: "2026-03-01T18:00:00.000Z",
                    description: "Pasta plate",
                    calories: 300,
                    protein_g: 20,
                    carbs_g: 40,
                    fat_g: 10,
                    fiber_g: 4,
                });
                return meal;
            }

            /** Save the sheet at an amount; a save rebuilds the item, so its id is read afresh. */
            async function saveAmount(
                id: string,
                amount: string,
                fields: Record<string, string> = {},
            ) {
                const now = (await mealOf(owner, id))!;
                return saveSheet(id, {
                    [`item_amount_${now.items[0]!.id}`]: amount,
                    ...fields,
                });
            }

            /** The food a quick log made, as the catalog holds it. */
            async function foodOf(name: string) {
                const rows = (await getCtx().sql`
                    select calories::float8 as calories, protein_g::float8 as protein_g,
                        carbs_g::float8 as carbs_g, fat_g::float8 as fat_g,
                        fiber_g::float8 as fiber_g, grams_per_each::float8 as grams_per_each,
                        default_unit, quick_logged
                    from public.foods
                    where household_id = ${householdId} and name = ${name}
                `) as Record<string, unknown>[];
                expect(rows).toHaveLength(1);
                return rows[0]!;
            }

            test("it has one item of 1 each, and no servings", async () => {
                const meal = await quickLog();
                expect(meal.items).toHaveLength(1);
                expect(meal.items[0]).toMatchObject({
                    label: "Pasta plate",
                    amount: 1,
                    unit: "each",
                    calories: 300,
                });
                expect((await mealOf(owner, meal.id))!.servings).toBeNull();
            });

            test("saved at an amount of 2 it is twice one, and 3 is three times one", async () => {
                const meal = await quickLog();
                expect((await saveAmount(meal.id, "2")).status).toBe(303);
                const two = (await mealOf(owner, meal.id))!;
                expect(two.items[0]!.amount).toBe(2);
                expect(two.calories).toBe(600);
                expect(two.protein_g).toBe(40);
                expect(two.carbs_g).toBe(80);
                expect(two.fat_g).toBe(20);
                expect(two.fiber_g).toBe(8);
                expect((await saveAmount(meal.id, "3")).status).toBe(303);
                const three = (await mealOf(owner, meal.id))!;
                expect(three.items[0]!.amount).toBe(3);
                expect(three.calories).toBe(900);
                expect(three.protein_g).toBe(60);
                expect(three.carbs_g).toBe(120);
                expect(three.fat_g).toBe(30);
                expect(three.fiber_g).toBe(12);
            });

            test("saving again at the amount it opened with changes nothing, and 1 goes back to the typed totals exactly", async () => {
                const meal = await quickLog();
                await saveAmount(meal.id, "2");
                const opened = (await mealOf(owner, meal.id))!;
                expect(
                    (
                        await saveAmount(meal.id, "2", {
                            meal_type: "lunch",
                        })
                    ).status,
                ).toBe(303);
                const after = (await mealOf(owner, meal.id))!;
                expect(after.calories).toBe(600);
                expect(after.meal_type).toBe("lunch");
                expect(after.items[0]!.amount).toBe(2);
                expect(after.protein_g).toBe(opened.protein_g);
                await saveAmount(meal.id, "1", { meal_type: "lunch" });
                const one = (await mealOf(owner, meal.id))!;
                expect(one.items[0]!.amount).toBe(1);
                expect(one.calories).toBe(300);
                expect(one.protein_g).toBe(20);
                expect(one.carbs_g).toBe(40);
                expect(one.fat_g).toBe(10);
                expect(one.fiber_g).toBe(4);
            });

            test("scaling it leaves its food's own numbers alone and the item marked as typed", async () => {
                const meal = await quickLog();
                const before = await foodOf("Pasta plate");
                expect(before).toMatchObject({
                    calories: 300,
                    protein_g: 20,
                    carbs_g: 40,
                    fat_g: 10,
                    fiber_g: 4,
                    // The numbers are one serving's: the food stores no weight per piece.
                    grams_per_each: null,
                    default_unit: "each",
                    quick_logged: true,
                });
                await saveAmount(meal.id, "2");
                await saveAmount(meal.id, "3");
                expect(await foodOf("Pasta plate")).toEqual(before);
                const [item] = await getCtx().sql`
                    select typed_totals, calories::float8 as calories
                    from public.meal_items where meal_id = ${meal.id}::uuid
                `;
                expect({ ...item }).toEqual({
                    typed_totals: true,
                    calories: 900,
                });
            });

            /** The amount field of the quick log's sheet, as Today draws it. */
            async function sheetAmount(id: string) {
                const page = await get(owner, "/?date=2026-03-01");
                expect(page.status).toBe(200);
                const sheet = page.html.slice(
                    page.html.indexOf(`id="fd-edit-meal-${id}"`),
                );
                const item = (await mealOf(owner, id))!.items[0]!;
                const input = new RegExp(
                    `<input[^>]*name="item_amount_${item.id}"[^>]*>`,
                ).exec(sheet)![0];
                return {
                    value: /value="([^"]*)"/.exec(input)![1]!,
                    min: / min="([^"]*)"/.exec(input)?.[1],
                    step: /step="([^"]*)"/.exec(input)![1]!,
                    label: /aria-label="([^"]*)"/.exec(input)![1]!,
                };
            }

            test("its sheet says Servings, and takes any amount from 0.01: 0.25, 0.1 and 1.3 typed are each saved as typed", async () => {
                const meal = await quickLog();
                expect(await sheetAmount(meal.id)).toEqual({
                    value: "1",
                    min: "0.01",
                    step: "any",
                    label: "Servings",
                });
                for (const [typed, kcal, protein] of [
                    ["0.25", 75, 5],
                    ["0.1", 30, 2],
                    ["1.3", 390, 26],
                ] as const) {
                    expect((await saveAmount(meal.id, typed)).status).toBe(303);
                    const saved = (await mealOf(owner, meal.id))!;
                    expect(saved.items[0]!.amount).toBe(Number(typed));
                    expect(saved.calories).toBe(kcal);
                    expect(saved.protein_g).toBe(protein);
                    // And the sheet reopens at what was saved, not on a grid.
                    expect((await sheetAmount(meal.id)).value).toBe(typed);
                }
            });

            test("an amount stored off the grid (1.1) is shown as it is, and a save that leaves it alone keeps it and its figures", async () => {
                const meal = await quickLog();
                await saveAmount(meal.id, "1.1");
                const stored = (await mealOf(owner, meal.id))!;
                expect(stored.items[0]!.amount).toBe(1.1);
                expect((await sheetAmount(meal.id)).value).toBe("1.1");
                // Only the slot changes: the amount posts back as the sheet showed it.
                expect(
                    (
                        await saveAmount(meal.id, "1.1", {
                            meal_type: "lunch",
                        })
                    ).status,
                ).toBe(303);
                const after = (await mealOf(owner, meal.id))!;
                expect(after.meal_type).toBe("lunch");
                expect(after.items[0]!.amount).toBe(1.1);
                expect(after.calories).toBe(stored.calories);
                expect(after.protein_g).toBe(stored.protein_g);
                expect(after.fiber_g).toBe(stored.fiber_g);
            });

            test("an empty amount is the one refusal: the api's words on the sheet, still Servings, and nothing written", async () => {
                const meal = await quickLog();
                const res = await saveAmount(meal.id, "");
                expect(res.status).toBe(400);
                expect(res.html).toContain(
                    "Enter an amount greater than zero.",
                );
                expect(res.html).toContain('aria-label="Servings"');
                const after = (await mealOf(owner, meal.id))!;
                expect(after.items[0]!.amount).toBe(1);
                expect(after.calories).toBe(300);
            });

            test("a meal of two items keeps its own labels and amounts, as before", async () => {
                const rice = await seedFood({
                    name: "Rice",
                    calories: 130,
                    default_unit: "g",
                });
                const beans = await seedFood({
                    name: "Beans",
                    calories: 100,
                    default_unit: "g",
                });
                const { meal } = await logMeal(owner, {
                    meal_type: "dinner",
                    logged_at: "2026-03-01T18:00:00.000Z",
                    items: [
                        { food_id: rice, amount: 100, unit: "g" },
                        { food_id: beans, amount: 100, unit: "g" },
                    ],
                });
                const page = await get(owner, "/?date=2026-03-01");
                const sheet = page.html.slice(
                    page.html.indexOf(`id="fd-edit-meal-${meal.id}"`),
                );
                expect(sheet).toContain('aria-label="Rice"');
                expect(sheet).toContain('aria-label="Beans"');
                expect(
                    sheet.slice(0, sheet.indexOf("</dialog>")),
                ).not.toContain("Servings");
            });

            test("a sheet that sends servings for it, and no amount, is refused and writes nothing", async () => {
                const meal = await quickLog();
                const res = await saveSheet(meal.id, { servings: "2" });
                expect(res.status).toBe(400);
                const after = (await mealOf(owner, meal.id))!;
                expect(after.calories).toBe(300);
                expect(after.items[0]!.amount).toBe(1);
            });
        });

        describe("Log › a quick-logged food in the search", () => {
            const daysAgo = (n: number, hour = 12) =>
                new Date(
                    Date.UTC(
                        new Date().getUTCFullYear(),
                        new Date().getUTCMonth(),
                        new Date().getUTCDate() - n,
                        hour,
                    ),
                ).toISOString();

            const BURRITO = {
                calories: 850,
                protein_g: 35,
                carbs_g: 90,
                fat_g: 38,
            };

            /** A quick log of the Burrito by `userId`, at a time. */
            async function quickLog(
                userId: string,
                at: string,
                totals: Record<string, number> = BURRITO,
            ): Promise<MealRow> {
                const { meal } = await logMeal(userId, {
                    meal_type: "dinner",
                    logged_at: at,
                    description: "Burrito",
                    ...totals,
                });
                return meal;
            }

            type Group = { kind: string; items: Record<string, any>[] };
            async function searched(
                userId: string,
                q: string,
            ): Promise<Group[]> {
                const res = await get(
                    userId,
                    `/api/log/search?q=${encodeURIComponent(q)}`,
                );
                expect(res.status).toBe(200);
                return JSON.parse(res.html).groups as Group[];
            }
            const rowsOf = (groups: Group[], kind: string) =>
                groups.find((g) => g.kind === kind)?.items ?? [];

            async function burritoFoodId(): Promise<string> {
                const [row] = await getCtx().sql`
                    select id::text as id from public.foods
                    where household_id = ${householdId} and name = 'Burrito'
                `;
                return row.id as string;
            }

            test("three logs are one row, the newest, and the food is named by id for the sheet to match", async () => {
                await quickLog(owner, daysAgo(3));
                const middle = await quickLog(owner, daysAgo(2));
                const newest = await quickLog(owner, daysAgo(1), {
                    calories: 900,
                    protein_g: 36,
                    carbs_g: 95,
                    fat_g: 40,
                });
                const food = await burritoFoodId();
                for (const q of ["burrito", ""]) {
                    const groups = await searched(owner, q);
                    const logged = rowsOf(groups, "history");
                    expect(logged.map((r) => r.meal_id)).toEqual([newest.id]);
                    expect(logged[0]).toMatchObject({
                        name: "Burrito",
                        quick_food_id: food,
                        meal_kcal: 900,
                    });
                    expect(logged.map((r) => r.meal_id)).not.toContain(
                        middle.id,
                    );
                }
                // With a word, the food's own row comes too, and says per serving.
                const [row] = rowsOf(await searched(owner, "burrito"), "food");
                expect(row).toMatchObject({
                    food_id: food,
                    per_serving: true,
                    unit_hints: ["each"],
                });
            });

            test("two people's logs of one food: each is shown their own newest", async () => {
                const mine = await quickLog(owner, daysAgo(3));
                const bobs = await quickLog(member, daysAgo(1), {
                    calories: 500,
                    protein_g: 20,
                    carbs_g: 60,
                    fat_g: 20,
                });
                const mineLater = await quickLog(owner, daysAgo(2));
                const ids = async (userId: string) =>
                    rowsOf(await searched(userId, "burrito"), "history").map(
                        (r) => r.meal_id,
                    );
                expect(await ids(owner)).toEqual([mineLater.id]);
                expect(await ids(member)).toEqual([bobs.id]);
                expect(await ids(owner)).not.toContain(mine.id);
            });

            test("once a macro is typed on the food the mark is gone, and every log is listed as an ordinary meal's", async () => {
                const first = await quickLog(owner, daysAgo(2));
                const second = await quickLog(owner, daysAgo(1));
                const food = await burritoFoodId();
                const patched = await api.call(
                    await cookieOf(owner),
                    "PATCH",
                    `/api/v1/foods/foods/${food}`,
                    { calories: 900, protein_g: 36, carbs_g: 95, fat_g: 40 },
                );
                expect(patched.status).toBe(200);
                const groups = await searched(owner, "burrito");
                const logged = rowsOf(groups, "history");
                expect(logged.map((r) => r.meal_id).sort()).toEqual(
                    [first.id, second.id].sort(),
                );
                for (const row of logged) {
                    expect(row).not.toHaveProperty("quick_food_id");
                }
                const [row] = rowsOf(groups, "food");
                expect(row).not.toHaveProperty("per_serving");
            });
        });

        // ---- JSON routes -----------------------------------------------------------

        describe("the log's JSON routes", () => {
            test("search finds the household's foods; a NUL in the words is a 200, not a 500", async () => {
                await seedFood({ name: "Banana", calories: 89 });
                const res = await get(member, "/api/log/search?q=bana");
                expect(res.status).toBe(200);
                const groups = JSON.parse(res.html).groups as {
                    kind: string;
                    items: { name: string }[];
                }[];
                expect(
                    groups.flatMap((g) => g.items.map((i) => i.name)),
                ).toContain("Banana");
                const nul = await get(member, "/api/log/search?q=a%00b");
                expect(nul.status).toBe(200);
            });

            // D3bb0311's recentLogs kept the newest `limit` distinct
            // meals ("respects limit", "newest first" in meals.db.test.ts).
            const recentNames = async (limit: number) => {
                const res = await get(
                    owner,
                    `/api/log/search?q=&limit=${limit}`,
                );
                expect(res.status).toBe(200);
                const groups = JSON.parse(res.html).groups as {
                    kind: string;
                    items: { name: string }[];
                }[];
                expect(groups.map((g) => g.kind)).toEqual(["history"]);
                return groups[0]!.items.map((i) => i.name);
            };
            const daysAgo = (n: number, hour = 12) =>
                new Date(
                    Date.UTC(
                        new Date().getUTCFullYear(),
                        new Date().getUTCMonth(),
                        new Date().getUTCDate() - n,
                        hour,
                    ),
                ).toISOString();

            test("the empty search keeps the newest limit distinct meals, newest first", async () => {
                for (let n = 25; n >= 1; n--) {
                    await insertMealRow(owner, {
                        meal_type: "lunch",
                        logged_at: daysAgo(n),
                        description: `Meal ${String(n).padStart(2, "0")} days ago`,
                        calories: 100 + n,
                    });
                }
                const names = await recentNames(20);
                expect(names).toHaveLength(20);
                expect(names[0]).toBe("Meal 01 days ago");
                expect(names.at(-1)).toBe("Meal 20 days ago");
                expect(names).toEqual(
                    Array.from(
                        { length: 20 },
                        (_, i) =>
                            `Meal ${String(i + 1).padStart(2, "0")} days ago`,
                    ),
                );
            });

            test("a meal logged again counts once, by its foods or its normalized words, at its newest", async () => {
                const egg = await seedFood({ name: "Egg", calories: 70 });
                const toast = await seedFood({ name: "Toast", calories: 80 });
                // The same foods under another name, and the same words in
                // another case and spacing, are the same recent meal.
                await insertMealRow(owner, {
                    meal_type: "breakfast",
                    logged_at: daysAgo(5),
                    description: "Eggs on toast",
                    items: [
                        { food_id: egg, label: "Egg", amount: 2, unit: "each" },
                        {
                            food_id: toast,
                            label: "Toast",
                            amount: 1,
                            unit: "each",
                        },
                    ],
                });
                await insertMealRow(owner, {
                    meal_type: "breakfast",
                    logged_at: daysAgo(2),
                    description: "Breakfast plate",
                    items: [
                        {
                            food_id: toast,
                            label: "Toast",
                            amount: 1,
                            unit: "each",
                        },
                        { food_id: egg, label: "Egg", amount: 2, unit: "each" },
                    ],
                });
                await insertMealRow(owner, {
                    meal_type: "lunch",
                    logged_at: daysAgo(4),
                    description: "Salad",
                    calories: 300,
                });
                await insertMealRow(owner, {
                    meal_type: "lunch",
                    logged_at: daysAgo(3),
                    description: "  salad ",
                    calories: 320,
                });
                // Another amount of the same food is another meal.
                await insertMealRow(owner, {
                    meal_type: "snack",
                    logged_at: daysAgo(6),
                    description: "One egg",
                    items: [
                        { food_id: egg, label: "Egg", amount: 1, unit: "each" },
                    ],
                });
                expect(await recentNames(20)).toEqual([
                    "Breakfast plate",
                    "  salad ",
                    "One egg",
                ]);
                // The limit counts distinct meals, not rows.
                expect(await recentNames(2)).toEqual([
                    "Breakfast plate",
                    "  salad ",
                ]);
            });

            test("a past meal's row reads back for its owner, and is a 404 for anyone else", async () => {
                const egg = await seedFood({ name: "Egg", calories: 160 });
                const { meal } = await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T12:00:00.000Z",
                    items: [{ food_id: egg, amount: 2, unit: "each" }],
                });
                const mine = await get(owner, `/api/log/meal/${meal.id}`);
                expect(mine.status).toBe(200);
                expect(mine.html).toContain(egg);
                const theirs = await get(member, `/api/log/meal/${meal.id}`);
                expect(theirs.status).toBe(404);
            });

            test("two quick logs of one name: Recent offers the latest as that meal, and logging it again repeats its 200 kcal", async () => {
                const quick = (hour: number, totals: Record<string, number>) =>
                    logMeal(owner, {
                        meal_type: "snack",
                        logged_at: daysAgo(1, hour),
                        description: "Quick calories",
                        ...totals,
                    });
                await quick(10, {
                    calories: 300,
                    protein_g: 20,
                    carbs_g: 25,
                    fat_g: 10,
                });
                const { meal: latest } = await quick(11, {
                    calories: 200,
                    protein_g: 10,
                    carbs_g: 20,
                    fat_g: 8,
                });

                const recent = await get(owner, "/api/log/search?q=");
                expect(recent.status).toBe(200);
                const groups = JSON.parse(recent.html).groups as {
                    kind: string;
                    items: Record<string, unknown>[];
                }[];
                // One Recent item for the two logs: the latest, as a meal to
                // log again. It names no food, so a tap does not read the
                // shared food's numbers (the first log's 300 kcal).
                expect(groups.map((g) => g.kind)).toEqual(["history"]);
                const [item, ...rest] = groups[0]!.items;
                expect(rest).toEqual([]);
                expect(item).toMatchObject({
                    meal_id: latest.id,
                    name: "Quick calories",
                    meal_kcal: 200,
                });
                expect(item).not.toHaveProperty("food_id");

                // What the chip does without a food: log the meal again.
                const again = await post(
                    owner,
                    `/meals/${item!.meal_id}/again`,
                    {
                        return_to: "/",
                        submit_key: "recent-quick-1",
                    },
                );
                expect(again.status).toBe(303);
                const [newest] = await mealsOf(owner);
                const copy = (await mealOf(owner, newest!.id))!;
                expect(copy.id).not.toBe(latest.id);
                expect(copy).toMatchObject({
                    description: "Quick calories",
                    calories: 200,
                    protein_g: 10,
                    carbs_g: 20,
                    fat_g: 8,
                });
                expect(await mealCount(owner)).toBe(3);
            });

            test("food search answers the household's foods and refuses no words", async () => {
                await seedFood({ name: "Banana", calories: 89 });
                const res = await get(member, "/api/foods/search?q=banana");
                expect(res.status).toBe(200);
                expect(res.html).toContain("Banana");
                const none = await get(member, "/api/foods/search?q=");
                expect(none.status).toBe(200);
                expect(none.html).not.toContain("Banana");
            });
        });

        // ---- Trends, notifications, notices, export ------------------------------

        describe("Trends and the notifications inbox", () => {
            test("Trends renders for a member, and signed out it is the sign-in page", async () => {
                await logMeal(member, {
                    meal_type: "lunch",
                    logged_at: new Date().toISOString(),
                    description: "Soup",
                    calories: 300,
                });
                const page = await get(member, "/trends");
                expect(page.status).toBe(200);
                expect(page.html).toContain("Trends");
                const out = await get(null, "/trends");
                expect(out.status).toBe(200);
                expect(out.html).toContain('name="session_id"');
            });

            async function seedNotification(
                recipient: string,
            ): Promise<string> {
                // Event kinds start off: turn this one on, through the switch.
                const on = await post(recipient, "/settings/notifications", {
                    kind: "recipe_changes",
                    enabled: "true",
                    return: "/settings/notifications",
                });
                expect(on.status).toBe(303);
                const [row] = await getCtx().sql`
                insert into public.notifications (
                    household_id, recipient_user_id, kind, bucket, source, notice_key, payload
                )
                values (
                    ${householdId}, ${recipient}, ${"recipe_changes"}, ${"household"},
                    ${"event"}, ${`recipe_changes:${crypto.randomUUID()}`},
                    ${{ recipe_name: "Chili" }}
                )
                returning id::text as id
            `;
                return row.id as string;
            }

            test("the inbox renders, and opening it marks what it shows as read", async () => {
                const id = await seedNotification(owner);
                const page = await get(owner, "/notifications");
                expect(page.status).toBe(200);
                const [row] = await getCtx().sql`
                select read_at from public.notifications where id = ${id}
            `;
                expect(row.read_at).not.toBeNull();
            });

            test("dismiss for me hides it; a scope that is neither is refused in place", async () => {
                const id = await seedNotification(owner);
                const bad = await post(owner, `/notifications/${id}/dismiss`, {
                    scope: "nobody",
                });
                expect(bad.status).toBe(400);
                expect(bad.html).toContain("Dismiss for me or for everyone.");
                const ok = await post(owner, `/notifications/${id}/dismiss`, {
                    scope: "me",
                });
                expect(ok.status).toBe(303);
                expect(ok.location).toBe("/notifications");
                const [row] = await getCtx().sql`
                select dismissed_at from public.notifications where id = ${id}
            `;
                expect(row.dismissed_at).not.toBeNull();
            });

            test("snooze until tomorrow sets the snooze; another person's notification is not theirs to snooze", async () => {
                const id = await seedNotification(owner);
                const ok = await post(owner, `/notifications/${id}/snooze`, {
                    until: "tomorrow",
                });
                expect(ok.status).toBe(303);
                const [row] = await getCtx().sql`
                select snoozed_until from public.notifications where id = ${id}
            `;
                expect(row.snoozed_until).not.toBeNull();
                const theirs = await post(
                    member,
                    `/notifications/${id}/snooze`,
                    { until: "week" },
                );
                expect(theirs.status).toBeGreaterThanOrEqual(400);
                expect(theirs.status).toBeLessThan(500);
                const junk = await post(
                    owner,
                    "/notifications/not-a-uuid/snooze",
                    { until: "week" },
                );
                expect(junk.status).toBeGreaterThanOrEqual(400);
                expect(junk.status).toBeLessThan(500);
            });

            test("a dismiss and a snooze tapped together both land, with no 5xx", async () => {
                const id = await seedNotification(owner);
                const [a, b] = await Promise.all([
                    post(owner, `/notifications/${id}/dismiss`, {
                        scope: "me",
                    }),
                    post(owner, `/notifications/${id}/snooze`, {
                        until: "tomorrow",
                    }),
                ]);
                expect(a.status).toBe(303);
                expect(b.status).toBe(303);
            });
        });

        describe("a notice dismissed in place", () => {
            test("a code no notice has goes back with nothing written", async () => {
                const res = await post(owner, "/notices/dismiss", {
                    code: "",
                    back: "/",
                });
                expect(res.status).toBe(303);
                const rows = await getCtx()
                    .sql`select 1 from public.notice_dismissals`;
                expect(rows).toHaveLength(0);
            });

            test("a member may not dismiss for the household: the refusal is a toast", async () => {
                const res = await post(member, "/notices/dismiss", {
                    code: "fridge.expiring",
                    subject_kind: "fridge_item",
                    subject_id: crypto.randomUUID(),
                    back: "/",
                });
                expect(res.status).toBe(303);
                expect(toastKey(res)).toBe("notice.error");
            });
        });

        describe("Settings › export", () => {
            // With no proxy in front (the foodable-test local stack) the
            // export's link lands on the web, which hands it to the api, as
            // d3bb0311's web served it itself: the ZIP with its headers, HEAD
            // alike, the same plain 404 for a token that is not one, and the
            // token never in the web's access log.
            test("the download link works on the web itself, and its token stays out of the log", async () => {
                await logMeal(owner, {
                    meal_type: "lunch",
                    logged_at: "2026-03-01T12:00:00.000Z",
                    description: "Soup",
                    calories: 300,
                });
                const res = await post(owner, "/settings/export");
                const location = res.location!;
                const token = location.split("/").pop()!;
                const lines: string[] = [];
                const log = console.log;
                console.log = (...args: unknown[]) => {
                    lines.push(args.map(String).join(" "));
                };
                let zip: Response;
                let head: Response;
                let forged: Response;
                try {
                    zip = await app.request(`http://x${location}`);
                    head = await app.request(`http://x${location}`, {
                        method: "HEAD",
                    });
                    forged = await app.request(`http://x${location}x`);
                } finally {
                    console.log = log;
                }
                expect(zip.status).toBe(200);
                expect(zip.headers.get("content-type")).toBe("application/zip");
                expect(zip.headers.get("content-disposition")).toBe(
                    'attachment; filename="foodable-export.zip"',
                );
                expect(zip.headers.get("cache-control")).toBe("no-store");
                expect(zip.headers.get("x-robots-tag")).toBe("noindex");
                const bytes = new Uint8Array(await zip.arrayBuffer());
                // A ZIP's local file header.
                expect([...bytes.slice(0, 4)]).toEqual([0x50, 0x4b, 3, 4]);
                expect(head.status).toBe(200);
                expect(head.headers.get("content-type")).toBe(
                    "application/zip",
                );
                expect((await head.arrayBuffer()).byteLength).toBe(0);
                expect(forged.status).toBe(404);
                expect(forged.headers.get("content-type")).toBe(
                    "text/plain; charset=utf-8",
                );
                expect(await forged.text()).toBe("Not found");
                const access = lines.filter((l) => l.startsWith("[req] "));
                expect(access).toHaveLength(3);
                for (const line of access) {
                    expect(line).toContain("/exports/[redacted]");
                    expect(line).not.toContain(token);
                }
            });

            test("with nothing logged it says so on the page", async () => {
                const res = await post(member, "/settings/export");
                expect(res.status).toBe(400);
                expect(res.html).toContain("Nothing to export yet.");
            });
        });
    },
);
