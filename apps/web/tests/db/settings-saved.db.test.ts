import { beforeEach, describe, expect, test } from "bun:test";
import { Hono } from "hono";
import { describeDb, realApiAvailable } from "../support/db.js";
import { useRealApi } from "../support/web-db.js";
import { seedFood, seedHousehold, seedMember } from "../support/fixtures.js";
import type { WebDb } from "../support/web-db.js";
import { householdRoutes } from "../../src/web/routes/household.js";
import { settingsRoutes } from "../../src/web/routes/settings.js";

// The real api for this file's describes (set inside each one).
let web: WebDb;

process.env.SESSION_SECRET ||= "01234567890123456789012345678901";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";

const app = new Hono();
app.route("/", settingsRoutes);
app.route("/", householdRoutes);

async function cookie(userId: string): Promise<string> {
    return await web.cookieOf(userId);
}

async function get(userId: string, path = "/settings/saved") {
    return app.request(`http://test${path}`, {
        headers: { cookie: await cookie(userId) },
    });
}

async function post(userId: string, path: string, fields: [string, string][]) {
    return app.request(`http://test${path}`, {
        method: "POST",
        headers: {
            cookie: await cookie(userId),
            "content-type": "application/x-www-form-urlencoded",
        },
        body: new URLSearchParams(fields).toString(),
    });
}

/** What the Edit sheet posts for a food it was opened on, with a few changes. */
function editFields(over: Record<string, string> = {}): [string, string][] {
    const base: Record<string, string> = {
        name: "Eggs",
        brand: "",
        alias_lines: "",
        default_unit: "each",
        grams_per_each: "50",
        grams_per_ml: "",
        calories: "155",
        protein_g: "13",
        carbs_g: "1",
        fat_g: "11",
        fiber_g: "",
        sugar_g: "",
        alcohol_g: "",
        caffeine_mg: "",
        archived: "0",
        ...over,
    };
    return [...Object.entries(base), ["allergens", "egg"]];
}

describeDb(realApiAvailable, "settings saved foods & recipes", (getCtx) => {
    web = useRealApi(getCtx);
    web = useRealApi(getCtx);
    let householdId: string;
    const users: Record<"owner" | "admin" | "member", string> = {
        owner: "",
        admin: "",
        member: "",
    };

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        const seeded = await seedHousehold(sql);
        householdId = seeded.householdId;
        users.owner = seeded.userId;
        users.admin = await seedMember(sql, householdId, { role: "admin" });
        users.member = await seedMember(sql, householdId, { role: "member" });
    });

    for (const role of ["owner", "admin", "member"] as const) {
        test(`${role}: the page offers Edit, Merge and Delete on a food, and the Edit sheet saves it`, async () => {
            const { sql } = getCtx();
            const eggs = await seedFood(sql, householdId, { name: "Eggs" });
            await seedFood(sql, householdId, { name: "Milk" });
            const page = await get(users[role]);
            expect(page.status).toBe(200);
            const html = await page.text();
            expect(html).toContain('aria-label="Actions for Eggs"');
            expect(html).toContain('commandfor="fd-saved-edit"');
            expect(html).toContain('commandfor="foods-merge"');
            expect(html).toContain(
                `action="/settings/household/items/${eggs}/archive"`,
            );

            const saved = await post(
                users[role],
                `/settings/household/items/${eggs}`,
                editFields({ name: "Large eggs", calories: "160" }),
            );
            expect(saved.status).toBe(303);
            expect(saved.headers.get("location")).toBe("/settings/saved");
            expect(saved.headers.get("set-cookie") ?? "").not.toContain(
                "foodable_toast",
            );
            const [row] = await sql`
                select name, calories, grams_per_each, allergens
                from public.foods where id = ${eggs}
            `;
            expect(row.name).toBe("Large eggs");
            expect(Number(row.calories)).toBe(160);
            expect(Number(row.grams_per_each)).toBe(50);
            expect(row.allergens).toEqual(["egg"]);
        });
    }

    test("?food= opens that food's edit sheet on load, filled with it; an unknown or another household's food opens none", async () => {
        const { sql } = getCtx();
        const eggs = await seedFood(sql, householdId, { name: "Eggs" });
        await seedFood(sql, householdId, { name: "Milk" });
        const elsewhere = await seedHousehold(sql);
        const theirs = await seedFood(sql, elsewhere.householdId, {
            name: "Secret sauce",
        });
        const page = await get(users.member, `/settings/saved?food=${eggs}`);
        expect(page.status).toBe(200);
        const sheet = (await page.text()).match(
            /<dialog[^>]*id="fd-saved-edit"[\s\S]*?<\/dialog>/,
        )![0];
        expect(sheet).toContain("data-sheet-open-on-load");
        expect(sheet).toContain(`action="/settings/household/items/${eggs}"`);
        expect(sheet).toMatch(/name="name"[^>]*value="Eggs"/);
        for (const id of [crypto.randomUUID(), "nonsense", theirs]) {
            const none = await get(users.member, `/settings/saved?food=${id}`);
            expect(none.status).toBe(200);
            const html = await none.text();
            expect(html).not.toContain("data-sheet-open-on-load");
            expect(html).not.toContain("Secret sauce");
        }
        // Without it the page is as it was: no sheet open.
        expect(await (await get(users.member)).text()).not.toContain(
            "data-sheet-open-on-load",
        );
    });

    test("a refused edit answers 400 and reopens the one sheet with that food and the refusal", async () => {
        const { sql } = getCtx();
        const eggs = await seedFood(sql, householdId, { name: "Eggs" });
        const refused = await post(
            users.owner,
            `/settings/household/items/${eggs}`,
            editFields({ name: "" }),
        );
        expect(refused.status).toBe(400);
        const html = await refused.text();
        const sheet = html.match(
            /<dialog[^>]*id="fd-saved-edit"[\s\S]*?<\/dialog>/,
        )![0];
        expect(sheet).toContain("data-sheet-open-on-load");
        expect(sheet).toContain(`action="/settings/household/items/${eggs}"`);
        // The refusal sits under the Name field, which is empty as typed.
        expect(sheet).toMatch(
            /fd-field--invalid[\s\S]*?id="fd-saved-edit-name-error">Enter a food name\./,
        );
        const [row] = await sql`
            select name from public.foods where id = ${eggs}
        `;
        expect(row.name).toBe("Eggs");
    });

    test("a refused edit reopens with what was typed, not the stored values", async () => {
        const { sql } = getCtx();
        const eggs = await seedFood(sql, householdId, { name: "Eggs" });
        await seedFood(sql, householdId, { name: "Milk" });
        const refused = await post(
            users.owner,
            `/settings/household/items/${eggs}`,
            editFields({
                name: "Milk",
                calories: "999",
                alias_lines: "barn eggs\nsalt, kosher",
            }),
        );
        expect(refused.status).toBe(400);
        const sheet = (await refused.text()).match(
            /<dialog[^>]*id="fd-saved-edit"[\s\S]*?<\/dialog>/,
        )![0];
        const value = (name: string) =>
            sheet.match(new RegExp(`name="${name}"[^>]*value="([^"]*)"`))?.[1];
        expect(value("name")).toBe("Milk");
        expect(value("calories")).toBe("999");
        expect(sheet).toContain(">barn eggs\nsalt, kosher</textarea>");
        expect(sheet).toContain('name="allergens" value="egg" checked');
        expect(sheet).toContain("That food already exists.");
    });

    test("saving the Edit sheet as opened changes nothing, an alias with a comma included", async () => {
        const { sql } = getCtx();
        const salt = await seedFood(sql, householdId, { name: "Salt" });
        await sql`insert into public.food_aliases (household_id, alias, food_id)
            values (${householdId}, 'salt, kosher', ${salt}),
                   (${householdId}, 'table salt', ${salt})`;
        const aliases = async () =>
            (
                await sql`select alias from public.food_aliases
                    where food_id = ${salt} order by alias`
            ).map((r: { alias: string }) => r.alias);
        const before = await aliases();
        const html = await (await get(users.owner)).text();
        const filled = html.match(
            /commandfor="fd-saved-edit" data-fd-menu-set="([^"]*)"/,
        )![1]!;
        const set = JSON.parse(
            filled
                .replace(/&quot;/g, '"')
                .replace(/&#39;/g, "'")
                .replace(/&lt;/g, "<")
                .replace(/&gt;/g, ">")
                .replace(/&amp;/g, "&"),
        ) as Record<string, string | string[]>;
        expect(set.alias_lines).toBe("salt, kosher\ntable salt");
        const fields: [string, string][] = [];
        for (const [key, value] of Object.entries(set)) {
            if (key === "@action") continue;
            for (const v of Array.isArray(value) ? value : [value]) {
                fields.push([key, v]);
            }
        }
        fields.push(["archived", "0"]);
        const saved = await post(users.owner, String(set["@action"]), fields);
        expect(saved.status).toBe(303);
        expect(await aliases()).toEqual(before);
    });

    test("aliases are the person's to edit: lines replace them, a form with no alias field leaves them", async () => {
        const { sql } = getCtx();
        const eggs = await seedFood(sql, householdId, { name: "Eggs" });
        await sql`insert into public.food_aliases (household_id, alias, food_id)
            values (${householdId}, 'hen fruit', ${eggs})`;
        const aliases = async () =>
            (
                await sql`select alias from public.food_aliases
                    where food_id = ${eggs} order by alias`
            ).map((r: { alias: string }) => r.alias);
        const withoutAliasField = editFields().filter(
            ([key]) => key !== "alias_lines",
        );
        expect(
            (
                await post(
                    users.owner,
                    `/settings/household/items/${eggs}`,
                    withoutAliasField,
                )
            ).status,
        ).toBe(303);
        expect(await aliases()).toEqual(["hen fruit"]);
        expect(
            (
                await post(
                    users.owner,
                    `/settings/household/items/${eggs}`,
                    editFields({ alias_lines: "barn eggs\r\nfarm, fresh" }),
                )
            ).status,
        ).toBe(303);
        expect(await aliases()).toEqual(["barn eggs", "farm, fresh"]);
        // The older comma-separated field still works for other callers.
        const legacy = editFields().filter(([key]) => key !== "alias_lines");
        legacy.push(["aliases", "one, two"]);
        expect(
            (
                await post(
                    users.owner,
                    `/settings/household/items/${eggs}`,
                    legacy,
                )
            ).status,
        ).toBe(303);
        expect(await aliases()).toEqual(["one", "two"]);
    });

    test("Merge from a row posts the kept and merged food to the household's merge route", async () => {
        const { sql } = getCtx();
        const eggs = await seedFood(sql, householdId, { name: "Eggs" });
        const milk = await seedFood(sql, householdId, { name: "Milk" });
        const html = await (await get(users.owner)).text();
        // One sheet for every row: Keep as radio rows, the merged food a hidden
        // field the row's item fills, and the item sets the merged food and
        // leaves Keep for the person to choose.
        expect(html).toContain(`name="keep_id"`);
        expect(html).toContain(`name="drop_id"`);
        const fills = [
            ...html.matchAll(
                /commandfor="foods-merge" data-fd-menu-set="([^"]*)"/g,
            ),
        ].map((m) => m[1]!);
        expect(fills).toHaveLength(2);
        for (const fill of fills) {
            const set = JSON.parse(fill.replace(/&quot;/g, '"')) as Record<
                string,
                string
            >;
            expect(set.keep_id).toBe("");
            expect(set.drop_id).toBeTruthy();
        }
        const merged = await post(
            users.member,
            "/settings/household/items/merge",
            [
                ["keep_id", eggs],
                ["drop_id", milk],
            ],
        );
        expect(merged.status).toBe(303);
        expect(merged.headers.get("location")).toBe("/settings/saved");
        const rows = await sql`
            select id, archived_at from public.foods
            where household_id = ${householdId} and id in (${eggs}, ${milk})
        `;
        const archived = rows.filter(
            (r: { archived_at: unknown }) => r.archived_at != null,
        );
        expect(rows.length - archived.length).toBe(1);
    });

    test("a refused merge reopens the merge sheet with the refusal in it", async () => {
        const { sql } = getCtx();
        const eggs = await seedFood(sql, householdId, { name: "Eggs" });
        await seedFood(sql, householdId, { name: "Milk" });
        const refused = await post(
            users.owner,
            "/settings/household/items/merge",
            [
                ["keep_id", eggs],
                ["drop_id", eggs],
            ],
        );
        expect(refused.status).toBe(400);
        const html = await refused.text();
        const sheet = html.match(
            /<dialog[^>]*id="foods-merge"[\s\S]*?<\/dialog>/,
        )![0];
        expect(sheet).toContain("data-sheet-open-on-load");
        expect(sheet).toContain('role="alert"');
    });

    test("a merge sent with no Keep is refused in place and changes nothing", async () => {
        const { sql } = getCtx();
        await seedFood(sql, householdId, { name: "Eggs" });
        const milk = await seedFood(sql, householdId, { name: "Milk" });
        const refused = await post(
            users.owner,
            "/settings/household/items/merge",
            [
                ["keep_id", ""],
                ["drop_id", milk],
            ],
        );
        expect(refused.status).toBe(400);
        const html = await refused.text();
        expect(html).toContain("Choose the food to keep.");
        const [row] = await sql`
            select archived_at from public.foods where id = ${milk}
        `;
        expect(row.archived_at).toBeNull();
    });

    test("Delete archives the food and goes back to Saved with no toast", async () => {
        const { sql } = getCtx();
        const eggs = await seedFood(sql, householdId, { name: "Eggs" });
        const res = await post(
            users.member,
            `/settings/household/items/${eggs}/archive`,
            [],
        );
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/settings/saved");
        expect(res.headers.get("set-cookie") ?? "").not.toContain(
            "foodable_toast",
        );
        const [row] = await sql`
            select archived_at from public.foods where id = ${eggs}
        `;
        expect(row.archived_at).not.toBeNull();
    });

    describe("a quick-logged food", () => {
        /** A quick log through the api: a food of one serving's numbers, marked. */
        async function quickLog(
            macros: Record<string, number> = {
                calories: 850,
                protein_g: 35,
                carbs_g: 90,
                fat_g: 38,
            },
        ): Promise<string> {
            const { sql } = getCtx();
            await web.as(users.owner, "POST", "/api/v1/nutrition/meals", {
                description: "Burrito",
                meal_type: "dinner",
                ...macros,
            });
            const [row] = await sql`
                select id::text as id from public.foods
                where household_id = ${householdId} and name = 'Burrito'
            `;
            return row.id as string;
        }

        const stored = async (id: string) => {
            const [row] = await getCtx().sql`
                select name, quick_logged, calories::float8 as calories,
                    protein_g::float8 as protein_g, carbs_g::float8 as carbs_g,
                    fat_g::float8 as fat_g, fiber_g::float8 as fiber_g,
                    grams_per_each::float8 as grams_per_each
                from public.foods where id = ${id}
            `;
            return row as {
                name: string;
                quick_logged: boolean;
                calories: number | null;
                protein_g: number | null;
                carbs_g: number | null;
                fat_g: number | null;
                fiber_g: number | null;
                grams_per_each: number | null;
            };
        };

        /** What the quick Edit sheet of this food posts as opened, changed by `over`. */
        async function posted(
            id: string,
            over: Record<string, string> = {},
        ): Promise<[string, string][]> {
            const html = await (await get(users.owner)).text();
            const filled = html.match(
                new RegExp(
                    `commandfor="fd-saved-edit-quick" data-fd-menu-set="([^"]*)"`,
                ),
            )![1]!;
            const set = JSON.parse(
                filled
                    .replace(/&quot;/g, '"')
                    .replace(/&#39;/g, "'")
                    .replace(/&lt;/g, "<")
                    .replace(/&gt;/g, ">")
                    .replace(/&amp;/g, "&"),
            ) as Record<string, string | string[]>;
            expect(set["@action"]).toBe(`/settings/household/items/${id}`);
            const fields: [string, string][] = [];
            for (const [key, value] of Object.entries({ ...set, ...over })) {
                if (key === "@action") continue;
                for (const v of Array.isArray(value) ? value : [value]) {
                    fields.push([key, v]);
                }
            }
            fields.push(["archived", "0"]);
            return fields;
        }

        const save = async (id: string, fields: [string, string][]) =>
            await post(users.owner, `/settings/household/items/${id}`, fields);

        test("Saved foods says per serving, and its Edit sheet is the one that says what changing a macro does", async () => {
            const id = await quickLog();
            const html = await (await get(users.owner)).text();
            expect(html).toContain("850 kcal per serving");
            expect(html).not.toContain("850 kcal / 100 g");
            expect(html).toContain(`commandfor="fd-saved-edit-quick"`);
            expect(html).toContain("Calories per serving");
            expect(html).toContain("makes all four per 100 g");
            expect((await stored(id)).quick_logged).toBe(true);
        });

        test("under a usual product with numbers its row reads the usual's per 100 g, and its Edit sheet still holds its own", async () => {
            const { sql } = getCtx();
            const id = await quickLog();
            const [product] = await sql`
                insert into public.foods (
                    household_id, kind, name, normalized_name, default_unit,
                    allergens, calories, protein_g, carbs_g, fat_g,
                    grams_per_each, generic_food_id, brand
                ) values (
                    ${householdId}, 'food', 'Market burrito', 'market burrito',
                    'g', ${sql.array([], "text")}, 200, 8, 25, 7, 250, ${id},
                    'Market'
                ) returning id::text as id
            `;
            await sql`
                update public.foods set usual_product_id = ${product.id}
                where id = ${id}
            `;
            const html = await (await get(users.owner)).text();
            const row = html.match(
                /<li class="fd-item-row[^"]*"[^>]*>(?:(?!<\/li>)[\s\S])*?title="Burrito"[\s\S]*?<\/li>/,
            )![0];
            expect(row).toContain("200 kcal / 100 g");
            expect(row).not.toContain("per serving");
            // The sheet it opens holds the food's own numbers, and says so.
            expect(row).toContain("&quot;calories&quot;:&quot;850&quot;");
            expect(row).toContain('commandfor="fd-saved-edit-quick"');
            expect(html).toContain("Calories per serving");
            // And saving it as opened still moves nothing.
            const before = await stored(id);
            expect((await save(id, await posted(id))).status).toBe(303);
            expect(await stored(id)).toEqual(before);
        });

        test("saved with nothing changed it stays marked and no number moves", async () => {
            const id = await quickLog();
            const before = await stored(id);
            const res = await save(id, await posted(id));
            expect(res.status).toBe(303);
            expect(await stored(id)).toEqual(before);
            expect(before.quick_logged).toBe(true);
        });

        test("fractional macros come back from the sheet as they were typed, so saving unchanged ends no mark", async () => {
            const id = await quickLog({
                calories: 612.5,
                protein_g: 28.25,
                carbs_g: 71.4,
                fat_g: 19.9,
            });
            const before = await stored(id);
            const res = await save(id, await posted(id));
            expect(res.status).toBe(303);
            expect(await stored(id)).toEqual(before);
            expect(before).toMatchObject({
                quick_logged: true,
                calories: 612.5,
                protein_g: 28.25,
            });
        });

        test("changing one macro ends the mark: the four are per 100 g now", async () => {
            const id = await quickLog();
            const res = await save(id, await posted(id, { calories: "900" }));
            expect(res.status).toBe(303);
            expect(await stored(id)).toMatchObject({
                quick_logged: false,
                calories: 900,
                protein_g: 35,
                carbs_g: 90,
                fat_g: 38,
            });
        });

        test("changing only the fiber keeps the mark and every macro", async () => {
            const id = await quickLog();
            const res = await save(id, await posted(id, { fiber_g: "6" }));
            expect(res.status).toBe(303);
            expect(await stored(id)).toMatchObject({
                quick_logged: true,
                fiber_g: 6,
                calories: 850,
                protein_g: 35,
                carbs_g: 90,
                fat_g: 38,
            });
        });

        test("a refused Calories reopens its sheet with the error and the sentence, the input described by both, and stores nothing", async () => {
            const id = await quickLog();
            const before = await stored(id);
            const refused = await save(
                id,
                await posted(id, { calories: "-5" }),
            );
            expect(refused.status).toBe(400);
            const html = await refused.text();
            const sheet = html.match(
                /<dialog[^>]*id="fd-saved-edit-quick"[\s\S]*?<\/dialog>/,
            )![0];
            expect(sheet).toContain("data-sheet-open-on-load");
            expect(sheet).toContain(
                '<span class="fd-field__error" id="fd-saved-edit-quick-calories-error">Nutrition values cannot be negative.</span><span class="fd-field__hint" id="fd-saved-edit-quick-calories-hint">These numbers are for one serving.',
            );
            const calories = /<input[^>]*name="calories"[^>]*>/.exec(sheet)![0];
            expect(calories).toContain('value="-5"');
            expect(calories).toContain('aria-invalid="true"');
            expect(calories).toContain(
                'aria-describedby="fd-saved-edit-quick-calories-error fd-saved-edit-quick-calories-hint"',
            );
            expect(await stored(id)).toEqual(before);
        });

        test("changing only the name keeps the mark and every number", async () => {
            const id = await quickLog();
            const res = await save(
                id,
                await posted(id, { name: "Big burrito" }),
            );
            expect(res.status).toBe(303);
            expect(await stored(id)).toMatchObject({
                name: "Big burrito",
                quick_logged: true,
                calories: 850,
                protein_g: 35,
                carbs_g: 90,
                fat_g: 38,
            });
        });

        test("changing only the weight per piece keeps the mark, and each still reads the typed numbers", async () => {
            const id = await quickLog();
            const res = await save(
                id,
                await posted(id, { grams_per_each: "340" }),
            );
            expect(res.status).toBe(303);
            expect(await stored(id)).toMatchObject({
                quick_logged: true,
                grams_per_each: 340,
                calories: 850,
            });
            // The api still says one serving's numbers are in use: the weight
            // changes nothing while the mark stands.
            const rows = await web.as(
                users.owner,
                "GET",
                "/api/v1/foods/food-rows",
            );
            const row = rows.foods.find((f: { id: string }) => f.id === id);
            expect(row).toMatchObject({
                quick_logged: true,
                per_serving: true,
            });
        });
    });
});
