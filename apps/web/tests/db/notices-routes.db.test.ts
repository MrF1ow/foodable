// The one-tap notice routes (`/notices/:code/act`, `/notices/dismiss`) through
// the web in front of the real api, on a test database: Eggs running low (a
// usual with nothing in stock), Flour missing for tomorrow's pre-logged
// pancakes, and a weigh-in ten days old.
import { beforeEach, describe, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import {
    seedFood,
    seedHousehold,
    seedMember,
    seedRecipe,
} from "../support/fixtures.js";
import { shiftDate, utcToday } from "../support/days.js";
import { useRealApi } from "../support/web-db.js";
import {
    decodeToastFlash,
    readToastCookie,
    TOAST_COOKIE,
} from "../../src/web/components/toast.js";
import { parseNoticeBack } from "../../src/web/routes/notices.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

const ONE_TAP = [
    "grocery.running_low",
    "plan.missing_ingredient",
    "nutrition.weigh_in_due",
];

describeDb(realApiAvailable, "one-tap notice routes", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let MIA: string;
    let householdId: string;

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql));
        MIA = await seedMember(sql, householdId, { displayName: "Mia" });
    });

    async function post(
        path: string,
        fields: Record<string, string>,
        who = ALICE,
    ) {
        return app.request(`http://x${path}`, {
            method: "POST",
            headers: {
                cookie: await web.cookieOf(who),
                "content-type": "application/x-www-form-urlencoded",
            },
            body: new URLSearchParams(fields).toString(),
        });
    }

    function toastOf(res: Response) {
        const cookie = res.headers
            .getSetCookie()
            .map((h) => h.split(";")[0] ?? "")
            .find((h) => h.startsWith(`${TOAST_COOKIE}=`));
        return cookie ? decodeToastFlash(readToastCookie(cookie) ?? "") : null;
    }

    /** The one-tap notices the household's pages show now. */
    async function open(): Promise<
        {
            code: string;
            subject: { id: string };
            params: Record<string, unknown>;
        }[]
    > {
        const view = await web.as(
            ALICE,
            "GET",
            "/api/v1/views/app-pages/shell",
        );
        return view.page.notices.filter((n: { code: string }) =>
            ONE_TAP.includes(n.code),
        );
    }

    async function lines() {
        const rows: any[] = await getCtx().sql`
            select household_id::text as household_id, food_id::text as food_id,
                amount::float8 as amount, unit, source
            from public.grocery_lines order by created_at
        `;
        return rows;
    }

    const dismissals = async (hh = householdId) =>
        getCtx()
            .sql`select code from public.notice_dismissals where household_id = ${hh}`;

    async function store(hh = householdId, who = ALICE) {
        if (hh === householdId) {
            await web.as(who, "POST", "/api/v1/kitchen/stores", {
                name: "Safeway",
            });
            return;
        }
        await getCtx().sql`
            insert into public.grocery_stores (household_id, name, sort_order)
            values (${hh}, ${"Safeway"}, ${0})
        `;
    }

    /** Eggs: a usual restocked when low (below 4), 12 at a time, none in stock. */
    async function eggsLow(hh = householdId): Promise<string> {
        const { sql } = getCtx();
        const id = await seedFood(sql, hh, { name: "Eggs" });
        await sql`
            update public.foods set default_unit = ${"each"}, restock_when_low = true,
                usual_amount = ${12}, usual_unit = ${"each"}, restock_low_level = ${4},
                usual_added_at = now()
            where id = ${id}::uuid
        `;
        return id;
    }

    async function seed(hh = householdId): Promise<string> {
        await store(hh);
        return eggsLow(hh);
    }

    /** The Monday of the week `day` is in: the key a missing-food dismissal is filed under. */
    const weekOf = (day: string) => {
        const weekday = new Date(`${day}T00:00:00Z`).getUTCDay();
        return `week:${shiftDate(day, -((weekday + 6) % 7))}`;
    };

    /** Pancakes pre-logged for Alice tomorrow, 250 g of Flour that is not in the house. */
    async function logFlour() {
        const { sql } = getCtx();
        const recipe = await seedRecipe(sql, householdId, ALICE, {
            name: "Pancakes",
            yieldPortions: 2,
            instructions: "Mix and fry.",
            ingredients: [{ name: "Flour", amount: 250, unit: "g" }],
        });
        const [flour] = await sql`
            select food_id::text as id from public.recipe_ingredients
            where recipe_id = ${recipe.id}::uuid
        `;
        const logged = await web.as(
            ALICE,
            "POST",
            `/api/v1/recipes/recipes/${recipe.id}/log`,
            {
                date: shiftDate(utcToday(), 1),
                meal_type: "dinner",
                people: [{ member_id: ALICE, portions: 2 }],
                submit_key: "notices-routes",
            },
        );
        return {
            flour: flour.id as string,
            week: weekOf(utcToday()),
            mealIds: logged.meal_ids as string[],
        };
    }

    /** Alice last weighed in ten days ago; the day is the notice's related id. */
    async function weighedLongAgo(): Promise<string> {
        const day = shiftDate(utcToday(), -10);
        await getCtx().sql`
            insert into public.weight_log (user_id, weight_g, logged_at)
            values (${ALICE}::uuid, ${70_000}, ${`${day}T12:00:00Z`})
        `;
        return day;
    }

    describe("act", () => {
        test("running low: Add puts the usual on the list and goes back to the page", async () => {
            const eggs = await seed();
            const res = await post("/notices/grocery.running_low/act", {
                subject_id: eggs,
                back: "/kitchen/usuals",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/kitchen/usuals");
            expect(toastOf(res)).toBeNull();
            expect((await lines()).map((l) => [l.food_id, l.source])).toEqual([
                [eggs, "restock"],
            ]);
            expect(await open()).toEqual([]);
        });

        test("running low: a second tap is idempotent and says nothing", async () => {
            const eggs = await seed();
            const fields = { subject_id: eggs, back: "/kitchen/fridge" };
            await post("/notices/grocery.running_low/act", fields);
            const again = await post(
                "/notices/grocery.running_low/act",
                fields,
            );
            expect(again.status).toBe(303);
            expect(again.headers.get("location")).toBe("/kitchen/fridge");
            expect(toastOf(again)).toBeNull();
            expect(await lines()).toHaveLength(1);
        });

        test("running low: a stale tap (the usual is no longer low) writes nothing", async () => {
            const eggs = await seed();
            const location = await web.as(
                ALICE,
                "POST",
                "/api/v1/kitchen/fridge-locations",
                {
                    name: "Fridge",
                },
            );
            await web.as(ALICE, "POST", "/api/v1/kitchen/fridge-items", {
                kind: "food",
                food_id: eggs,
                amount: 11,
                unit: "each",
                location_id: location.id,
            });
            const res = await post("/notices/grocery.running_low/act", {
                subject_id: eggs,
                back: "/",
            });
            expect(res.status).toBe(303);
            expect(toastOf(res)).toBeNull();
            expect(await lines()).toEqual([]);
        });

        test("plan missing: Add puts only that food on the list, never an amount from the form", async () => {
            await seed();
            const { flour } = await logFlour();
            const res = await post("/notices/plan.missing_ingredient/act", {
                subject_id: flour,
                back: "/recipes",
                amount: "999",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/recipes");
            expect(toastOf(res)).toBeNull();
            expect(
                (await lines()).map((l) => [
                    l.food_id,
                    l.amount,
                    l.unit,
                    l.source,
                ]),
            ).toEqual([[flour, 250, "g", "plan"]]);
            const again = await post("/notices/plan.missing_ingredient/act", {
                subject_id: flour,
                back: "/recipes",
            });
            expect(toastOf(again)).toBeNull();
            expect(await lines()).toHaveLength(1);
        });

        test("plan missing: a meal deleted since the page was drawn is a stale tap", async () => {
            await seed();
            const { flour, mealIds } = await logFlour();
            await getCtx()
                .sql`delete from public.meals where id = any(${mealIds}::uuid[])`;
            const res = await post("/notices/plan.missing_ingredient/act", {
                subject_id: flour,
                back: "/recipes",
            });
            expect(res.status).toBe(303);
            expect(toastOf(res)).toBeNull();
            expect(await lines()).toEqual([]);
        });

        test("another household's food id writes nothing for either household", async () => {
            await seed();
            const { householdId: otherHh } = await seedHousehold(getCtx().sql);
            const theirs = await seed(otherHh);
            const res = await post("/notices/grocery.running_low/act", {
                subject_id: theirs,
                back: "/",
            });
            expect(res.status).toBe(303);
            expect(toastOf(res)).toBeNull();
            expect(await lines()).toEqual([]);
            const dismissed = await post("/notices/dismiss", {
                code: "plan.missing_ingredient",
                subject_kind: "food",
                subject_id: theirs,
                related_id: crypto.randomUUID(),
                back: "/",
            });
            expect(dismissed.status).toBe(303);
            expect(toastOf(dismissed)).toBeNull();
            expect(await dismissals(otherHh)).toHaveLength(0);
            expect(await dismissals()).toHaveLength(0);
        });

        test("with no store yet the person is told, and nothing is written", async () => {
            const eggs = await eggsLow();
            const res = await post("/notices/grocery.running_low/act", {
                subject_id: eggs,
                back: "/",
            });
            expect(res.status).toBe(303);
            expect(toastOf(res)?.key).toBe("notice.error");
            expect(await lines()).toEqual([]);
        });

        test("the weigh-in reminder has no act route (the sheet is on the page)", async () => {
            await weighedLongAgo();
            const res = await post("/notices/nutrition.weigh_in_due/act", {
                subject_id: ALICE,
                back: "/",
            });
            expect(res.status).toBe(404);
        });

        test("a return path that is not one of the app's pages falls back to Today", async () => {
            const eggs = await seed();
            for (const back of ["https://evil.example", "//evil.example", ""]) {
                const res = await post("/notices/grocery.running_low/act", {
                    subject_id: eggs,
                    back,
                });
                expect(res.status).toBe(303);
                expect(res.headers.get("location")).toBe("/");
            }
        });
    });

    describe("dismiss", () => {
        test("what the pre-logged meals are missing goes away; the inbox's codes are refused here", async () => {
            const eggs = await seed();
            const { flour, week } = await logFlour();
            const lastWeighedOn = await weighedLongAgo();
            expect((await open()).map((n) => n.code).sort()).toEqual([
                "grocery.running_low",
                "nutrition.weigh_in_due",
                "plan.missing_ingredient",
            ]);
            const res = await post("/notices/dismiss", {
                code: "plan.missing_ingredient",
                subject_kind: "food",
                subject_id: flour,
                related_id: week,
                back: "/recipes",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/recipes");
            expect(toastOf(res)).toBeNull();
            // The inbox carries these two: it is where they are dismissed.
            for (const [code, kind, id, related] of [
                ["grocery.running_low", "food", eggs, ""],
                ["nutrition.weigh_in_due", "member", ALICE, lastWeighedOn],
            ] as const) {
                const refused = await post("/notices/dismiss", {
                    code,
                    subject_kind: kind,
                    subject_id: id,
                    related_id: related,
                    back: "/recipes",
                });
                expect(refused.status).toBe(303);
                expect(toastOf(refused)?.key).toBe("notice.error");
            }
            expect((await open()).map((n) => n.code).sort()).toEqual([
                "grocery.running_low",
                "nutrition.weigh_in_due",
            ]);
            expect(await dismissals()).toHaveLength(1);
        });

        test("a member's hand-made POST with an inbox code is refused, and the household's inbox is unchanged", async () => {
            const eggs = await seed();
            const [low] = (await open()).filter(
                (n) => n.code === "grocery.running_low",
            );
            const inboxRow = async () => {
                const [row] = await getCtx().sql`
                    select dismissed_at, resolved_at from public.notifications
                    where recipient_user_id = ${ALICE} and kind = 'running_low'
                `;
                return row;
            };
            const before = await inboxRow();
            expect(before).toEqual({ dismissed_at: null, resolved_at: null });
            const res = await post(
                "/notices/dismiss",
                {
                    code: "grocery.running_low",
                    subject_kind: "food",
                    subject_id: eggs,
                    related_id: String(low!.params.dismissScope ?? ""),
                    back: "/",
                },
                MIA,
            );
            expect(res.status).toBe(303);
            expect(toastOf(res)?.key).toBe("notice.error");
            expect(await dismissals()).toHaveLength(0);
            expect(await inboxRow()).toEqual(before);
        });

        test("a member can't dismiss what the pre-logged meals are missing for the household, but Add still works", async () => {
            const { flour, week } = await logFlour();
            const res = await post(
                "/notices/dismiss",
                {
                    code: "plan.missing_ingredient",
                    subject_kind: "food",
                    subject_id: flour,
                    related_id: week,
                    back: "/recipes",
                },
                MIA,
            );
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/recipes");
            const toast = toastOf(res);
            expect(toast?.key).toBe("notice.error");
            expect(toast?.params?.message).toBe(
                "Only the household owner or an admin can do that.",
            );
            expect(await dismissals()).toHaveLength(0);
            expect((await open()).map((n) => n.code)).toEqual([
                "plan.missing_ingredient",
            ]);
            await store();
            const add = await post(
                "/notices/plan.missing_ingredient/act",
                { subject_id: flour, back: "/recipes" },
                MIA,
            );
            expect(add.status).toBe(303);
            expect(await open()).toEqual([]);
        });

        test("a second tap is idempotent, and one that is not open says nothing", async () => {
            const { flour, week } = await logFlour();
            const fields = {
                code: "plan.missing_ingredient",
                subject_kind: "food",
                subject_id: flour,
                related_id: week,
                back: "/",
            };
            await post("/notices/dismiss", fields);
            const again = await post("/notices/dismiss", fields);
            expect(again.status).toBe(303);
            expect(await dismissals()).toHaveLength(1);
            const unknown = await post("/notices/dismiss", {
                ...fields,
                subject_id: crypto.randomUUID(),
            });
            expect(unknown.status).toBe(303);
            expect(toastOf(unknown)).toBeNull();
            expect(await dismissals()).toHaveLength(1);
        });

        test("a notice that cannot be dismissed says why, not that it is taken care of", async () => {
            const res = await post("/notices/dismiss", {
                code: "grocery.allergen",
                subject_kind: "grocery_line",
                subject_id: crypto.randomUUID(),
                related_id: "",
                back: "/",
            });
            expect(res.status).toBe(303);
            const toast = toastOf(res);
            expect(toast?.key).toBe("notice.error");
            expect(toast?.params?.message).toBe(
                "This notice can't be dismissed; fix the cause instead.",
            );
        });

        test("from Recipes it dismisses and goes back to Recipes", async () => {
            const { flour, week } = await logFlour();
            const res = await post("/notices/dismiss", {
                code: "plan.missing_ingredient",
                subject_kind: "food",
                subject_id: flour,
                related_id: week,
                back: "/recipes",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/recipes");
            expect(toastOf(res)).toBeNull();
            expect(await dismissals()).toHaveLength(1);
            expect(await open()).toEqual([]);
        });
    });

    describe("where a tap goes back to", () => {
        test("an act or dismiss from another day of Today comes back to that day", async () => {
            const eggs = await seed();
            const res = await post("/notices/grocery.running_low/act", {
                subject_id: eggs,
                back: "/?date=2026-11-03",
            });
            expect(res.headers.get("location")).toBe("/?date=2026-11-03");
            const { flour, week } = await logFlour();
            const dismissed = await post("/notices/dismiss", {
                code: "plan.missing_ingredient",
                subject_kind: "food",
                subject_id: flour,
                related_id: week,
                back: "/?date=2026-11-03",
            });
            expect(dismissed.headers.get("location")).toBe("/?date=2026-11-03");
            for (const back of [
                "/?date=nope",
                "/?date=2026-11-03&x=1",
                "/?x=1",
            ]) {
                const bad = await post("/notices/dismiss", {
                    code: "plan.missing_ingredient",
                    subject_kind: "food",
                    subject_id: flour,
                    related_id: week,
                    back,
                });
                expect(bad.headers.get("location")).toBe("/");
            }
        });

        test("the Needs attention page's return path is gone: a back to it falls back to Today", async () => {
            const eggs = await seed();
            const res = await post("/notices/grocery.running_low/act", {
                subject_id: eggs,
                back: "/needs-attention",
            });
            expect(res.headers.get("location")).toBe("/");
            const { flour, week } = await logFlour();
            const dismissed = await post("/notices/dismiss", {
                code: "plan.missing_ingredient",
                subject_kind: "food",
                subject_id: flour,
                related_id: week,
                back: "/needs-attention",
            });
            expect(dismissed.headers.get("location")).toBe("/");
        });
    });
});

describe("parseNoticeBack", () => {
    test("keeps a real Today date; the retired Needs attention page falls back to Today", () => {
        expect(parseNoticeBack("/needs-attention")).toBe("/");
        expect(parseNoticeBack("/?date=2026-11-03")).toBe("/?date=2026-11-03");
        for (const bad of [
            "/?date=2026-02-31",
            "/?date=nope",
            "/?date=2026-11-03&x=1",
            "/x?date=2026-11-03",
            "//?date=2026-11-03",
        ]) {
            expect(parseNoticeBack(bad)).toBe("/");
        }
    });

    test("only ever returns one of the app's pages", () => {
        expect(parseNoticeBack("/kitchen/usuals")).toBe("/kitchen/usuals");
        expect(parseNoticeBack("/recipes")).toBe("/recipes");
        for (const bad of [
            "https://evil.example",
            "//evil.example",
            "/settings",
            "",
            undefined,
        ]) {
            expect(parseNoticeBack(bad)).toBe("/");
        }
    });
});
