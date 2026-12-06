// Today's view (`loadTodayView`, what `GET /` renders) through the web in front
// of the real api, on a test database: the day a meal lands on in the
// person's time zone, grouped rows, the streak, the copy-yesterday hints, a
// peer's read-only day, and the recipe ideas for an empty slot.
import { beforeEach, expect, test } from "bun:test";
import { Context } from "hono";
import { describeDb, realApiAvailable } from "../support/db.js";
import {
    seedFood,
    seedFridgeItem,
    seedFridgeLocation,
    seedHousehold,
    seedMember,
    seedRecipe,
    upsertNutritionGoals,
    upsertProfile,
} from "../support/fixtures.js";
import { shiftDate, utcToday } from "../support/plans.js";
import { useRealApi } from "../support/web-db.js";
import { setApiFetchForTests } from "../../src/web/api.js";
import { loadTodayView, type LoadedToday } from "../../src/web/loaders.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

describeDb(realApiAvailable, "Today's view", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let BOB: string;
    let householdId: string;

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql));
        BOB = await seedMember(sql, householdId, { displayName: "Bob" });
        await upsertProfile(sql, ALICE, { timezone: "UTC" });
        await upsertNutritionGoals(sql, ALICE, { daily_calories: 2000 });
    });

    /** Today as `userId` sees it (a peer's day with `member`). */
    async function todayOf(
        userId: string,
        opts: { member?: string; date?: string } = {},
    ): Promise<LoadedToday> {
        const c = new Context(
            new Request("http://test/", {
                headers: { cookie: await web.cookieOf(userId) },
            }),
        );
        c.set("userId", userId);
        const loaded = await loadTodayView(c, opts.member, opts.date);
        if (loaded === "forbidden" || "html" in loaded) {
            throw new Error(`Today was not shown: ${JSON.stringify(loaded)}`);
        }
        return loaded;
    }

    async function seedMeal(
        userId: string,
        meal: {
            loggedAt: string;
            mealType?: string;
            description?: string;
            calories?: number;
        },
    ): Promise<string> {
        const [row] = await getCtx().sql`
            insert into public.meals (
                user_id, logged_at, meal_type, description, calories,
                protein_g, carbs_g, fat_g
            )
            values (
                ${userId}, ${meal.loggedAt}, ${meal.mealType ?? "dinner"},
                ${meal.description ?? "Dinner"}, ${meal.calories ?? 500},
                ${40}, ${30}, ${20}
            )
            returning id::text as id
        `;
        return row.id as string;
    }

    /** Noon UTC on `date`, as an ISO instant. */
    const noon = (date: string) => `${date}T12:00:00.000Z`;

    test("a meal at 23:30 local in a UTC+ zone lands on the local calendar day", async () => {
        await upsertProfile(getCtx().sql, ALICE, { timezone: "Europe/Kyiv" });
        // 21:30 UTC = 23:30 Europe/Kyiv on 2026-03-03 (standard time, UTC+2),
        // already 2026-03-03's evening there, and still 2026-03-03 in UTC.
        const late = await seedMeal(ALICE, {
            loggedAt: "2026-03-03T21:30:00.000Z",
            calories: 1980,
        });
        // 22:30 UTC = 00:30 on 2026-03-04 in Kyiv: the next local day.
        const after = await seedMeal(ALICE, {
            loggedAt: "2026-03-03T22:30:00.000Z",
            calories: 300,
        });
        const { todayView: day } = await todayOf(ALICE, { date: "2026-03-03" });
        expect(day.date).toBe("2026-03-03");
        expect(day.meals.flatMap((g) => g.rows.map((r) => r.mealId))).toEqual([
            late,
        ]);
        expect(day.week.dots.find((d) => d.date === "2026-03-03")?.state).toBe(
            "hit",
        );
        const { todayView: next } = await todayOf(ALICE, {
            date: "2026-03-04",
        });
        expect(next.meals.flatMap((g) => g.rows.map((r) => r.mealId))).toEqual([
            after,
        ]);
    });

    test("a multi-item meal surfaces one grouped row", async () => {
        const today = utcToday();
        const mealId = await seedMeal(ALICE, {
            loggedAt: noon(today),
            mealType: "breakfast",
            description: "Oats and berries",
            calories: 240,
        });
        const { sql } = getCtx();
        for (const [i, label] of ["Oats", "Berries"].entries()) {
            await sql`
                insert into public.meal_items (
                    meal_id, user_id, household_id, label, amount, unit, grams,
                    calories, sort_order
                )
                values (
                    ${mealId}, ${ALICE}, ${householdId}, ${label}, ${50}, ${"g"},
                    ${50}, ${120}, ${i}
                )
            `;
        }
        const { todayView } = await todayOf(ALICE);
        expect(todayView.meals).toHaveLength(1);
        expect(todayView.meals[0]!.rows).toHaveLength(1);
        expect(todayView.meals[0]!.rows[0]!.subtitle).toContain("Oats");
    });

    test("the streak counts consecutive logged days ending on today", async () => {
        const today = utcToday();
        for (const back of [2, 1, 0]) {
            await seedMeal(ALICE, { loggedAt: noon(shiftDate(today, -back)) });
        }
        expect((await todayOf(ALICE)).todayView.streak).toBe(3);
    });

    test("the streak ends yesterday when today has nothing logged yet", async () => {
        const today = utcToday();
        for (const back of [3, 2, 1]) {
            await seedMeal(ALICE, { loggedAt: noon(shiftDate(today, -back)) });
        }
        expect((await todayOf(ALICE)).todayView.streak).toBe(3);
    });

    test("yesterday's meals give a copy hint only when viewing today", async () => {
        const today = utcToday();
        await seedMeal(ALICE, {
            loggedAt: noon(shiftDate(today, -1)),
            mealType: "dinner",
            description: "Curry",
            calories: 600,
        });
        const { todayView } = await todayOf(ALICE);
        expect(todayView.yesterdayCopy.dinner?.label).toBe("Curry");
        expect(todayView.yesterdayCopy.dinner?.kcal).toBe(600);

        const past = await todayOf(ALICE, { date: shiftDate(today, -2) });
        expect(past.todayView.yesterdayCopy).toEqual({});
    });

    test("a peer's read-only day has no copy hint", async () => {
        const today = utcToday();
        await seedMeal(BOB, {
            loggedAt: noon(shiftDate(today, -1)),
            description: "Curry",
        });
        const peer = await todayOf(ALICE, { member: BOB });
        expect(peer.readOnly).toBe(true);
        expect(peer.todayView.yesterdayCopy).toEqual({});
        // Bob's own today does have it.
        const own = await todayOf(BOB);
        expect(own.todayView.yesterdayCopy.dinner?.label).toBe("Curry");
    });

    test("keeps the household's notices and the profile's display flags on the view", async () => {
        const { sql } = getCtx();
        await upsertProfile(sql, ALICE, { alcohol_tracking_enabled: true });
        const foodId = await seedFood(sql, householdId, { name: "Milk" });
        const itemId = await seedFridgeItem(
            sql,
            householdId,
            await seedFridgeLocation(sql, householdId),
            foodId,
            { displayName: "Milk", amount: 1, unit: "l" },
        );
        await sql`
            update public.fridge_items set expires_on = ${shiftDate(utcToday(), 1)}
            where id = ${itemId}::uuid
        `;
        const { todayView } = await todayOf(ALICE);
        expect(todayView.notices.map((n) => [n.code, n.subject.id])).toEqual([
            ["fridge.expiring", itemId],
        ]);
        expect(todayView.alcoholTrackingEnabled).toBe(true);
    });

    test("an empty day has no meal groups, no calories and an empty dot", async () => {
        const { todayView } = await todayOf(ALICE);
        expect(todayView.meals).toHaveLength(0);
        expect(todayView.totals.calories).toBeNull();
        expect(todayView.week.dots.some((d) => d.state === "empty")).toBe(true);
    });

    describe_slotSuggestions();

    function describe_slotSuggestions() {
        // Salmon and rice expiring tomorrow and the day after, spinach in a
        // month; one recipe uses the two expiring ones, `extra` more use spinach.
        async function seedKitchen(extra = 0) {
            const { sql } = getCtx();
            const today = utcToday();
            const location = await seedFridgeLocation(sql, householdId);
            const items: Record<string, string> = {};
            const foods: Record<string, string> = {};
            for (const [name, days] of [
                ["Salmon", 1],
                ["Rice", 2],
                ["Spinach", 27],
            ] as const) {
                const foodId = await seedFood(sql, householdId, { name });
                await sql`
                    update public.foods
                    set calories = ${150}, protein_g = ${10}, carbs_g = ${10}, fat_g = ${5}
                    where id = ${foodId}::uuid
                `;
                const itemId = await seedFridgeItem(
                    sql,
                    householdId,
                    location,
                    foodId,
                    { displayName: name, amount: 1000, unit: "g" },
                );
                await sql`
                    update public.fridge_items set expires_on = ${shiftDate(today, days)}
                    where id = ${itemId}::uuid
                `;
                items[name] = itemId;
                foods[name] = foodId;
            }
            const { id: recipeId } = await seedRecipe(sql, householdId, ALICE, {
                name: "Salmon & rice",
                instructions: "Cook.",
                ingredients: [
                    {
                        name: "Salmon",
                        amount: 200,
                        unit: "g",
                        foodId: foods.Salmon,
                    },
                    {
                        name: "Rice",
                        amount: 200,
                        unit: "g",
                        foodId: foods.Rice,
                    },
                ],
            });
            for (let i = 0; i < extra; i++) {
                await seedRecipe(sql, householdId, ALICE, {
                    name: `Extra ${i}`,
                    instructions: "Cook.",
                    ingredients: [
                        {
                            name: "Spinach",
                            amount: 200,
                            unit: "g",
                            foodId: foods.Spinach,
                        },
                    ],
                });
            }
            return { recipeId, items };
        }

        test("an empty slot gets a fitting recipe that names the expiring items it uses", async () => {
            const { recipeId, items } = await seedKitchen();
            const { todayView } = await todayOf(ALICE);
            expect(todayView.slotSuggestions.dinner).toEqual([
                expect.objectContaining({
                    recipeId,
                    usesExpiring: [
                        expect.objectContaining({ id: items.Salmon }),
                        expect.objectContaining({ id: items.Rice }),
                    ],
                }),
            ]);
            expect(Object.keys(todayView.slotSuggestions).sort()).toEqual([
                "breakfast",
                "dinner",
                "lunch",
                "snack",
            ]);
        });

        test("a slot with a meal gets no suggestion", async () => {
            await seedKitchen();
            await seedMeal(ALICE, {
                loggedAt: noon(utcToday()),
                mealType: "lunch",
                calories: 300,
            });
            const { todayView } = await todayOf(ALICE);
            expect(todayView.slotSuggestions.lunch).toBeUndefined();
            expect(todayView.slotSuggestions.dinner).toBeDefined();
        });

        test("no calorie goal, a past day or a peer's day gets no suggestions", async () => {
            await seedKitchen();
            const past = await todayOf(ALICE, {
                date: shiftDate(utcToday(), -1),
            });
            expect(past.todayView.slotSuggestions).toEqual({});
            await upsertNutritionGoals(getCtx().sql, BOB, {
                daily_calories: 2000,
            });
            const peer = await todayOf(ALICE, { member: BOB });
            expect(peer.todayView.slotSuggestions).toEqual({});
            await getCtx().sql`
                update public.nutrition_goals set daily_calories = null
                where user_id = ${ALICE}
            `;
            const noGoal = await todayOf(ALICE);
            expect(noGoal.todayView.slotSuggestions).toEqual({});
        });

        test("recipes cost no extra api calls however many there are", async () => {
            async function callsFor(extra: number): Promise<string[]> {
                await getCtx().truncateAll();
                ({ userId: ALICE, householdId } = await seedHousehold(
                    getCtx().sql,
                ));
                await upsertNutritionGoals(getCtx().sql, ALICE, {
                    daily_calories: 2000,
                });
                await seedKitchen(extra);
                const calls: string[] = [];
                setApiFetchForTests((async (input, init) => {
                    const req =
                        typeof input === "string"
                            ? new Request(input, init)
                            : new Request(input as Request, init);
                    calls.push(`${req.method} ${new URL(req.url).pathname}`);
                    return fetch(req);
                }) as typeof fetch);
                try {
                    await todayOf(ALICE);
                } finally {
                    setApiFetchForTests(null);
                }
                return calls.sort();
            }
            const one = await callsFor(0);
            const many = await callsFor(40);
            expect(many).toEqual(one);
            expect(
                one.filter((c) => c === "GET /api/v1/views/app-pages/shell"),
            ).toHaveLength(1);
        });
    }
});
