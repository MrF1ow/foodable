// The Log result's "Add to groceries" sheet, through the web in front of the
// real api: the page asks for this recipe's ingredients, the sheet posts the
// ticked rows with its key, and the page comes back on the same days with what
// the add did on its Logged line, once. The same form sent twice adds once; an old page's post still works.
import { beforeEach, describe, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import {
    seedFood,
    seedGroceryStore,
    seedHousehold,
    seedRecipe,
} from "../support/fixtures.js";
import { useRealApi } from "../support/web-db.js";
import {
    decodeToastFlash,
    readToastCookie,
    TOAST_COOKIE,
} from "../../src/web/components/toast.js";
import { formatToastText } from "../../src/web/components/toast.js";
import { textOf } from "../../src/web/components/v2/test-helpers.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

type Res = {
    status: number;
    location: string | null;
    html: string;
    /** The toast's words, as the page shows them. */
    said: string | null;
    /** The cookie that carries an add's outcome to the page, or clears it. */
    outcome: string | undefined;
};

const outcomeOf = (res: Response) =>
    res.headers
        .getSetCookie()
        .find((h) => h.startsWith("foodable_grocery_outcome="));

/** The words beside the button on the Logged line. */
function lineOf(html: string): string {
    const at = html.indexOf('<div class="fd-recipe-logged__add">');
    if (at < 0) throw new Error("no Logged line with a button in the page");
    return textOf(html.slice(at, html.indexOf("<button", at))).replace(
        / ·$/,
        "",
    );
}

function saidOf(res: Response): string | null {
    const cookie = res.headers
        .getSetCookie()
        .map((h) => h.split(";")[0] ?? "")
        .find((h) => h.startsWith(`${TOAST_COOKIE}=`));
    const flash = cookie
        ? decodeToastFlash(readToastCookie(cookie) ?? "")
        : null;
    return flash ? formatToastText(flash.key, flash.params) : null;
}

function sheetOf(html: string, id: string): string {
    const at = html.indexOf(`id="${id}"`);
    if (at < 0) throw new Error(`no sheet ${id} in the page`);
    return html.slice(at, html.indexOf("</dialog>", at));
}

const unescape = (text: string) =>
    text
        .replaceAll("&quot;", '"')
        .replaceAll("&#39;", "'")
        .replaceAll("&lt;", "<")
        .replaceAll("&gt;", ">")
        .replaceAll("&amp;", "&");

/** The form the grocery sheet would post: its hidden fields and the rows ticked as drawn. */
function sheetForm(html: string): {
    fields: [string, string][];
    picks: { value: string; name: string; checked: boolean }[];
} {
    const sheet = sheetOf(html, "fd-recipe-grocery-sheet");
    const fields: [string, string][] = [];
    const picks: { value: string; name: string; checked: boolean }[] = [];
    for (const [tag] of sheet.matchAll(/<input\b[^>]*>/g)) {
        const attr = (name: string) =>
            unescape(tag.match(new RegExp(`\\s${name}="([^"]*)"`))?.[1] ?? "");
        if (attr("name") === "pick") {
            const value = attr("value");
            picks.push({
                value,
                name: (JSON.parse(value) as { n: string }).n,
                checked: / checked(\s|>|=)/.test(tag),
            });
        } else if (attr("type") === "hidden") {
            fields.push([attr("name"), attr("value")]);
        }
    }
    return { fields, picks };
}

/** A day in the household's zone (UTC here: no profile zone is set). */
function dayFromToday(offset: number): string {
    return new Date(Date.now() + offset * 86_400_000)
        .toISOString()
        .slice(0, 10);
}

describeDb(
    realApiAvailable,
    "Recipes › Add to groceries after a Log",
    (getCtx) => {
        const web = useRealApi(getCtx);
        let ALICE: string;
        let householdId: string;
        let recipeId: string;
        let flour: string;
        let rice: string;
        let milk: string;
        const sql = () => getCtx().sql;

        beforeEach(async () => {
            const { truncateAll } = getCtx();
            await truncateAll();
            ({ userId: ALICE, householdId } = await seedHousehold(sql()));
            flour = await seedFood(sql(), householdId, { name: "Flour" });
            rice = await seedFood(sql(), householdId, { name: "Rice" });
            milk = await seedFood(sql(), householdId, { name: "Milk" });
            await sql()`
            update public.foods set default_unit = 'g', calories = 364, protein_g = 10,
                carbs_g = 76, fat_g = 1
            where id in (${flour}::uuid, ${rice}::uuid, ${milk}::uuid)
        `;
            ({ id: recipeId } = await seedRecipe(sql(), householdId, ALICE, {
                name: "Pancakes",
                yieldPortions: 1,
                ingredients: [
                    { name: "Flour", amount: 100, unit: "g" },
                    { name: "Rice", amount: 200, unit: "g" },
                ],
            }));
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

        async function get(path: string, cookie = ""): Promise<Res> {
            const res = await app.request(`http://x${path}`, {
                headers: { cookie: (await web.cookieOf(ALICE)) + cookie },
            });
            return {
                status: res.status,
                location: res.headers.get("location"),
                html: await res.text(),
                said: saidOf(res),
                outcome: outcomeOf(res),
            };
        }

        async function post(
            path: string,
            fields: [string, string][],
        ): Promise<Res> {
            const res = await app.request(`http://x${path}`, {
                method: "POST",
                headers: {
                    cookie: await web.cookieOf(ALICE),
                    "content-type": "application/x-www-form-urlencoded",
                },
                body: new URLSearchParams(fields).toString(),
            });
            return {
                status: res.status,
                location: res.headers.get("location"),
                html: await res.text(),
                said: saidOf(res),
                outcome: outcomeOf(res),
            };
        }

        /** Log the recipe on a day, as the Log sheet does; the page it lands on. */
        async function logOn(day: string, key: string): Promise<Res> {
            const logged = await post(`/recipes/${recipeId}/log`, [
                ["date", day],
                ["meal_type", "dinner"],
                ["person", ALICE],
                [`portions_${ALICE}`, "1"],
                ["submit_key", key],
            ]);
            expect(logged.status).toBe(303);
            expect(logged.location).toBe(
                `/recipes/${recipeId}?logged=${day}&log_key=${key}`,
            );
            return get(logged.location!);
        }

        /** What the sheet posts: its hidden fields and the rows `ticked` says. */
        function sendOf(
            page: Res,
            ticked: (row: { name: string; checked: boolean }) => boolean,
        ): [string, string][] {
            const { fields, picks } = sheetForm(page.html);
            return [
                ...fields,
                ...picks
                    .filter(ticked)
                    .map((p): [string, string] => ["pick", p.value]),
            ];
        }

        const groceryFoods = async () =>
            (
                await sql()`select food_id::text as id from public.grocery_lines order by food_id`
            ).map((r: { id: string }) => r.id);

        const add = (form: [string, string][]) =>
            post(`/recipes/${recipeId}/log/add-missing`, form);

        /** The page an add goes back to, with its cookies, as a browser opens it. */
        const after = (res: Res) => {
            expect(res.said).toBeNull();
            return get(res.location!, `; ${res.outcome?.split(";")[0] ?? ""}`);
        };
        const lineAfter = async (res: Res) => lineOf((await after(res)).html);

        test("the sheet's rows are ticked as the api says, and its add comes back on the same days with what was added", async () => {
            const day = dayFromToday(1);
            const page = await logOn(day, "k1");
            expect(page.html).toContain("1 missing");
            const { picks } = sheetForm(page.html);
            expect(picks.map((p) => [p.name, p.checked])).toEqual([
                ["Flour", false],
                ["Rice", true],
            ]);
            const res = await add(sendOf(page, (p) => p.checked));
            expect(res.status).toBe(303);
            expect(res.location).toBe(
                `/recipes/${recipeId}?logged=${day}&log_key=k1`,
            );
            expect(await groceryFoods()).toEqual([rice]);
            // The page it comes back to says so once, and has a fresh sheet.
            const back = await after(res);
            expect(lineOf(back.html)).toBe("Added");
            expect(back.outcome).toContain("Max-Age=0");
            expect(back.outcome).toContain(`Path=/recipes/${recipeId}`);
            expect(lineOf((await get(res.location!)).html)).toBe(
                "Nothing missing",
            );
            const fresh = sheetForm(back.html);
            expect(fresh.fields.find(([n]) => n === "submit_key")![1]).not.toBe(
                sheetForm(page.html).fields.find(
                    ([n]) => n === "submit_key",
                )![1],
            );
        });

        test("the same form sent twice adds once and says the same", async () => {
            const page = await logOn(dayFromToday(1), "k2");
            const form = sendOf(page, (p) => p.checked);
            const first = await add(form);
            expect(await lineAfter(first)).toBe("Added");
            const second = await add(form);
            expect(second.status).toBe(303);
            expect(await lineAfter(second)).toBe("Added");
            const lines =
                await sql()`select amount::float8 as amount from public.grocery_lines`;
            expect(lines).toHaveLength(1);
            expect(await groceryFoods()).toEqual([rice]);
        });

        test("Back with another tick on the old sheet names it as not added", async () => {
            const page = await logOn(dayFromToday(1), "k3");
            const first = await add(sendOf(page, (p) => p.name === "Rice"));
            expect(await lineAfter(first)).toBe("Added");
            const again = await add(
                sendOf(page, (p) => p.name === "Rice" || p.name === "Flour"),
            );
            expect(await lineAfter(again)).toBe("Flour not added");
            expect(await groceryFoods()).toEqual([rice]);
        });

        test("a past day adds: the button is there, nothing starts ticked, and a ticked row goes on the list", async () => {
            const page = await logOn(dayFromToday(-3), "k4");
            expect(page.html).toContain("Add to groceries");
            expect(page.html).not.toContain("missing</span>");
            expect(page.html).not.toContain("Nothing missing");
            const { picks } = sheetForm(page.html);
            expect(picks.every((p) => !p.checked)).toBe(true);
            const res = await add(sendOf(page, (p) => p.name === "Flour"));
            expect(await lineAfter(res)).toBe("Added");
            expect(await groceryFoods()).toEqual([flour]);
        });

        test("a second log of the recipe on one day shows its own amounts, not both logs'", async () => {
            const day = dayFromToday(-3);
            const amountsOf = (page: Res) =>
                sheetForm(page.html).picks.map((p) => {
                    const { n, a, u } = JSON.parse(p.value) as {
                        n: string;
                        a: number;
                        u: string;
                    };
                    return [n, a, u];
                });
            const one = [
                ["Flour", 100, "g"],
                ["Rice", 200, "g"],
            ];
            expect(amountsOf(await logOn(day, "k6a"))).toEqual(one);
            const second = await logOn(day, "k6b");
            expect(amountsOf(second)).toEqual(one);
            expect(await sql()`select id from public.meals`).toHaveLength(2);
            // Adding the second log's rice puts one log's amount on the list.
            await add(sendOf(second, (p) => p.name === "Rice"));
            const lines =
                await sql()`select amount::float8 as amount from public.grocery_lines`;
            expect(lines.map((l: { amount: number }) => l.amount)).toEqual([
                200,
            ]);
        });

        test("a food merged away while the sheet was open is named, and the rest is added", async () => {
            const page = await logOn(dayFromToday(1), "k5");
            const form = sendOf(page, () => true);
            await web.as(ALICE, "POST", "/api/v1/foods/merges", {
                keep_id: milk,
                drop_id: rice,
            });
            const res = await add(form);
            expect(res.status).toBe(303);
            expect(await lineAfter(res)).toBe("Rice not added");
            expect(await groceryFoods()).toEqual([flour]);
        });

        test("a food that was listed since the sheet was drawn is no longer missing, and ticking it again adds it anyway", async () => {
            const page = await logOn(dayFromToday(1), "k6");
            await web.as(ALICE, "POST", "/api/v1/kitchen/grocery-lines", {
                kind: "food",
                food_id: rice,
                amount: 200,
                unit: "g",
            });
            const res = await add(sendOf(page, (p) => p.checked));
            expect(await lineAfter(res)).toBe("Nothing missing");
            // The same row, ticked by the person this time, adds on top.
            const picks = sheetForm(page.html).picks.map((p) => ({
                ...p,
                value: JSON.stringify({
                    ...(JSON.parse(p.value) as object),
                    t: false,
                }),
            }));
            const more = await add([
                ...sheetForm(page.html).fields.map(
                    ([n, v]): [string, string] =>
                        n === "submit_key" ? [n, "another-key"] : [n, v],
                ),
                ...picks
                    .filter((p) => p.name === "Rice")
                    .map((p): [string, string] => ["pick", p.value]),
            ]);
            expect(await lineAfter(more)).toBe("Added");
            const amount =
                await sql()`select amount::float8 as amount from public.grocery_lines where food_id = ${rice}::uuid`;
            expect(amount.map((r: { amount: number }) => r.amount)).toEqual([
                400,
            ]);
        });

        test("nothing ticked says nothing was added and writes nothing", async () => {
            const page = await logOn(dayFromToday(1), "k7");
            const res = await add(sendOf(page, () => false));
            expect(res.status).toBe(303);
            expect(res.said).toBe("Nothing was added. Tick a food first.");
            expect(await groceryFoods()).toEqual([]);
        });

        test("a value the sheet could not have made is refused in place, not a 500", async () => {
            const page = await logOn(dayFromToday(1), "k8");
            const form = sendOf(page, () => false);
            for (const bad of [
                "not json",
                '{"f":"x"}',
                `{"f":"${rice}"}`,
                "[1]",
            ]) {
                const res = await add([...form, ["pick", bad]]);
                expect([bad, res.status]).toEqual([bad, 400]);
                expect(res.html).toContain(
                    "That list is out of date. Open Add to groceries again.",
                );
                // The sheet is open again, on the same days.
                expect(sheetOf(res.html, "fd-recipe-grocery-sheet")).toContain(
                    "data-sheet-open-on-load",
                );
                expect(res.html).toContain("Logged ·");
            }
            expect(await groceryFoods()).toEqual([]);
        });

        test("an old open page's post (from, to, food_ids) adds only what is missing, as before", async () => {
            const day = dayFromToday(1);
            await logOn(day, "k9");
            const res = await add([
                ["from", day],
                ["to", day],
                ["food_ids[]", rice],
                ["food_ids[]", flour],
            ]);
            expect(res.status).toBe(303);
            expect(res.location).toBe(`/recipes/${recipeId}`);
            expect(await groceryFoods()).toEqual([rice]);
        });

        test("with no grocery store the whole add stops with Add a store first", async () => {
            await sql()`delete from public.grocery_sections`;
            await sql()`delete from public.grocery_stores`;
            const page = await logOn(dayFromToday(1), "k10");
            const form = sendOf(page, (p) => p.checked);
            const res = await add(form);
            expect(res.status).toBe(303);
            expect(res.said).toBe("Add a store first.");
            expect(await groceryFoods()).toEqual([]);
            // The key was not used up: with a store set up, the same sheet adds.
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
            const again = await add(form);
            expect(await lineAfter(again)).toBe("Added");
            expect(await groceryFoods()).toEqual([rice]);
        });
    },
);
