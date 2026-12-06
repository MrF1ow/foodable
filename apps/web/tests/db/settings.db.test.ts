// Settings home, display, account, time zone, export and the goal fields
// through the web in front of the real api, on a test database. (The goal
// fields' concurrency and clear-all are in settings-goals.db.test.ts.)
import { beforeEach, describe, expect, test } from "bun:test";
import { Hono } from "hono";
import { describeDb, realApiAvailable } from "../support/db.js";
import {
    getNutritionGoals,
    getProfile,
    seedHousehold,
    seedMember,
    upsertNutritionGoals,
    upsertProfile,
} from "../support/fixtures.js";
import { shiftDate, utcToday } from "../support/plans.js";
import { useRealApi } from "../support/web-db.js";
import { dateInTz } from "../../src/view/lib/tz.js";
import { settingsRoutes } from "../../src/web/routes/settings.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app: wholeApp } = await import("../../src/index.js");

const hono = new Hono();
hono.route("/", settingsRoutes);

const FORM = { "content-type": "application/x-www-form-urlencoded" };

const STORED_GOALS = {
    daily_calories: 2200,
    daily_protein_g: 140,
    daily_carbs_g: 200,
    daily_fat_g: 70,
    daily_fiber_g: 30,
    daily_sugar_g: 50,
    daily_alcohol_g: 14,
    daily_caffeine_mg: 400,
    daily_water_ml: 2500,
    goal_name: "Recomp",
    goal_note: null,
    goals_set_on: "2026-10-02",
};

/** "Sat, Nov 14" for 2026-11-14, as the goals page names a day. */
const dayLabel = (date: string) =>
    new Date(`${date}T12:00:00Z`).toLocaleDateString("en-US", {
        weekday: "short",
        month: "short",
        day: "numeric",
        timeZone: "UTC",
    });

describeDb(realApiAvailable, "settings routes", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let BOB: string;
    let householdId: string;

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql));
        await sql`update public.household_members set display_name = ${"Alice"} where user_id = ${ALICE}`;
        BOB = await seedMember(sql, householdId, { displayName: "Bob" });
        await upsertProfile(sql, ALICE, { timezone: "UTC", theme: "dark" });
    });

    async function get(path: string, who = ALICE) {
        return hono.request(`http://test${path}`, {
            headers: { cookie: await web.cookieOf(who) },
        });
    }

    async function post(
        path: string,
        fields: Record<string, string>,
        who = ALICE,
    ) {
        return hono.request(`http://test${path}`, {
            method: "POST",
            headers: { cookie: await web.cookieOf(who), ...FORM },
            body: new URLSearchParams(fields).toString(),
        });
    }

    const profile = async () => (await getProfile(getCtx().sql, ALICE))!;
    const nameOf = async (who: string) => {
        const [row] = await getCtx().sql`
            select display_name from public.household_members where user_id = ${who}
        `;
        return row.display_name as string;
    };

    describe("home, display and account", () => {
        test("GET /settings serves home", async () => {
            const res = await get("/settings");
            expect(res.status).toBe(200);
            expect(await res.text()).toContain('data-fd-settings-page="home"');
        });

        test("GET /settings/help serves help", async () => {
            const res = await get("/settings/help");
            expect(res.status).toBe(200);
            expect(await res.text()).toContain('data-fd-settings-page="help"');
        });

        test("POST /settings/display saves the theme and comes back to Settings with a 303", async () => {
            const res = await post("/settings/display", { theme: "light" });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/settings");
            expect((await profile()).theme).toBe("light");
        });

        test("POST /settings/display always comes back to Settings, whatever `return` says", async () => {
            for (const ret of [
                "/settings",
                "https://evil.example/",
                "/settings/../x",
                undefined,
            ]) {
                const res = await post("/settings/display", {
                    theme: "light",
                    ...(ret ? { return: ret } : {}),
                });
                expect(res.status).toBe(303);
                expect(res.headers.get("location")).toBe("/settings");
            }
        });

        test("POST /settings/display with a theme that is not one re-renders 400 on Settings", async () => {
            const res = await post("/settings/display", { theme: "sepia" });
            expect(res.status).toBe(400);
            const html = await res.text();
            expect(html).toContain("Choose Auto, Light, or Dark.");
            expect(html).toContain('data-fd-settings-page="home"');
            expect((await profile()).theme).toBe("dark");
        });

        test("GET /settings/display and /settings/export redirect to Settings", async () => {
            for (const path of ["/settings/display", "/settings/export"]) {
                const res = await get(path);
                expect(res.status).toBe(301);
                expect(res.headers.get("location")).toBe("/settings");
            }
        });

        test("POST /settings group=account without a theme leaves the stored theme", async () => {
            const res = await post("/settings", {
                group: "account",
                display_name: "Alice Renamed",
            });
            expect(res.status).toBe(303);
            expect((await profile()).theme).toBe("dark");
            expect(await nameOf(ALICE)).toBe("Alice Renamed");
        });

        test("POST /settings group=account caps the own name at Add member's 80 characters", async () => {
            const long = await post("/settings", {
                group: "account",
                return: "/settings/account",
                display_name: "a".repeat(81),
                theme: "light",
            });
            expect(long.status).toBe(400);
            const html = await long.text();
            expect(html).toContain("Name must be at most 80 characters.");
            expect(html).toMatch(
                /<dialog [^>]*id="fd-account-name"[^>]*data-sheet-open-on-load/,
            );
            expect(await nameOf(ALICE)).toBe("Alice");
            expect((await profile()).theme).toBe("dark");

            // The cap counts the trimmed name, like parseMemberInput.
            const ok = await post("/settings", {
                group: "account",
                return: "/settings/account",
                display_name: `  ${"a".repeat(80)}  `,
            });
            expect(ok.status).toBe(303);
            expect(ok.headers.get("location")).toBe("/settings/account");
            expect(await nameOf(ALICE)).toBe("a".repeat(80));
        });

        test("POST /settings group=account with a theme saves it (the legacy form)", async () => {
            const res = await post("/settings", {
                group: "account",
                theme: "light",
                display_name: "Alice",
            });
            expect(res.status).toBe(303);
            expect((await profile()).theme).toBe("light");
        });

        test("the name sheet posts group=account and returns to Account when asked", async () => {
            const res = await post("/settings", {
                group: "account",
                display_name: "Alice B",
                return: "/settings/account",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/settings/account");
            expect(await nameOf(ALICE)).toBe("Alice B");
        });
    });

    describe("time zone", () => {
        test("GET /settings/account/timezone serves the time zone page, with search", async () => {
            await upsertProfile(getCtx().sql, ALICE, {
                timezone: "America/Denver",
            });
            const res = await get("/settings/account/timezone");
            expect(res.status).toBe(200);
            const html = await res.text();
            expect(html).toContain('data-fd-settings-page="timezone"');
            expect(html).toContain('value="America/Denver" checked');
            expect(html).toContain('name="q"');
            const found = await get("/settings/account/timezone?q=tokyo");
            expect(found.status).toBe(200);
            const list = await found.text();
            expect(list).toContain('value="Asia/Tokyo"');
            expect(list).not.toContain('value="America/Chicago"');
        });

        test("saving a time zone from its page is a 303 back to Account with no toast", async () => {
            const res = await post("/settings", {
                group: "nutrition",
                timezone: "Europe/London",
                from: "/",
                return: "/settings/account",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/settings/account");
            expect(res.headers.get("set-cookie") ?? "").not.toContain("toast");
            expect((await profile()).timezone).toBe("Europe/London");
        });

        test("only Account is honoured as a place to return to", async () => {
            for (const ret of [
                "https://evil.example/",
                "/settings/goals",
                "",
            ]) {
                const res = await post("/settings", {
                    group: "nutrition",
                    timezone: "Europe/London",
                    return: ret,
                });
                expect(res.status).toBe(303);
                expect(res.headers.get("location")).toBe("/settings");
            }
        });

        test("a time zone that is not one is a 400 on the time zone page, not a sheet", async () => {
            const res = await post("/settings", {
                group: "nutrition",
                timezone: "Mars/Olympus",
                return: "/settings/account",
            });
            expect(res.status).toBe(400);
            const html = await res.text();
            expect(html).toContain('data-fd-settings-page="timezone"');
            expect(html).toContain("Choose a time zone from the list.");
            expect((await profile()).timezone).toBe("UTC");
        });
    });

    describe("export", () => {
        test("POST /settings/export goes to the api's signed archive, which is a zip", async () => {
            const res = await wholeApp.request("http://test/settings/export", {
                method: "POST",
                headers: {
                    cookie: await web.cookieOf(ALICE),
                    origin: "http://test",
                },
            });
            expect(res.status).toBe(303);
            const location = res.headers.get("location")!;
            expect(location).toMatch(/^\/exports\/[^/]+$/);
            // The api serves the link, without the session: the token is the key.
            const zip = await fetch(`${web.api.url}${location}`);
            expect(zip.status).toBe(200);
            expect(zip.headers.get("content-type")).toBe("application/zip");
            expect((await zip.arrayBuffer()).byteLength).toBeGreaterThan(0);
            // A token that is not one is no archive.
            const forged = await fetch(`${web.api.url}${location}x`);
            expect(forged.status).not.toBe(200);
        });

        test("a bad PUBLIC_ORIGIN still redirects to the archive", async () => {
            const prevOrigin = process.env.PUBLIC_ORIGIN;
            process.env.PUBLIC_ORIGIN = "not-a-url";
            try {
                const res = await wholeApp.request(
                    "http://test/settings/export",
                    {
                        method: "POST",
                        headers: {
                            cookie: await web.cookieOf(ALICE),
                            origin: "http://test",
                        },
                    },
                );
                expect(res.status).toBe(303);
                expect(res.headers.get("location")).toMatch(
                    /^\/exports\/[^/]+$/,
                );
            } finally {
                if (prevOrigin === undefined) delete process.env.PUBLIC_ORIGIN;
                else process.env.PUBLIC_ORIGIN = prevOrigin;
            }
        });
    });

    describe("goal fields", () => {
        const goals = async () =>
            (await getNutritionGoals(getCtx().sql, ALICE))!;
        const field = (name: string, value: string) =>
            post("/settings/goals/field", { field: name, value });
        const stored = async () =>
            upsertNutritionGoals(getCtx().sql, ALICE, STORED_GOALS);

        async function goalDay(who: string, date: string, calories = 1800) {
            await getCtx().sql`
                insert into public.nutrition_goal_days (household_id, user_id, date, daily_calories)
                values (${householdId}, ${who}, ${date}, ${calories})
            `;
        }
        const daysOf = async (who: string) =>
            (
                await getCtx().sql`
                    select date::text as date from public.nutrition_goal_days
                    where user_id = ${who} order by date
                `
            ).map((r: { date: string }) => r.date);

        /** The `value` input of one goal's form in a rendered page. */
        function fieldInput(html: string, name: string): string {
            const form = html.match(
                new RegExp(
                    `<form[^>]*data-fd-autosave[^>]*><input type="hidden" name="field" value="${name}">[\\s\\S]*?</form>`,
                ),
            );
            expect(form).not.toBeNull();
            return form![0].match(/<input[^>]*name="value"[^>]*>/)![0];
        }

        test("GET shows the standing goals in their fields and the days ahead with their own", async () => {
            await stored();
            const today = utcToday();
            await goalDay(ALICE, shiftDate(today, -2), 1111);
            await goalDay(ALICE, shiftDate(today, 2), 1800);
            await goalDay(BOB, shiftDate(today, 3), 1999);
            const res = await get("/settings/goals");
            expect(res.status).toBe(200);
            const html = await res.text();
            expect(fieldInput(html, "daily_calories")).toContain(
                'value="2,200"',
            );
            // No Edit sheet: the numbers are the fields.
            expect(html).not.toContain("Edit goals");
            expect(html).not.toContain("fd-goals-edit");
            expect(html).toContain("since Oct 2");
            // The per-day list stays, with a ⋯ that clears the day.
            expect(html).toContain(dayLabel(shiftDate(today, 2)));
            expect(html).toContain('action="/settings/goals/days/clear"');
            expect(html).not.toContain('data-turbo="false"');
            // Past days and other members' days are not listed.
            expect(html).not.toContain(dayLabel(shiftDate(today, -2)));
            expect(html).not.toContain("1999");
        });

        test("a changed target stamps today in the member's time zone", async () => {
            await stored();
            await upsertProfile(getCtx().sql, ALICE, {
                timezone: "Pacific/Auckland",
            });
            const before = dateInTz(
                new Date().toISOString(),
                "Pacific/Auckland",
            );
            const res = await field("daily_calories", "2100");
            expect(res.status).toBe(303);
            const after = dateInTz(
                new Date().toISOString(),
                "Pacific/Auckland",
            );
            const row = await goals();
            expect(row.daily_calories).toBe(2100);
            expect([before, after]).toContain(row.goals_set_on);
            // Auckland is ahead of UTC: around UTC midnight the two differ.
            expect(row.goals_set_on >= utcToday()).toBe(true);
        });

        test("the first goal on an empty account is a target, stamped today", async () => {
            const res = await field("daily_calories", "2000");
            expect(res.status).toBe(303);
            const row = await goals();
            expect(row.daily_calories).toBe(2000);
            expect(row.goals_set_on).toBe(utcToday());
        });

        test("a name or note alone leaves the set day alone", async () => {
            await stored();
            expect((await field("goal_name", "Maintain")).status).toBe(303);
            expect((await field("goal_note", "")).status).toBe(303);
            const row = await goals();
            expect(row.goal_name).toBe("Maintain");
            expect(row.goal_note).toBeNull();
            expect(row.goals_set_on).toBe("2026-10-02");
        });

        test("a value the field already holds does not re-stamp the day", async () => {
            await stored();
            expect((await field("daily_protein_g", "140")).status).toBe(303);
            expect((await goals()).goals_set_on).toBe("2026-10-02");
        });

        test("alcohol is typed in the member's drink unit", async () => {
            await stored();
            await upsertProfile(getCtx().sql, ALICE, {
                alcohol_tracking_enabled: true,
                preferred_drink_unit: "uk",
            });
            expect((await field("daily_alcohol_g", "2")).status).toBe(303);
            // 2 UK units of 7.893 g.
            expect((await goals()).daily_alcohol_g).toBe(15.79);
        });

        test("an untouched UK alcohol limit does not rewrite it or re-stamp the day", async () => {
            await upsertNutritionGoals(getCtx().sql, ALICE, {
                ...STORED_GOALS,
                daily_alcohol_g: 10,
            });
            await upsertProfile(getCtx().sql, ALICE, {
                alcohol_tracking_enabled: true,
                preferred_drink_unit: "uk",
            });
            // 10 g is 1.27 units: the field shows 1.27, and sends it back as is.
            expect((await field("daily_alcohol_g", "1.27")).status).toBe(303);
            const row = await goals();
            expect(row.daily_alcohol_g).toBe(10);
            expect(row.goals_set_on).toBe("2026-10-02");
        });

        test("alcohol with tracking off is not a field", async () => {
            await stored();
            expect((await field("daily_alcohol_g", "1")).status).toBe(400);
            expect((await goals()).daily_alcohol_g).toBe(14);
        });

        test("a decimal calorie count the store rounded does not re-stamp the day", async () => {
            await upsertNutritionGoals(getCtx().sql, ALICE, {
                ...STORED_GOALS,
                daily_calories: 1801,
            });
            expect((await field("daily_calories", "1800.5")).status).toBe(303);
            expect((await goals()).goals_set_on).toBe("2026-10-02");
        });

        test("a name over the limit answers 422 on the name field", async () => {
            await stored();
            const res = await field("goal_name", "x".repeat(41));
            expect(res.status).toBe(422);
            expect(await res.text()).toContain(
                "Goal name must be at most 40 characters.",
            );
            expect((await goals()).goal_name).toBe("Recomp");
        });

        test('"Calories 0" alone is refused: a floor of 0 is not a target', async () => {
            const res = await field("daily_calories", "0");
            expect(res.status).toBe(422);
            expect(await res.text()).toContain(
                "Set at least one daily target.",
            );
            expect(await getNutritionGoals(getCtx().sql, ALICE)).toBeNull();
        });

        test("a name with no target at all is refused, so no all-blank row is made", async () => {
            const res = await field("goal_name", "Only a name");
            expect(res.status).toBe(422);
            expect(await res.text()).toContain(
                "Set at least one daily target.",
            );
            expect(await getNutritionGoals(getCtx().sql, ALICE)).toBeNull();
        });

        test("clearing the last target is refused", async () => {
            await upsertNutritionGoals(getCtx().sql, ALICE, {
                ...STORED_GOALS,
                daily_protein_g: null,
                daily_carbs_g: null,
                daily_fat_g: null,
                daily_fiber_g: null,
                daily_sugar_g: null,
                daily_alcohol_g: null,
                daily_caffeine_mg: null,
                daily_water_ml: null,
            });
            expect((await field("daily_calories", "")).status).toBe(422);
            expect((await goals()).daily_calories).toBe(2200);
        });

        test("the old whole-form POST is gone", async () => {
            const res = await post("/settings/goals", {
                daily_calories: "2000",
            });
            expect(res.status).toBe(404);
        });

        test("POST clear removes that one day and no other", async () => {
            const today = utcToday();
            await goalDay(ALICE, shiftDate(today, 1));
            await goalDay(ALICE, shiftDate(today, 2));
            const res = await post("/settings/goals/days/clear", {
                date: shiftDate(today, 1),
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe("/settings/goals");
            expect(res.headers.get("set-cookie") ?? "").not.toContain(
                "foodable_toast",
            );
            expect(await daysOf(ALICE)).toEqual([shiftDate(today, 2)]);
        });

        test("POST clear cannot reach another member's override", async () => {
            const day = shiftDate(utcToday(), 1);
            await goalDay(BOB, day);
            // A user_id in the body is ignored: the day is cleared for the caller.
            const res = await post("/settings/goals/days/clear", {
                date: day,
                user_id: BOB,
            });
            expect(res.status).toBe(303);
            expect(await daysOf(BOB)).toEqual([day]);
        });

        test("POST clear with a bad date re-renders 400 and clears nothing", async () => {
            const day = shiftDate(utcToday(), 1);
            await goalDay(ALICE, day);
            for (const date of ["", "2026-02-31", "tomorrow"]) {
                const res = await post("/settings/goals/days/clear", { date });
                expect(res.status).toBe(400);
                expect(await res.text()).toContain("Choose a valid day.");
            }
            expect(await daysOf(ALICE)).toEqual([day]);
        });
    });
});
