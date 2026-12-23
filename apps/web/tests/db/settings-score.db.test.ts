import { beforeEach, expect, test } from "bun:test";
import { Hono } from "hono";
import { describeDb, realApiAvailable } from "../support/db.js";
import { useRealApi } from "../support/web-db.js";
import { seedHousehold } from "../support/fixtures.js";
import { SCORE_PRESETS } from "../../src/web/pages/v2/settings-score.js";
import type { WebDb } from "../support/web-db.js";
import { settingsRoutes } from "../../src/web/routes/settings.js";

// The real api for this file's describes (set inside each one).
let web: WebDb;

process.env.SESSION_SECRET ||= "01234567890123456789012345678901";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";

const app = new Hono();
app.route("/", settingsRoutes);

const PATH = "http://test/settings/product-score";
const HOUSEHOLD_PATH = `${PATH}/household`;

async function cookie(userId: string): Promise<string> {
    return await web.cookieOf(userId);
}

async function get(userId: string, path = PATH) {
    return app.request(path, { headers: { cookie: await cookie(userId) } });
}

async function post(
    userId: string,
    fields: Record<string, string>,
    path = PATH,
) {
    return app.request(path, {
        method: "POST",
        headers: {
            cookie: await cookie(userId),
            "content-type": "application/x-www-form-urlencoded",
        },
        body: new URLSearchParams(fields).toString(),
    });
}

const CUSTOM = {
    intent: "choice",
    preset: "custom",
    weight_nutrition: "10",
    weight_processing: "70",
    weight_additives: "20",
    weight_environment: "0",
};

/** The checked preset radio in a rendered page. */
function checkedPreset(html: string): string | null {
    const match = html.match(
        /<input class="fd-chip__input" type="radio" name="preset" value="([a-z_]+)" checked/,
    );
    return match?.[1] ?? null;
}

/** The weights the preset chips' form carries, in order (a preset ignores them). */
function sliderValues(html: string): number[] {
    const form = html.match(
        /<form[^>]*fd-score-form[^>]*>[\s\S]*?<\/form>/,
    )?.[0];
    return [
        ...(form ?? "").matchAll(
            /<input type="hidden" name="weight_[a-z]+" value="(\d+)">/g,
        ),
    ].map((m) => Number(m[1]));
}

/** A switch row's state by its name, whichever order its attributes are in. */
function switchState(html: string, title: string): string | null {
    const button = [
        ...html.matchAll(/<button\b[^>]*role="switch"[^>]*>/g),
    ].find((m) => m[0].includes(`aria-label="${title}"`));
    return button?.[0].match(/aria-checked="(true|false)"/)?.[1] ?? null;
}

describeDb(realApiAvailable, "settings product score", (getCtx) => {
    web = useRealApi(getCtx);
    let ownerId: string;
    let householdId: string;
    let memberId: string;
    let adminId: string;

    async function addMember(role: "member" | "admin", name: string) {
        const { sql } = getCtx();
        const id = crypto.randomUUID();
        await sql`
            insert into public.users (id, email)
            values (${id}, ${`${name}-${id}@foodable.test`})
        `;
        await sql`
            insert into public.household_members (
                household_id, user_id, role, display_name
            )
            values (${householdId}, ${id}, ${role}, ${name})
        `;
        return id;
    }

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ownerId, householdId } = await seedHousehold(sql));
        memberId = await addMember("member", "Member");
        adminId = await addMember("admin", "Admin");
    });

    // What the api stored, read straight from the tables (as the TS store read it).
    const store = () => ({
        async getMember(household: string, user: string) {
            const [row] = await getCtx().sql`
                select preset, weights, warn_traces, compare_goals
                from public.member_score_settings
                where household_id = ${household} and user_id = ${user}
            `;
            if (!row) return null;
            return {
                preset: row.preset as string,
                weights: (row.weights ?? null) as Record<string, number> | null,
                warnTraces: row.warn_traces !== false,
                compareGoals: row.compare_goals !== false,
            };
        },
        async getHouseholdDefault(household: string) {
            const [row] = await getCtx().sql`
                select household_preferences -> 'score.default' as choice
                from public.households where id = ${household}
            `;
            const choice = row?.choice as
                | { preset: string; weights?: Record<string, number> | null }
                | null
                | undefined;
            if (!choice || typeof choice !== "object") return null;
            return { preset: choice.preset, weights: choice.weights ?? null };
        },
    });

    test("the page shows the preset, the four sliders and both switches", async () => {
        const res = await get(memberId);
        expect(res.status).toBe(200);
        const html = await res.text();
        expect(html).toContain('data-fd-settings-page="score"');
        expect(checkedPreset(html)).toBe("balanced");
        const b = SCORE_PRESETS.balanced;
        expect(sliderValues(html)).toEqual([
            b.nutrition,
            b.processing,
            b.additives,
            b.environment,
        ]);
        expect(switchState(html, "Warn on “may contain”")).toBe("true");
        expect(switchState(html, "Compare with today's goals")).toBe("true");
        expect(html).toContain("Use household default");
        expect(switchState(html, "Use household default")).toBe("true");
    });

    test("the settings menu lists Product score", async () => {
        const html = await (await get(memberId)).text();
        expect(html).toContain(">Product score<");
        expect(html).toContain('href="/settings/product-score"');
    });

    test("saving a preset round-trips", async () => {
        const res = await post(memberId, {
            intent: "choice",
            preset: "planet",
        });
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/settings/product-score");
        const row = await store().getMember(householdId, memberId);
        expect(row?.preset).toBe("planet");
        expect(row?.weights).toBeNull();
        const html = await (await get(memberId)).text();
        expect(checkedPreset(html)).toBe("planet");
        const p = SCORE_PRESETS.planet;
        expect(sliderValues(html)).toEqual([
            p.nutrition,
            p.processing,
            p.additives,
            p.environment,
        ]);
        expect(switchState(html, "Use household default")).toBe("false");
    });

    test("the autosave form posts a preset change and it reads back", async () => {
        const html = await (await get(memberId)).text();
        const form = html.match(/<form[^>]*fd-score-form[^>]*>/)?.[0];
        expect(form).toBeDefined();
        expect(form).toContain('data-fd-autosave="form"');
        expect(form).not.toContain("data-turbo");
        // What the form holds on a preset change: the hidden intent, the
        // chosen chip, the sliders as rendered.
        const res = await post(memberId, {
            intent: "choice",
            preset: "health_first",
            weight_nutrition: "40",
            weight_processing: "25",
            weight_additives: "20",
            weight_environment: "15",
        });
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/settings/product-score");
        const row = await store().getMember(householdId, memberId);
        expect(row?.preset).toBe("health_first");
        const after = await (await get(memberId)).text();
        expect(checkedPreset(after)).toBe("health_first");
    });

    test("custom weights round-trip and show on the sliders", async () => {
        expect((await post(memberId, CUSTOM)).status).toBe(303);
        const row = await store().getMember(householdId, memberId);
        expect(row?.preset).toBe("custom");
        expect(row?.weights).toEqual({
            nutrition: 10,
            processing: 70,
            additives: 20,
            environment: 0,
        });
        const html = await (await get(memberId)).text();
        expect(checkedPreset(html)).toBe("custom");
        expect(sliderValues(html)).toEqual([10, 70, 20, 0]);
        // Shares of the total: 10 / 70 / 20 / 0 of 100.
        expect(html).toMatch(/>Processing<[\s\S]*?fd-item-row__value">70%</);
    });

    test("a switch keeps the choice and the other switch; a choice keeps the switches", async () => {
        await post(memberId, CUSTOM);
        const off = await post(memberId, {
            intent: "warn_traces",
            value: "0",
        });
        expect(off.status).toBe(303);
        let row = await store().getMember(householdId, memberId);
        expect(row).toMatchObject({
            preset: "custom",
            warnTraces: false,
            compareGoals: true,
        });
        expect(row?.weights?.processing).toBe(70);

        await post(memberId, { intent: "compare_goals", value: "0" });
        await post(memberId, { intent: "choice", preset: "health_first" });
        row = await store().getMember(householdId, memberId);
        expect(row).toMatchObject({
            preset: "health_first",
            warnTraces: false,
            compareGoals: false,
        });
        const html = await (await get(memberId)).text();
        expect(switchState(html, "Warn on “may contain”")).toBe("false");
        expect(switchState(html, "Compare with today's goals")).toBe("false");

        // A switch can come back on.
        await post(memberId, { intent: "warn_traces", value: "1" });
        row = await store().getMember(householdId, memberId);
        expect(row?.warnTraces).toBe(true);
        expect(row?.preset).toBe("health_first");
    });

    test("a switch on a member who follows the household does not give them a choice", async () => {
        await post(memberId, { intent: "warn_traces", value: "0" });
        const row = await store().getMember(householdId, memberId);
        expect(row?.preset).toBe("household");
        const html = await (await get(memberId)).text();
        expect(switchState(html, "Use household default")).toBe("true");
    });

    for (const [name, fields, error] of [
        [
            "all-zero weights",
            {
                ...CUSTOM,
                weight_nutrition: "0",
                weight_processing: "0",
                weight_additives: "0",
                weight_environment: "0",
            },
            "Give at least one part a weight above 0.",
        ],
        [
            "a weight above 100",
            { ...CUSTOM, weight_nutrition: "101" },
            "Each weight is a whole number from 0 to 100.",
        ],
        [
            "a negative weight",
            { ...CUSTOM, weight_processing: "-5" },
            "Each weight is a whole number from 0 to 100.",
        ],
        [
            "a fractional weight",
            { ...CUSTOM, weight_additives: "12.5" },
            "Each weight is a whole number from 0 to 100.",
        ],
        [
            "an empty weight",
            { ...CUSTOM, weight_environment: "" },
            "Each weight is a whole number from 0 to 100.",
        ],
        [
            "a missing weight",
            {
                intent: "choice",
                preset: "custom",
                weight_nutrition: "10",
            },
            "Each weight is a whole number from 0 to 100.",
        ],
    ] as const) {
        test(`${name} is refused in place with the error, and nothing is saved`, async () => {
            await post(memberId, { intent: "choice", preset: "planet" });
            const res = await post(memberId, { ...fields });
            expect(res.status).toBe(400);
            const html = await res.text();
            expect(html).toContain('role="alert"');
            expect(html).toContain(error);
            // Custom stays selected with what was typed, to fix and resend.
            expect(checkedPreset(html)).toBe("custom");
            const row = await store().getMember(householdId, memberId);
            expect(row?.preset).toBe("planet");
        });
    }

    test("an unknown preset is refused", async () => {
        const res = await post(memberId, { intent: "choice", preset: "nope" });
        expect(res.status).toBe(400);
        expect(await store().getMember(householdId, memberId)).toBeNull();
    });

    test("an unknown intent is refused", async () => {
        const res = await post(memberId, { intent: "wipe" });
        expect(res.status).toBe(400);
    });

    test("Use household default clears the member's own choice and keeps the switches", async () => {
        await post(memberId, CUSTOM);
        await post(memberId, { intent: "warn_traces", value: "0" });
        const res = await post(memberId, { intent: "household" });
        expect(res.status).toBe(303);
        const row = await store().getMember(householdId, memberId);
        expect(row).toMatchObject({
            preset: "household",
            weights: null,
            warnTraces: false,
            compareGoals: true,
        });
    });

    test("a member's post to the household default is refused with 403 and writes nothing", async () => {
        const res = await post(
            memberId,
            { intent: "choice", preset: "planet" },
            HOUSEHOLD_PATH,
        );
        expect(res.status).toBe(403);
        expect(await store().getHouseholdDefault(householdId)).toBeNull();
        const page = await get(memberId, HOUSEHOLD_PATH);
        expect(page.status).toBe(403);
        // The refusal says what the member cannot do, not that they need a membership.
        const text = await page.text();
        expect(text).toContain(
            "Only an owner or admin can change the household default.",
        );
        expect(text).not.toContain("household membership");
    });

    test("picking a share in a weight's pull-down saves weights that show that share", async () => {
        // What the Nutrition pull-down posts for 60% from 40/25/20/15.
        const res = await post(ownerId, {
            intent: "choice",
            preset: "custom",
            weight_nutrition: "60",
            weight_processing: "17",
            weight_additives: "13",
            weight_environment: "10",
        });
        expect(res.status).toBe(303);
        const html = await (await get(ownerId)).text();
        expect(html).toMatch(
            /Nutrition<\/span>[\s\S]*?fd-item-row__value">60%</,
        );
        expect(html).toMatch(
            /Processing<\/span>[\s\S]*?fd-item-row__value">17%</,
        );
        expect(html).toContain(">100%</");
    });

    test("an owner and an admin set the household default", async () => {
        const res = await post(
            ownerId,
            { intent: "choice", preset: "less_processed" },
            HOUSEHOLD_PATH,
        );
        expect(res.status).toBe(303);
        // Back to the editor: the default saves as it changes.
        expect(res.headers.get("location")).toBe(
            "/settings/product-score/household",
        );
        expect(await store().getHouseholdDefault(householdId)).toEqual({
            preset: "less_processed",
            weights: null,
        });
        const viaAdmin = await post(adminId, { ...CUSTOM }, HOUSEHOLD_PATH);
        expect(viaAdmin.status).toBe(303);
        expect(
            (await store().getHouseholdDefault(householdId))?.weights,
        ).toEqual({
            nutrition: 10,
            processing: 70,
            additives: 20,
            environment: 0,
        });
    });

    test("the household default editor refuses bad weights in place", async () => {
        const res = await post(
            ownerId,
            {
                ...CUSTOM,
                weight_nutrition: "0",
                weight_processing: "0",
                weight_additives: "0",
            },
            HOUSEHOLD_PATH,
        );
        expect(res.status).toBe(400);
        const html = await res.text();
        expect(html).toContain("Give at least one part a weight above 0.");
        expect(await store().getHouseholdDefault(householdId)).toBeNull();
    });

    test("a member sees the household default and follows it; an admin gets a link to edit it", async () => {
        await post(
            ownerId,
            { intent: "choice", preset: "planet" },
            HOUSEHOLD_PATH,
        );
        const memberHtml = await (await get(memberId)).text();
        expect(memberHtml).toMatch(/>Use household default<[\s\S]*?>Planet</);
        expect(switchState(memberHtml, "Use household default")).toBe("true");
        expect(checkedPreset(memberHtml)).toBe("planet");
        expect(memberHtml).not.toContain(
            'href="/settings/product-score/household"',
        );
        const adminHtml = await (await get(adminId)).text();
        expect(adminHtml).toContain('href="/settings/product-score/household"');
        const editor = await (await get(adminId, HOUSEHOLD_PATH)).text();
        expect(checkedPreset(editor)).toBe("planet");
    });

    test("the household editor shows the default, not the admin's own choice", async () => {
        await post(adminId, { intent: "choice", preset: "health_first" });
        const editor = await (await get(adminId, HOUSEHOLD_PATH)).text();
        expect(checkedPreset(editor)).toBe("balanced");
    });

    test("clearing the household default goes back to Balanced", async () => {
        await post(
            ownerId,
            { intent: "choice", preset: "planet" },
            HOUSEHOLD_PATH,
        );
        const res = await post(ownerId, { intent: "clear" }, HOUSEHOLD_PATH);
        expect(res.status).toBe(303);
        // Stays on the household editor, as a choice does.
        expect(res.headers.get("location")).toBe(
            "/settings/product-score/household",
        );
        expect(await store().getHouseholdDefault(householdId)).toBeNull();
        const html = await (await get(memberId)).text();
        expect(checkedPreset(html)).toBe("balanced");
    });

    test("a posted user id is ignored: the write is always the session member's", async () => {
        await post(memberId, {
            intent: "choice",
            preset: "planet",
            user_id: ownerId,
        });
        expect(await store().getMember(householdId, ownerId)).toBeNull();
        expect((await store().getMember(householdId, memberId))?.preset).toBe(
            "planet",
        );
    });
});
