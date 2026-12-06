// Two tabs and double clicks on the Today and Log forms (P18): a seeded random
// mix of 2 to 6 forms sent at once, round after round, through the web in
// front of the real api. No answer may be a 5xx or a "Try again" (TS let every
// one of these through), no write may be lost or doubled where TS kept one,
// and the stock ledger stays whole.
import { afterAll, beforeAll, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import { seedHousehold, seedMember } from "../support/fixtures.js";
import { ledgerMismatches } from "../support/ledger.js";
import { startRealApi, type RealApi } from "../support/real-api.js";

process.env.OAUTH_CLIENT_ID ||= "test-client";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";
process.env.SESSION_SECRET ||= "test-session-secret-0123456789abcdef";

const { app } = await import("../../src/index.js");

const FORM = { "content-type": "application/x-www-form-urlencoded" };
const TRY_AGAIN = "Someone else changed this at the same time. Try again.";
const SEED = 0x5eed18;
const ROUNDS = 24;

function rng(seed: number): () => number {
    let s = seed >>> 0;
    return () => {
        s = (Math.imul(s, 1664525) + 1013904223) >>> 0;
        return s / 4294967296;
    };
}

describeDb(realApiAvailable, "Today and Log forms at once", (getCtx) => {
    let api: RealApi;
    let owner: string;
    let member: string;
    let householdId: string;
    let egg: string;
    const cookies = new Map<string, string>();

    beforeAll(async () => {
        api = await startRealApi({
            databaseUrl: getCtx().pg.url,
            env: { FOODABLE_FLAGS: "off-lookups:off" },
        });
    }, 120_000);

    afterAll(async () => {
        await api?.stop();
    });

    // Seeded once: the rounds below are one test each and run on in order,
    // each on the rows the rounds before it left.
    beforeAll(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: owner, householdId } = await seedHousehold(sql));
        member = await seedMember(sql, householdId, { displayName: "Bob" });
        egg = crypto.randomUUID();
        await sql`
            insert into public.foods (
                id, household_id, kind, name, normalized_name, default_unit,
                grams_per_each, calories, protein_g, allergens
            )
            values (
                ${egg}, ${householdId}, ${"food"}, ${"Egg"}, ${"egg"}, ${"each"},
                ${50}, ${160}, ${12}, ${sql.array([], "text")}
            )
        `;
        const [loc] = await sql`
            insert into public.fridge_locations (household_id, name, sort_order)
            values (${householdId}, ${"Fridge"}, ${0}) returning id::text as id
        `;
        cookies.clear();
        const res = await post(owner, "/kitchen/fridge/items", {
            location_id: loc.id as string,
            kind: "food",
            food_id: egg,
            qty_amount: "12",
            qty_unit: "each",
        });
        expect(res.status).toBe(303);
    });

    async function cookieOf(userId: string): Promise<string> {
        let cookie = cookies.get(userId);
        if (!cookie) {
            cookie = await api.signIn(userId);
            cookies.set(userId, cookie);
        }
        return cookie;
    }

    async function post(
        userId: string,
        path: string,
        form: Record<string, string> = {},
    ): Promise<{ status: number; html: string; path: string }> {
        const res = await app.request(`http://x${path}`, {
            method: "POST",
            headers: { ...FORM, cookie: await cookieOf(userId) },
            body: new URLSearchParams(form).toString(),
        });
        return { status: res.status, html: await res.text(), path };
    }

    async function get(
        userId: string,
        path: string,
    ): Promise<{ status: number; html: string; path: string }> {
        const res = await app.request(`http://x${path}`, {
            headers: { cookie: await cookieOf(userId) },
        });
        return { status: res.status, html: await res.text(), path };
    }

    async function count(table: string, userId: string): Promise<number> {
        const [row] = await getCtx().sql.unsafe(
            `select count(*)::int as n from public.${table} where user_id = $1`,
            [userId],
        );
        return row.n as number;
    }

    async function aMeal(
        userId: string,
    ): Promise<{ id: string; itemId: string; description: string }> {
        const description = `Meal ${crypto.randomUUID().slice(0, 8)}`;
        const res = await api.call(
            await cookieOf(userId),
            "POST",
            "/api/v1/nutrition/meals",
            {
                meal_type: "lunch",
                logged_at: "2026-03-01T12:00:00.000Z",
                description,
                items: [{ food_id: egg, amount: 1, unit: "each" }],
            },
        );
        expect(res.status).toBe(201);
        return {
            id: res.json.meal.id,
            itemId: res.json.meal.items[0].id,
            description,
        };
    }

    async function aNotification(userId: string): Promise<string> {
        await post(userId, "/settings/notifications", {
            kind: "recipe_changes",
            enabled: "true",
            return: "/settings/notifications",
        });
        const [row] = await getCtx().sql`
            insert into public.notifications (
                household_id, recipient_user_id, kind, bucket, source, notice_key, payload
            )
            values (
                ${householdId}, ${userId}, ${"recipe_changes"}, ${"household"},
                ${"event"}, ${`recipe_changes:${crypto.randomUUID()}`}, ${{ recipe_name: "Chili" }}
            )
            returning id::text as id
        `;
        return row.id as string;
    }

    type Check = () => Promise<void>;
    type Form = (who: string) => Promise<{
        send: () => Promise<{ status: number; html: string; path: string }>;
        check?: Check;
    }>;

    const FORMS: Record<string, Form> = {
        // Each tap of Log writes a meal, as TS did (it keys on the moment).
        log: async (who) => {
            const before = await count("meals", who);
            return {
                send: () =>
                    post(who, "/log", {
                        food_id: egg,
                        amount: "1",
                        unit: "each",
                        meal_type: "snack",
                        display_name: "Egg",
                        return_to: "/",
                    }),
                check: async () => {
                    expect(await count("meals", who)).toBeGreaterThan(before);
                },
            };
        },
        quick: async (who) => ({
            send: () =>
                post(who, "/log/quick", {
                    calories: "120",
                    meal_type: "snack",
                    description: "Bar",
                    return_to: "/",
                }),
        }),
        water: async (who) => {
            const before = await count("water_log", who);
            return {
                send: () =>
                    post(who, "/log/water", {
                        amount_ml: "250",
                        return_to: "/",
                    }),
                check: async () => {
                    expect(await count("water_log", who)).toBeGreaterThan(
                        before,
                    );
                },
            };
        },
        weight: async (who) => ({
            send: () =>
                post(who, "/log/weight", {
                    weight: "70",
                    unit: "kg",
                    return_to: "/",
                }),
        }),
        // A double tap on one rendered Again: the same key, one meal.
        againTwice: async (who) => {
            const meal = await aMeal(who);
            const key = crypto.randomUUID();
            const tap = () =>
                post(who, `/meals/${meal.id}/again`, {
                    return_to: "/",
                    submit_key: key,
                });
            return {
                send: async () => {
                    const [a, b] = await Promise.all([tap(), tap()]);
                    return b.status >= 500 ? b : a;
                },
                check: async () => {
                    // The copy carries the same item; the description may be
                    // rebuilt from it, so count the meals of that one meal's
                    // logged figures and items instead.
                    const copies = await getCtx().sql`
                        select 1 from public.meals m
                        where m.user_id = ${who}
                          and (m.id = ${meal.id} or m.idempotency_key like ${`%${key}%`})
                    `;
                    expect(copies).toHaveLength(2);
                },
            };
        },
        edit: async (who) => {
            const meal = await aMeal(who);
            return {
                send: () =>
                    post(who, `/meals/${meal.id}/edit`, {
                        meal_type: "dinner",
                        logged_time: "12:00",
                        date: "2026-03-01",
                        [`item_amount_${meal.itemId}`]: "2",
                        return_to: "/",
                    }),
            };
        },
        // Two tabs edit one meal: both saves land, the meal is one of them.
        editTwice: async (who) => {
            const meal = await aMeal(who);
            const save = (n: string) =>
                post(who, `/meals/${meal.id}/edit`, {
                    meal_type: "dinner",
                    logged_time: "12:00",
                    date: "2026-03-01",
                    [`item_amount_${meal.itemId}`]: n,
                    return_to: "/",
                });
            return {
                send: async () => {
                    const [a, b] = await Promise.all([save("2"), save("3")]);
                    return b.status !== 303 ? b : a;
                },
                check: async () => {
                    const [row] = await getCtx().sql`
                        select count(*)::int as n from public.meal_items where meal_id = ${meal.id}
                    `;
                    expect(row.n).toBe(1);
                },
            };
        },
        deleteTwice: async (who) => {
            const meal = await aMeal(who);
            const del = () =>
                post(who, `/meals/${meal.id}/delete`, { return_to: "/" });
            return {
                send: async () => {
                    const [a, b] = await Promise.all([del(), del()]);
                    // One delete wins; the other finds nothing (404), as TS answered.
                    const statuses = [a.status, b.status].sort();
                    expect(statuses[0]).toBe(303);
                    expect([303, 404]).toContain(statuses[1]!);
                    return a.status === 303 ? a : b;
                },
                check: async () => {
                    const rows = await getCtx()
                        .sql`select 1 from public.meals where id = ${meal.id}`;
                    expect(rows).toHaveLength(0);
                },
            };
        },
        dismissAndSnooze: async (who) => {
            const id = await aNotification(who);
            return {
                send: async () => {
                    const [a, b] = await Promise.all([
                        post(who, `/notifications/${id}/dismiss`, {
                            scope: "me",
                        }),
                        post(who, `/notifications/${id}/snooze`, {
                            until: "tomorrow",
                        }),
                    ]);
                    return a.status !== 303 ? a : b;
                },
                check: async () => {
                    const [row] = await getCtx().sql`
                        select dismissed_at, snoozed_until from public.notifications where id = ${id}
                    `;
                    expect(row.dismissed_at).not.toBeNull();
                    expect(row.snoozed_until).not.toBeNull();
                },
            };
        },
        inbox: async (who) => ({ send: () => get(who, "/notifications") }),
        exportTwice: async (who) => ({
            send: async () => {
                const [a, b] = await Promise.all([
                    post(who, "/settings/export"),
                    post(who, "/settings/export"),
                ]);
                return b.status >= 500 ? b : a;
            },
        }),
    };

    const random = rng(SEED);
    const names = Object.keys(FORMS);
    const statuses: Record<string, number[]> = {};
    let fiveXx = 0;
    let tryAgain = 0;
    for (let round = 0; round < ROUNDS; round++) {
        test(`round ${round + 1}: a seeded mix of 2 to 6 forms at once, the ledger whole`, async () => {
            const n = 2 + Math.floor(random() * 5);
            const picked = Array.from(
                { length: n },
                () => names[Math.floor(random() * names.length)]!,
            );
            const prepared = await Promise.all(
                picked.map((name) =>
                    FORMS[name]!(random() < 0.5 ? owner : member),
                ),
            );
            const answers = await Promise.all(prepared.map((p) => p.send()));
            answers.forEach((res, i) => {
                (statuses[picked[i]!] ??= []).push(res.status);
                if (res.status >= 500) fiveXx++;
                if (res.html.includes(TRY_AGAIN)) tryAgain++;
            });
            for (const p of prepared) await p.check?.();
            expect(await ledgerMismatches(getCtx().sql, householdId)).toEqual(
                [],
            );
        });
    }

    test("across every round: no 5xx, nothing lost, no Try again", () => {
        expect({ fiveXx, tryAgain }).toEqual({ fiveXx: 0, tryAgain: 0 });
        for (const [name, list] of Object.entries(statuses)) {
            for (const status of list) {
                expect(
                    [200, 303, 400, 429].includes(status)
                        ? "ok"
                        : `${name}:${status}`,
                ).toBe("ok");
            }
        }
        expect(Object.values(statuses).flat().length).toBeGreaterThan(ROUNDS);
    });
});
