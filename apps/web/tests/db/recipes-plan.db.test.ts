// The week plan through the web in front of the real api: planning a recipe,
// moving and removing a plan or a day of a repeat, what the forms say when a
// day is taken, a recipe's ingredient and the week's missing foods on the
// list, and This week on the pages. The plan sheet's edits are in
// recipes-plan-edit.db.test.ts, the missing sheet's ticks in
// recipes-plan-missing.db.test.ts.
import { beforeEach, describe, expect, test } from "bun:test";
import { Context } from "hono";
import { describeDb, realApiAvailable } from "../support/db.js";
import {
    seedFood,
    seedHousehold,
    seedMember,
    seedRecipe,
} from "../support/fixtures.js";
import { addPlan, addRule, listPlans, shiftDate } from "../support/plans.js";
import { useRealApi } from "../support/web-db.js";
import {
    decodeToastFlash,
    readToastCookie,
    TOAST_COOKIE,
} from "../../src/web/components/toast.js";
import { PLAN_UNKNOWN_LINE_NOTE } from "../../src/copy/toasts.js";
import { dateInTz } from "../../src/view/lib/tz.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");
const { renderRecipesListPage } = await import("../../src/web/loaders.js");
const { planDayLabel } = await import("../../src/web/pages/v2/recipes-plan.js");

function toastOf(res: Response) {
    const cookie = res.headers
        .getSetCookie()
        .map((h) => h.split(";")[0] ?? "")
        .find((h) => h.startsWith(`${TOAST_COOKIE}=`));
    return cookie ? decodeToastFlash(readToastCookie(cookie) ?? "") : null;
}

type Res = {
    status: number;
    location: string | null;
    html: string;
    toast: ReturnType<typeof toastOf>;
};

describeDb(realApiAvailable, "the week plan", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let BOB: string;
    let householdId: string;
    let recipeId: string;
    let flour: string;
    let pantry: string;
    let zone = "UTC";
    const sql = () => getCtx().sql;
    const today = () => dateInTz(new Date(), zone);

    beforeEach(async () => {
        zone = "UTC";
        await getCtx().truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql()));
        BOB = await seedMember(sql(), householdId, { displayName: "Bob" });
        flour = await seedFood(sql(), householdId, { name: "Flour" });
        await sql()`
            update public.foods set default_unit = 'g', calories = 364, protein_g = 10,
                carbs_g = 76, fat_g = 1
            where id = ${flour}::uuid
        `;
        ({ id: recipeId } = await seedRecipe(sql(), householdId, ALICE, {
            name: "Pancakes",
            yieldPortions: 2,
            ingredients: [{ name: "Flour", amount: 100, unit: "g" }],
        }));
        pantry = (
            await web.as(ALICE, "POST", "/api/v1/kitchen/fridge-locations", {
                name: "Pantry",
            })
        ).id;
        await web.as(ALICE, "POST", "/api/v1/kitchen/fridge-items", {
            kind: "food",
            food_id: flour,
            amount: 500,
            unit: "g",
            location_id: pantry,
        });
    });

    async function setZone(tz: string) {
        zone = tz;
        await sql()`
            insert into public.profiles (user_id, timezone) values (${ALICE}, ${tz})
            on conflict (user_id) do update set timezone = excluded.timezone
        `;
    }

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
        body: Record<string, string> | string[][] = {},
        who = ALICE,
    ): Promise<Res> {
        const res = await app.request(`http://x${path}`, {
            method: "POST",
            headers: {
                cookie: await web.cookieOf(who),
                "content-type": "application/x-www-form-urlencoded",
            },
            body: new URLSearchParams(
                body as Record<string, string> | [string, string][],
            ).toString(),
        });
        return {
            status: res.status,
            location: res.headers.get("location"),
            html: await res.text(),
            toast: toastOf(res),
        };
    }

    const plan = (body: Record<string, string> | string[][], id = recipeId) =>
        post(`/recipes/${id}/plan`, body);
    const move = (id: string, body: Record<string, string>) =>
        post(`/recipes/plan/${id}/move`, body);
    const remove = (id: string, body: Record<string, string> = {}) =>
        post(`/recipes/plan/${id}/remove`, body);
    const planned = () =>
        listPlans(sql(), householdId, "2000-01-01", "2100-01-01");
    const fortnight = () =>
        listPlans(sql(), householdId, today(), shiftDate(today(), 13));
    const dates = async () => (await fortnight()).map((p) => p.date);
    const oneOff = (
        date: string,
        slot = "dinner",
        servings = 2,
        recipe = recipeId,
    ) =>
        addPlan(sql(), { householdId, recipeId: recipe, date, slot, servings });
    async function repeat(rule: "daily" | "weekly" = "daily") {
        const { id } = await addRule(sql(), {
            householdId,
            recipeId,
            slot: "dinner",
            servings: 2,
            startsOn: today(),
            repeat: rule,
            createdBy: ALICE,
        });
        return {
            ruleId: id,
            dayId: (n: number) => `rule:${id}:${shiftDate(today(), n)}`,
        };
    }
    async function ruleRow(id: string) {
        const [row] = await sql()`
            select servings::float8 as servings, starts_on::text as starts_on, ends_on::text as ends_on,
                skipped_on::text[] as skipped_on, rule, days::int[] as days
            from public.plan_rules where id = ${id}::uuid
        `;
        return row;
    }
    const rules = async () =>
        [
            ...(await sql()`select id::text as id, rule, days::int[] as days, starts_on::text as starts_on, servings::float8 as servings, recipe_id::text as recipe_id from public.plan_rules`),
        ] as {
            id: string;
            rule: string;
            days: number[];
            starts_on: string;
            servings: number;
            recipe_id: string;
        }[];
    const sheetOpen =
        /<dialog[^>]*id="fd-recipe-plan-sheet"[^>]*data-sheet-open-on-load/;

    describe("planning a recipe", () => {
        test("plans it on a day and slot with its servings, and the page shows the day", async () => {
            expect((await get(`/recipes/${recipeId}`)).html).not.toContain(
                "fd-recipe-planned",
            );
            const day = shiftDate(today(), 2);
            const res = await plan({ date: day, slot: "lunch", servings: "3" });
            expect([res.status, res.location, res.toast]).toEqual([
                303,
                `/recipes/${recipeId}`,
                null,
            ]);
            expect(await planned()).toMatchObject([
                {
                    householdId,
                    recipeId,
                    date: day,
                    slot: "lunch",
                    servings: 3,
                    createdBy: ALICE,
                },
            ]);
            const page = (await get(`/recipes/${recipeId}`)).html;
            expect(page).toContain("fd-recipe-planned");
            expect(page).toContain(`Planned · ${planDayLabel(day)} · lunch`);
        });

        test("naming people plans their saved portions, not the servings sent", async () => {
            await sql()`
                insert into public.recipe_portions (recipe_id, household_id, user_id, portion_count)
                values (${recipeId}, ${householdId}, ${ALICE}, 2)
            `;
            const day = shiftDate(today(), 2);
            const res = await plan([
                ["date", day],
                ["slot", "lunch"],
                ["servings", "9"],
                ["member_ids", ALICE],
                ["member_ids", BOB],
            ]);
            expect(res.status).toBe(303);
            // Alice's 2 and Bob's 1 (none saved): 3, not the 9 sent.
            const [entry] = await planned();
            expect(entry).toMatchObject({
                date: day,
                slot: "lunch",
                servings: 3,
            });
            expect([...entry!.memberIds].sort()).toEqual([ALICE, BOB].sort());
        });

        test("a plan past the week, and another recipe's, are told apart on the page", async () => {
            const far = shiftDate(today(), 20);
            await plan({ date: far, slot: "dinner" });
            const { id: soup } = await seedRecipe(sql(), householdId, ALICE, {
                name: "Soup",
                yieldPortions: 2,
            });
            await oneOff(today(), "snack", 1, soup);
            const page = (await get(`/recipes/${recipeId}`)).html;
            expect(page).toContain(`Planned · ${planDayLabel(far)} · dinner`);
            expect(page).not.toContain(`${planDayLabel(today())} · snack`);
        });

        test("servings default to what the recipe yields", async () => {
            await plan({ date: today(), slot: "dinner", servings: "" });
            expect((await planned())[0]?.servings).toBe(2);
        });

        test("a bad slot, a bad date, a past day or no servings re-open the sheet with what was typed", async () => {
            const yesterday = shiftDate(today(), -1);
            for (const [body, said, kept] of [
                [
                    { date: today(), slot: "brunch" },
                    "A plan slot must be one of",
                    [],
                ],
                [
                    { date: "2026-02-30", slot: "dinner", servings: "4" },
                    "A plan date must be a day",
                    ['value="2026-02-30"', 'value="4"'],
                ],
                [
                    { date: yesterday, slot: "dinner", servings: "3" },
                    "Pick today or a later day.",
                    [`value="${yesterday}"`],
                ],
            ] as const) {
                const res = await plan(body);
                expect(res.status).toBe(400);
                expect(res.html).toMatch(sheetOpen);
                expect(res.html).toContain(said);
                for (const value of kept) expect(res.html).toContain(value);
            }
            for (const bad of ["0", "-2", "abc"]) {
                expect(
                    (
                        await plan({
                            date: today(),
                            slot: "dinner",
                            servings: bad,
                        })
                    ).status,
                ).toBe(400);
            }
            expect(await planned()).toEqual([]);
        });

        test("the household's calendar decides what is past, not UTC's", async () => {
            // One of these zones is on a different calendar day from UTC right now.
            for (const tz of ["Pacific/Kiritimati", "Pacific/Pago_Pago"]) {
                await setZone(tz);
                expect(
                    (
                        await plan({
                            date: shiftDate(today(), -1),
                            slot: "dinner",
                        })
                    ).status,
                ).toBe(400);
                const ok = await plan({ date: today(), slot: "dinner" });
                expect([ok.status, ok.toast]).toEqual([303, null]);
                await sql()`delete from public.recipe_plans`;
            }
        });

        test("the same day and meal again: other servings say already planned, the same say nothing", async () => {
            const day = shiftDate(today(), 2);
            expect(
                (await plan({ date: day, slot: "dinner", servings: "2" }))
                    .status,
            ).toBe(303);
            const other = await plan({
                date: day,
                slot: "dinner",
                servings: "6",
            });
            expect([other.status, other.location]).toEqual([
                303,
                `/recipes/${recipeId}`,
            ]);
            expect(other.toast).toMatchObject({
                key: "plan.already",
                params: { when: `${planDayLabel(day)} · dinner` },
            });
            const same = await plan({
                date: day,
                slot: "dinner",
                servings: "2",
            });
            expect(same.toast).toBeNull();
            expect(await planned()).toMatchObject([
                { date: day, slot: "dinner", servings: 2 },
            ]);
            expect(
                (await get("/recipes")).html.match(
                    /<button[^>]*class="fd-mini-card/g,
                ),
            ).toHaveLength(1);
            // Another meal on the same day is planned as usual.
            expect(
                (await plan({ date: day, slot: "lunch", servings: "7" })).toast,
            ).toBeNull();
            expect(await planned()).toMatchObject([
                { date: day, slot: "lunch", servings: 7 },
                { date: day, slot: "dinner", servings: 2 },
            ]);
        });

        test("a recipe that is not the household's is a 404", async () => {
            expect(
                (
                    await plan(
                        { date: today(), slot: "dinner" },
                        crypto.randomUUID(),
                    )
                ).status,
            ).toBe(404);
            expect(await planned()).toEqual([]);
        });
    });

    describe("moving and removing a one-off", () => {
        const EDIT_OPEN = (id: string) =>
            new RegExp(
                `<dialog[^>]*id="fd-plan-edit-${id}"[^>]*data-sheet-open-on-load`,
            );

        test("move changes the day, slot and servings and goes back where it came from", async () => {
            const { id } = await oneOff(today());
            const day = shiftDate(today(), 3);
            const res = await move(id, {
                date: day,
                slot: "lunch",
                servings: "4",
                back: "today",
            });
            expect([res.status, res.location, res.toast]).toEqual([
                303,
                "/",
                null,
            ]);
            expect(await planned()).toMatchObject([
                { id, date: day, slot: "lunch", servings: 4 },
            ]);
        });

        test("a plan for named people refuses servings, and moves without them", async () => {
            const { id } = await oneOff(today());
            await sql()`update public.recipe_plans set member_ids = array[${BOB}]::uuid[] where id = ${id}::uuid`;
            const day = shiftDate(today(), 2);
            const refused = await move(id, {
                date: day,
                slot: "lunch",
                servings: "5",
                back: "recipes",
            });
            expect(refused.status).toBe(400);
            expect(refused.html).toContain(
                "This plan is for named people; change their portions instead.",
            );
            expect(await planned()).toMatchObject([
                { id, date: today(), slot: "dinner", servings: 2 },
            ]);
            expect(
                (await move(id, { date: day, slot: "lunch", back: "recipes" }))
                    .status,
            ).toBe(303);
            expect(await planned()).toMatchObject([
                { id, date: day, slot: "lunch", servings: 2, memberIds: [BOB] },
            ]);
        });

        test("moving onto a day and meal that holds the recipe is already planned, and nothing moves", async () => {
            const { id } = await oneOff(today());
            const day = shiftDate(today(), 2);
            const there = await oneOff(day, "lunch", 3);
            const res = await move(id, {
                date: day,
                slot: "lunch",
                servings: "2",
                back: "today",
            });
            expect([res.status, res.location]).toEqual([303, "/"]);
            expect(res.toast).toMatchObject({
                key: "plan.already",
                params: { when: `${planDayLabel(day)} · lunch` },
            });
            expect(await planned()).toMatchObject([
                { id, date: today(), slot: "dinner", servings: 2 },
                { id: there.id, date: day, slot: "lunch", servings: 3 },
            ]);
        });

        test("a move that does not check re-renders Recipes with that plan's sheet open and the typed values kept", async () => {
            const { id } = await oneOff(today());
            const yesterday = shiftDate(today(), -1);
            for (const { body, error, kept } of [
                {
                    body: { date: yesterday, slot: "lunch", servings: "3" },
                    error: "Pick today or a later day.",
                    kept: [`value="${yesterday}"`, 'value="3"'],
                },
                {
                    body: { date: "nope", slot: "lunch", servings: "3" },
                    error: "A plan date must be a day",
                    kept: ['value="nope"'],
                },
                {
                    body: { date: today(), slot: "brunch", servings: "3" },
                    error: "A plan slot must be one of",
                    kept: ['value="3"'],
                },
                {
                    body: { date: today(), slot: "lunch", servings: "0" },
                    error: "Plan servings must be more than zero.",
                    kept: ['value="0"'],
                },
                {
                    body: { date: today(), slot: "lunch", servings: "1000" },
                    error: "Keep it to 999 servings or fewer.",
                    kept: ['value="1000"'],
                },
            ]) {
                const res = await move(id, { ...body, back: "recipes" });
                expect(res.status).toBe(400);
                expect(res.html).toMatch(EDIT_OPEN(id));
                expect(res.html).toContain(error);
                expect(res.html).toContain("fd-plan-planned");
                const sheet = res.html.match(
                    new RegExp(
                        `<dialog[^>]*id="fd-plan-edit-${id}"[\\s\\S]*?</dialog>`,
                    ),
                )![0];
                for (const value of kept) expect(sheet).toContain(value);
                expect(sheet).toContain('class="fd-plan-error"');
            }
            expect(await planned()).toMatchObject([
                { id, date: today(), slot: "dinner", servings: 2 },
            ]);
        });

        test("the same refusal from Today re-renders Today with the sheet open", async () => {
            const { id } = await oneOff(today());
            const res = await move(id, {
                date: shiftDate(today(), -3),
                slot: "lunch",
                servings: "2",
                back: "today",
            });
            expect(res.status).toBe(400);
            expect(res.html).toMatch(EDIT_OPEN(id));
            expect(res.html).toContain("Pick today or a later day.");
            expect(res.html).toContain("fd-today-page");
        });

        test("a plan that is gone, not a uuid, or not the household's is a quiet redirect", async () => {
            await oneOff(today());
            const { householdId: otherHh, userId: other } =
                await seedHousehold(sql());
            const { id: theirRecipe } = await seedRecipe(
                sql(),
                otherHh,
                other,
                { name: "Theirs", yieldPortions: 1 },
            );
            const theirs = await addPlan(sql(), {
                householdId: otherHh,
                recipeId: theirRecipe,
                date: today(),
                slot: "dinner",
            });
            for (const id of [crypto.randomUUID(), "nope", "1", theirs.id]) {
                const moved = await move(id, {
                    date: "nope",
                    slot: "brunch",
                    back: "today",
                });
                expect([moved.status, moved.location, moved.toast]).toEqual([
                    303,
                    "/",
                    null,
                ]);
                const removed = await remove(id);
                expect([removed.status, removed.toast]).toEqual([303, null]);
            }
            // A move that checks, of a plan that is gone, is as quiet.
            const gone = await move(crypto.randomUUID(), {
                date: today(),
                slot: "dinner",
                back: "recipes",
            });
            expect([gone.status, gone.location, gone.toast]).toEqual([
                303,
                "/recipes",
                null,
            ]);
            expect(await planned()).toHaveLength(1);
            expect(
                await listPlans(sql(), otherHh, "2000-01-01", "2100-01-01"),
            ).toHaveLength(1);
        });

        test("a plan outside the week has no sheet to reopen, so the reason is a toast", async () => {
            const old = await oneOff(shiftDate(today(), -4));
            const res = await move(old.id, { date: "nope", slot: "lunch" });
            expect(res.status).toBe(303);
            expect(res.toast?.key).toBe("plan.notice");
        });

        test("a past day is not a move target, on the household's calendar", async () => {
            for (const tz of ["Pacific/Kiritimati", "Pacific/Pago_Pago"]) {
                await setZone(tz);
                const { id } = await oneOff(today());
                expect(
                    (
                        await move(id, {
                            date: shiftDate(today(), -1),
                            slot: "lunch",
                        })
                    ).status,
                ).toBe(400);
            }
        });

        test("remove takes the plan off and goes back; a back that is not one is not followed", async () => {
            const { id } = await oneOff(today());
            const res = await remove(id, { back: "recipes" });
            expect([res.status, res.location, res.toast]).toEqual([
                303,
                "/recipes",
                null,
            ]);
            expect(await planned()).toEqual([]);
            const next = await oneOff(today());
            expect(
                (await remove(next.id, { back: "https://evil.example/" }))
                    .location,
            ).toBe("/recipes");
        });
    });

    describe("a repeat", () => {
        test("the add sheet's repeat and weekdays plan it on a repeat; none picked is refused", async () => {
            const res = await plan([
                ["date", today()],
                ["slot", "dinner"],
                ["servings", "2"],
                ["repeat", "days"],
                ["days", "1"],
                ["days", "3"],
            ]);
            expect([res.status, res.location, res.toast]).toEqual([
                303,
                `/recipes/${recipeId}`,
                null,
            ]);
            const [rule, ...more] = await rules();
            expect(more).toEqual([]);
            expect(rule).toMatchObject({
                recipe_id: recipeId,
                rule: "days",
                days: [1, 3],
                starts_on: today(),
            });
            const week = await fortnight();
            expect(week.length).toBeGreaterThan(0);
            expect(week.every((p) => p.ruleId === rule!.id)).toBe(true);
            expect(
                week.every((p) =>
                    [1, 3].includes(
                        new Date(`${p.date}T00:00:00Z`).getUTCDay(),
                    ),
                ),
            ).toBe(true);
            expect(
                (await plan({ date: today(), slot: "lunch", repeat: "days" }))
                    .status,
            ).toBe(400);
            expect(await rules()).toHaveLength(1);
        });

        test("a blank weekday is dropped, not read as Sunday", async () => {
            const mixed = await plan([
                ["date", today()],
                ["slot", "dinner"],
                ["repeat", "days"],
                ["days", ""],
                ["days", "  "],
                ["days", "3"],
            ]);
            expect(mixed.status).toBe(303);
            expect((await rules())[0]?.days).toEqual([3]);
            const blank = await plan([
                ["date", today()],
                ["slot", "lunch"],
                ["repeat", "days"],
                ["days", ""],
            ]);
            expect(blank.status).toBe(400);
            expect(blank.html).toContain("Pick at least one weekday");
            expect(await rules()).toHaveLength(1);
        });

        test("remove takes one day off by default; twice finds nothing", async () => {
            const { dayId } = await repeat();
            const res = await remove(dayId(2), { back: "recipes" });
            expect([res.status, res.toast]).toEqual([303, null]);
            const days = await dates();
            expect(days).not.toContain(shiftDate(today(), 2));
            expect(days).toContain(shiftDate(today(), 1));
            expect(days).toContain(shiftDate(today(), 3));
            const again = await remove(dayId(2), { scope: "day" });
            expect([again.status, again.toast]).toEqual([303, null]);
            expect(await dates()).toEqual(days);
        });

        test("remove with scope series ends the repeat from that day and keeps the days before", async () => {
            const { ruleId, dayId } = await repeat();
            const res = await remove(dayId(3), {
                scope: "series",
                back: "today",
            });
            expect([res.status, res.location, res.toast]).toEqual([
                303,
                "/",
                null,
            ]);
            expect(await dates()).toEqual(
                [0, 1, 2].map((n) => shiftDate(today(), n)),
            );
            expect((await ruleRow(ruleId)).ends_on).toBe(shiftDate(today(), 2));
        });

        test("scope series on a one-off is refused with a toast and removes nothing", async () => {
            const { id } = await oneOff(today());
            const res = await remove(id, { scope: "series" });
            expect(res.status).toBe(303);
            expect(res.toast?.key).toBe("plan.notice");
            expect(await fortnight()).toHaveLength(1);
        });

        test("move takes one day out of the series and plans it on its own", async () => {
            const { dayId } = await repeat("weekly");
            const target = shiftDate(today(), 2);
            const res = await move(dayId(0), {
                date: target,
                slot: "lunch",
                servings: "5",
                back: "recipes",
            });
            expect([res.status, res.toast]).toEqual([303, null]);
            expect(
                (await fortnight()).map((p) => [
                    p.date,
                    p.slot,
                    p.servings,
                    p.ruleId === undefined,
                ]),
            ).toEqual([
                [target, "lunch", 5, true],
                [shiftDate(today(), 7), "dinner", 2, false],
            ]);
        });

        test("a repeat again with other servings is already planned, naming the day it starts on", async () => {
            // The next Saturday: weekdays from it start on the Monday after.
            let saturday = today();
            while (new Date(`${saturday}T00:00:00Z`).getUTCDay() !== 6)
                saturday = shiftDate(saturday, 1);
            const monday = shiftDate(saturday, 2);
            const form = (servings: string) => ({
                date: saturday,
                slot: "dinner",
                repeat: "weekdays",
                servings,
            });
            const added = await plan(form("2"));
            expect([added.status, added.toast]).toEqual([303, null]);
            expect((await rules())[0]?.starts_on).toBe(saturday);
            expect((await plan(form("2"))).toast).toBeNull();
            expect((await plan(form("5"))).toast).toMatchObject({
                key: "plan.already",
                params: { when: `${planDayLabel(monday)} · dinner` },
            });
            expect(await rules()).toMatchObject([{ servings: 2 }]);
        });

        test("a one-off on a day the repeat holds, or moved there, is already planned and the repeat is untouched", async () => {
            const { ruleId, dayId } = await repeat("daily");
            const day = shiftDate(today(), 3);
            const once = await plan({
                date: day,
                slot: "dinner",
                servings: "9",
            });
            expect(once.toast).toMatchObject({
                key: "plan.already",
                params: { when: `${planDayLabel(day)} · dinner` },
            });
            const lunch = await oneOff(today(), "lunch", 4);
            const target = shiftDate(today(), 2);
            const moved = await move(lunch.id, {
                date: target,
                slot: "dinner",
                back: "recipes",
            });
            expect(moved.toast).toMatchObject({
                key: "plan.already",
                params: { when: `${planDayLabel(target)} · dinner` },
            });
            const four = shiftDate(today(), 4);
            const dayMoved = await move(dayId(1), {
                date: four,
                slot: "dinner",
                servings: "5",
                back: "recipes",
            });
            expect(dayMoved.toast).toMatchObject({
                key: "plan.already",
                params: { when: `${planDayLabel(four)} · dinner` },
            });
            expect((await ruleRow(ruleId)).skipped_on).toEqual([]);
            const week = (await fortnight()).filter((p) => p.ruleId === ruleId);
            expect(week).toHaveLength(14);
            expect(week.every((p) => p.servings === 2)).toBe(true);
            expect(
                (await fortnight()).find((p) => p.id === lunch.id),
            ).toMatchObject({ date: today(), slot: "lunch", servings: 4 });
        });

        test("a repeat over days holding the recipe's one-offs leaves them as they are", async () => {
            const one = await oneOff(shiftDate(today(), 2), "dinner", 4);
            expect(
                (
                    await plan({
                        date: today(),
                        slot: "dinner",
                        servings: "2",
                        repeat: "daily",
                    })
                ).status,
            ).toBe(303);
            const week = await fortnight();
            expect(week).toHaveLength(14);
            const held = week.filter((p) => p.date === shiftDate(today(), 2));
            expect(held).toHaveLength(1);
            expect(held[0]).toMatchObject({ id: one.id, servings: 4 });
            expect(held[0]?.ruleId).toBeUndefined();
        });

        test("a repeat clashing with another repeat is refused in the sheet, naming the clash, with what was chosen", async () => {
            await repeat("daily");
            const res = await plan({
                date: today(),
                slot: "dinner",
                repeat: "weekly",
            });
            expect(res.status).toBe(400);
            const weekday = new Date(`${today()}T00:00:00Z`).toLocaleDateString(
                "en-US",
                { weekday: "short", timeZone: "UTC" },
            );
            expect(res.html).toContain(
                `Pancakes is already planned at dinner on ${weekday} by the repeat every day. End that series first, or pick other days.`,
            );
            const start = shiftDate(today(), 1);
            const picked = await plan([
                ["date", start],
                ["slot", "dinner"],
                ["servings", "3"],
                ["repeat", "days"],
                ["days", "1"],
                ["days", "3"],
                ["days", "5"],
            ]);
            expect([picked.status, picked.toast]).toEqual([400, null]);
            const sheet = picked.html.slice(
                picked.html.indexOf(
                    '<dialog class="fd-sheet fd-sheet--dialog fd-plan-sheet" id="fd-recipe-plan-sheet"',
                ),
            );
            const dialog = sheet.slice(0, sheet.indexOf("</dialog>"));
            expect(dialog).toContain("data-sheet-open-on-load");
            expect(dialog).toContain(
                "End that series first, or pick other days.",
            );
            expect(dialog).toContain(`name="date" value="${start}"`);
            expect(dialog).toContain('name="repeat" value="days"');
            expect(dialog).toContain('fd-item-row__value">Pick days<');
            expect(dialog).toContain('name="servings" value="3"');
            for (const day of [1, 3, 5])
                expect(dialog).toContain(
                    `<input type="hidden" name="days" value="${day}">`,
                );
            expect(await rules()).toHaveLength(1);
        });

        test("the edit sheet saved unchanged leaves the day on its series", async () => {
            const { ruleId, dayId } = await repeat("daily");
            const res = await move(dayId(2), {
                date: shiftDate(today(), 2),
                slot: "dinner",
                servings: "2",
                back: "recipes",
            });
            expect(res.status).toBe(303);
            expect((await ruleRow(ruleId)).skipped_on).toEqual([]);
            const week = await fortnight();
            expect(week).toHaveLength(14);
            expect(week.every((p) => p.ruleId === ruleId)).toBe(true);
        });

        test("a day that is not on the series is gone, for move and remove", async () => {
            const { ruleId } = await repeat("weekly");
            const off = `rule:${ruleId}:${shiftDate(today(), 1)}`;
            expect(
                (await move(off, { date: today(), slot: "lunch" })).toast,
            ).toBeNull();
            expect((await remove(off)).toast).toBeNull();
            expect(await fortnight()).toHaveLength(2);
        });
    });

    describe("the list", () => {
        const lines = async () =>
            [
                ...(await sql()`
                select food_id::text as food_id, store_id::text as store_id, source,
                    amount::float8 as amount, unit, note
                from public.grocery_lines order by created_at
            `),
            ] as {
                food_id: string;
                store_id: string;
                source: string;
                amount: number;
                unit: string;
                note: string | null;
            }[];
        const market = async () =>
            (
                await web.as(ALICE, "POST", "/api/v1/kitchen/stores", {
                    name: "Market",
                })
            ).id as string;
        const addIngredient = (recipe: string, food: string) =>
            post(`/recipes/${recipe}/ingredients/${food}/add-to-grocery`);

        test("an ingredient goes on the list once; the page then says it is there", async () => {
            const store = await market();
            const page = (await get(`/recipes/${recipeId}`)).html;
            expect(page).toContain(
                `action="/recipes/${recipeId}/ingredients/${flour}/add-to-grocery"`,
            );
            const res = await addIngredient(recipeId, flour);
            expect([res.status, res.location, res.toast]).toEqual([
                303,
                `/recipes/${recipeId}`,
                null,
            ]);
            expect(await lines()).toMatchObject([
                { food_id: flour, store_id: store },
            ]);
            const again = await addIngredient(recipeId, flour);
            expect([again.status, again.toast]).toEqual([303, null]);
            expect(await lines()).toHaveLength(1);
            const after = (await get(`/recipes/${recipeId}`)).html;
            expect(after).toContain("On the list");
            expect(after).not.toContain(
                `/recipes/${recipeId}/ingredients/${flour}/add-to-grocery`,
            );
        });

        test("with no store the recipe answers in place; another food or a draft adds nothing", async () => {
            const none = await addIngredient(recipeId, flour);
            expect(none.status).toBe(400);
            expect(none.html).toContain('class="fd-recipe-error"');
            await market();
            const salt = await seedFood(sql(), householdId, { name: "Salt" });
            expect((await addIngredient(recipeId, salt)).status).toBe(404);
            const { id: draft } = await seedRecipe(sql(), householdId, ALICE, {
                name: "Imported stew",
                yieldPortions: 2,
                ingredients: [{ name: "Flour", amount: 100, unit: "g" }],
                draft: {},
            });
            expect((await addIngredient(draft, flour)).status).toBe(409);
            expect((await addIngredient("nope", flour)).status).toBe(404);
            expect(await lines()).toEqual([]);
        });

        test("what the week needs goes on the list with source plan, once", async () => {
            await market();
            // 20 servings of a 2-portion recipe: 1000 g of flour, and 500 g is held.
            await oneOff(shiftDate(today(), 1), "dinner", 20);
            const res = await post("/recipes/plan/add-missing", {
                back: "today",
            });
            expect([res.status, res.location, res.toast]).toEqual([
                303,
                "/",
                null,
            ]);
            expect(await lines()).toMatchObject([
                { food_id: flour, source: "plan", amount: 500, unit: "g" },
            ]);
            const again = await post("/recipes/plan/add-missing", {
                back: "recipes",
            });
            expect(again.toast?.key).toBe("fridge.item.already-on-grocery");
            expect(await lines()).toHaveLength(1);
        });

        test("with the kitchen covering the week it says nothing is missing; with no store it asks for one", async () => {
            await oneOff(shiftDate(today(), 1), "dinner", 20);
            const noStore = await post("/recipes/plan/add-missing", {
                back: "recipes",
            });
            expect(noStore.toast).toMatchObject({
                key: "plan.notice",
                params: { message: "Add a store first." },
            });
            expect(await lines()).toEqual([]);
            await market();
            await sql()`update public.recipe_plans set servings = 2`;
            const covered = await post("/recipes/plan/add-missing", {
                back: "recipes",
            });
            expect(covered.toast?.key).toBe("plan.missing.none");
            expect(await lines()).toEqual([]);
        });

        test("an amount the kitchen cannot count against is added in full and labelled", async () => {
            await market();
            const eggs = await seedFood(sql(), householdId, { name: "Eggs" });
            await sql()`update public.foods set default_unit = 'each', calories = 143, grams_per_each = null where id = ${eggs}::uuid`;
            const { id: omelette } = await seedRecipe(
                sql(),
                householdId,
                ALICE,
                {
                    name: "Omelette",
                    yieldPortions: 1,
                    ingredients: [{ name: "Eggs", amount: 3, unit: "each" }],
                },
            );
            // The kitchen holds eggs by weight, and an egg has no weight per piece.
            await web.as(ALICE, "POST", "/api/v1/kitchen/fridge-items", {
                kind: "food",
                food_id: eggs,
                amount: 120,
                unit: "g",
                location_id: pantry,
            });
            await oneOff(today(), "breakfast", 1, omelette);
            const res = await post("/recipes/plan/add-missing", {
                back: "recipes",
            });
            expect(res.toast).toMatchObject({
                key: "plan.missing.added.unknown",
                params: { count: 1, names: "Eggs" },
            });
            expect(await lines()).toMatchObject([
                {
                    food_id: eggs,
                    source: "plan",
                    amount: 3,
                    unit: "each",
                    note: PLAN_UNKNOWN_LINE_NOTE,
                },
            ]);
        });
    });

    describe("This week on the pages", () => {
        async function listPage(
            opts: Parameters<typeof renderRecipesListPage>[1] = {},
        ) {
            const c = new Context(
                new Request("http://test/recipes", {
                    headers: { cookie: await web.cookieOf(ALICE) },
                }),
            );
            c.set("userId", ALICE);
            return renderRecipesListPage(c, opts);
        }

        test("Recipes lists the planned days from the household's today, one card a day", async () => {
            await oneOff(shiftDate(today(), 2));
            const html = (await get("/recipes")).html;
            expect(html).toContain("fd-plan-planned");
            expect(
                html.match(/<button[^>]*class="fd-mini-card__entry/g),
            ).toHaveLength(1);
            expect(
                html.match(
                    /<div class="fd-plan-planned__scroll">[\s\S]*?<\/section>/,
                )![0],
            ).toContain("Pancakes");
            expect(html).toContain('id="fd-plan-edit-');
        });

        test("a repeat shows on each of its days with the ids move and remove take", async () => {
            const { id } = await addRule(sql(), {
                householdId,
                recipeId,
                slot: "dinner",
                servings: 2,
                startsOn: today(),
                repeat: "weekdays",
                createdBy: ALICE,
            });
            const html = (await get("/recipes")).html;
            const strip = html.match(
                /<div class="fd-plan-planned__scroll">[\s\S]*?<\/section>/,
            )![0];
            const weekdays = [0, 1, 2, 3, 4, 5, 6].filter((n) => {
                const day = new Date(
                    `${shiftDate(today(), n)}T00:00:00Z`,
                ).getUTCDay();
                return day >= 1 && day <= 5;
            });
            for (const n of weekdays) {
                const entry = `rule:${id}:${shiftDate(today(), n)}`;
                expect(strip).toContain(`commandfor="fd-plan-edit-${entry}"`);
                expect(html).toContain(`/recipes/plan/${entry}/remove`);
                expect(html).toContain(`/recipes/plan/${entry}/move`);
            }
            expect(
                strip.match(/<button[^>]*class="fd-mini-card__entry/g),
            ).toHaveLength(weekdays.length);
        });

        test("the week starts on the household's calendar day, not UTC's", async () => {
            await setZone("Pacific/Kiritimati");
            await oneOff(today());
            const html = (await get("/recipes")).html;
            expect(
                html.match(
                    /<button[^>]*class="fd-mini-card[^>]*>[\s\S]*?<\/button>/,
                )![0],
            ).toContain("Pancakes");
        });

        test("days before today are hidden but kept; an empty week has no section or missing link", async () => {
            const empty = (await get("/recipes")).html;
            expect(empty).not.toContain("Planned this week");
            expect(empty).not.toContain("fd-plan-missing-sheet");
            await oneOff(shiftDate(today(), -2));
            const html = (await get("/recipes")).html;
            expect(html).not.toContain("fd-plan-edit-");
            expect(html).not.toContain("Planned this week");
            expect(await planned()).toHaveLength(1);
        });

        test("a missing ingredient shows the link and the sheet that adds it", async () => {
            await oneOff(today(), "dinner", 20);
            const html = (await get("/recipes")).html;
            expect(html).toContain("1 ingredient missing");
            expect(html).toContain('action="/recipes/plan/add-missing"');
            expect(html).toContain("Flour");
        });

        test("?plan_date sends each card's Plan to that day; a day that is not one is ignored", async () => {
            const day = shiftDate(today(), 3);
            const html = (await listPage({ planDate: day })).html;
            expect(html).toContain("Pick one for");
            expect(html).toContain(
                `href="/recipes/${recipeId}?plan=1&amp;date=${day}"`,
            );
            expect((await listPage({ planDate: "nope" })).html).not.toContain(
                "Pick one for",
            );
        });

        test("the recipe page offers Add to plan, open on ?plan=1 with the day", async () => {
            const closed = (await get(`/recipes/${recipeId}`)).html;
            expect(closed).toContain('id="fd-recipe-plan-sheet"');
            expect(closed).not.toMatch(
                /fd-recipe-plan-sheet"[^>]*data-sheet-open-on-load/,
            );
            const day = shiftDate(today(), 4);
            const open = (await get(`/recipes/${recipeId}?plan=1&date=${day}`))
                .html;
            expect(open).toMatch(sheetOpen);
            expect(open).toContain(`value="${day}"`);
        });
    });
});
