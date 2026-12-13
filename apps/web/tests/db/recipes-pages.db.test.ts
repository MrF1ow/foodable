// Recipes and a recipe's page through the web in front of the real api: the
// list and its filters, the page's sheets, the cook preview and confirm,
// favourites and the step-mention card. The plain success and refusal of
// each recipe form are in real-api-recipes.db.test.ts.
import { beforeEach, describe, expect, test } from "bun:test";
import { Context } from "hono";
import { describeDb, realApiAvailable } from "../support/db.js";
import {
    seedFood,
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
const { renderRecipesListPage } = await import("../../src/web/loaders.js");

type Res = {
    status: number;
    location: string | null;
    html: string;
    toast: ReturnType<typeof decodeToastFlash> | null;
    headers: Headers;
};

function toastOf(res: Response) {
    const cookie = res.headers
        .getSetCookie()
        .map((h) => h.split(";")[0] ?? "")
        .find((h) => h.startsWith(`${TOAST_COOKIE}=`));
    return cookie ? decodeToastFlash(readToastCookie(cookie) ?? "") : null;
}

/**
 * The cook sheet's form as a browser would post it (entities decoded), after a
 * press of Ate it (`log_meals=1`) or of Cooked it (`log_meals=0`): the buttons
 * sit outside the form and carry the value.
 */
function cookSheetBody(html: string, logMeals = "1"): URLSearchParams {
    const form = html.match(
        /<form\b[^>]*\bid="fd-recipe-cook-form"[^>]*>[\s\S]*?<\/form>/,
    )?.[0];
    if (!form) throw new Error("cook sheet form not found in page HTML");
    const decode = (v: string) =>
        v
            .replaceAll("&quot;", '"')
            .replaceAll("&#39;", "'")
            .replaceAll("&lt;", "<")
            .replaceAll("&gt;", ">")
            .replaceAll("&amp;", "&");
    const params = new URLSearchParams();
    for (const m of form.matchAll(/<input\b([^>]*)>/gi)) {
        const attrs = m[1] ?? "";
        const name = /name="([^"]+)"/.exec(attrs)?.[1];
        if (!name) continue;
        const type = /type="([^"]+)"/.exec(attrs)?.[1] ?? "text";
        if (
            (type === "checkbox" || type === "radio") &&
            !/\bchecked\b/.test(attrs)
        )
            continue;
        params.append(name, decode(/value="([^"]*)"/.exec(attrs)?.[1] ?? "on"));
    }
    params.set("log_meals", logMeals);
    return params;
}

describeDb(realApiAvailable, "Recipes and a recipe's page", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let BOB: string;
    let householdId: string;
    let recipeId: string;
    let flour: string;
    const sql = () => getCtx().sql;

    beforeEach(async () => {
        const { truncateAll } = getCtx();
        await truncateAll();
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
        await sql()`update public.recipes set prep_minutes = 10, cook_minutes = 5 where id = ${recipeId}::uuid`;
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
            headers: res.headers,
        };
    }

    async function post(
        path: string,
        body: Record<string, string> | URLSearchParams,
        who: string | null = ALICE,
    ): Promise<Res> {
        const headers: Record<string, string> = {
            "content-type": "application/x-www-form-urlencoded",
        };
        if (who) headers.cookie = await web.cookieOf(who);
        const res = await app.request(`http://x${path}`, {
            method: "POST",
            headers,
            body: new URLSearchParams(body).toString(),
        });
        return {
            status: res.status,
            location: res.headers.get("location"),
            html: await res.text(),
            toast: toastOf(res),
            headers: res.headers,
        };
    }

    async function flourLeft(): Promise<number> {
        const [row] = await sql()`
            select coalesce(sum(amount), 0)::float8 as n from public.fridge_items where food_id = ${flour}::uuid
        `;
        return row.n as number;
    }

    const cookMovements = async () =>
        (
            await sql()`select id from public.stock_movements where reason = 'cook'`
        ).length;

    async function meals() {
        return (await sql()`
            select m.meal_type, m.description, m.calories::float8 as calories, m.idempotency_key,
                i.recipe_id::text as recipe_id, i.portions::float8 as portions
            from public.meals m join public.meal_items i on i.meal_id = m.id
            where m.user_id = ${ALICE}
        `) as {
            meal_type: string;
            description: string;
            calories: number;
            idempotency_key: string;
            recipe_id: string;
            portions: number;
        }[];
    }

    async function listPage(
        userId: string,
        opts: Parameters<typeof renderRecipesListPage>[1],
    ) {
        const c = new Context(
            new Request("http://test/recipes", {
                headers: { cookie: await web.cookieOf(userId) },
            }),
        );
        c.set("userId", userId);
        return renderRecipesListPage(c, opts);
    }

    describe("the list", () => {
        test("renders the recipes and the import form", async () => {
            const page = await get("/recipes");
            expect(page.status).toBe(200);
            expect(page.html).toContain("fd-recipes-page");
            expect(page.html).toContain("Pancakes");
            expect(page.html).toContain('action="/recipes/import"');
        });

        test("the shared-recipe import form follows mcp-share-links", async () => {
            const off = await get("/recipes");
            expect(off.html).toContain('action="/recipes/import"');
            expect(off.html).not.toContain("/recipes/import-shared");
            await web.flag(ALICE, "mcp-share-links", true);
            expect((await get("/recipes")).html).toContain(
                'action="/recipes/import-shared"',
            );
        });

        test("an import error is a headline with its reason; a duplicate links the recipe there is", async () => {
            const page = await listPage(ALICE, {
                importError: "This site asks apps not to read this page.",
                importErrorReason: "Paste the recipe instead.",
            });
            expect(page.html).toContain(
                '<p class="fd-recipes-import-error__headline">This site asks apps not to read this page.</p><p class="fd-recipes-import-error__reason">Paste the recipe instead.</p>',
            );
            const dup = await listPage(ALICE, {
                importDuplicateRecipeId: recipeId,
            });
            expect(dup.html).toContain("You already have this recipe");
            expect(dup.html).toContain(recipeId);
        });

        test("?q and ?filter narrow the list, and combine", async () => {
            await seedFood(sql(), householdId, { name: "Eggs" });
            const { id: whites } = await seedRecipe(sql(), householdId, ALICE, {
                name: "Egg whites",
                yieldPortions: 1,
                ingredients: [{ name: "Eggs", amount: 2, unit: "each" }],
            });
            await sql()`update public.recipes set prep_minutes = 5, cook_minutes = 5 where id = ${whites}::uuid`;
            const { id: stew } = await seedRecipe(sql(), householdId, ALICE, {
                name: "Slow stew",
                yieldPortions: 4,
            });
            await sql()`update public.recipes set prep_minutes = 30, cook_minutes = 240 where id = ${stew}::uuid`;
            const both = (await get("/recipes?q=egg&filter=quick")).html;
            expect(both).toContain("Egg whites");
            expect(both).not.toContain("Pancakes");
            const quick = (await get("/recipes?filter=quick")).html;
            expect(quick).toContain("Pancakes");
            expect(quick).not.toContain("Slow stew");
            const named = (await get("/recipes?q=stew")).html;
            expect(named).toContain("Slow stew");
            expect(named).not.toContain("Pancakes");
            // Unknown, repeated and empty filters are ignored.
            const ignored = (await get("/recipes?filter=nope,,quick,quick"))
                .html;
            expect(ignored).toContain("Pancakes");
            expect(ignored).not.toContain("Slow stew");
        });
    });

    describe("the recipe's page", () => {
        test("renders the recipe with where its food is kept", async () => {
            const page = await get(`/recipes/${recipeId}`);
            expect(page.status).toBe(200);
            expect(page.html).toContain("fd-recipe-detail");
            expect(page.html).toContain("fd-recipe-bar");
            expect(page.html).toContain("Pantry");
        });

        test("Share is offered only while mcp-share-links is on; the ⋯ keeps the star", async () => {
            const off = (await get(`/recipes/${recipeId}`)).html;
            expect(off).not.toContain("fd-recipe-share");
            expect(off).not.toContain("/share");
            expect(off).toContain('aria-label="Actions for Pancakes"');
            expect(off).toContain("Add to favourites");
            await web.flag(ALICE, "mcp-share-links", true);
            const on = (await get(`/recipes/${recipeId}`)).html;
            expect(on).toContain('id="fd-recipe-share-sheet"');
            expect(on).toContain(`action="/recipes/${recipeId}/share"`);
            const start = on.indexOf('<header class="fd-detail-bar');
            expect(on.slice(start, on.indexOf("</header>", start))).toContain(
                'commandfor="fd-recipe-share-sheet"',
            );
        });

        test("the cook sheet previews what the cook takes, and ?cook=1 opens it", async () => {
            const page = (await get(`/recipes/${recipeId}`)).html;
            expect(page).toContain('id="fd-recipe-cook-sheet"');
            expect(page).toContain(">Takes</h3>");
            // 2 portions of a 2-portion recipe: 100 g of the 500 g, from the pantry.
            expect(page).toContain(">100 g</span>");
            expect(page).toContain(">Pantry</span>");
            expect(page).toContain(">People</h3>");
            expect(page).toContain(">Ate it</span>");
            expect(page).toContain(">Cooked it</span>");
            expect(page).toContain('name="servings"');
            expect(page).not.toContain("data-sheet-open-on-load");
            expect((await get(`/recipes/${recipeId}?cook=1`)).html).toContain(
                "data-sheet-open-on-load",
            );
        });

        test("the star item follows the viewer's own state", async () => {
            await post(`/recipes/${recipeId}/favourite`, { on: "1" }, BOB);
            const unstarred = (await get(`/recipes/${recipeId}`)).html;
            expect(unstarred).toContain("Add to favourites");
            expect(unstarred).not.toContain("Remove from favourites");
            await post(`/recipes/${recipeId}/favourite`, { on: "1" });
            expect((await get(`/recipes/${recipeId}`)).html).toContain(
                "Remove from favourites",
            );
        });
    });

    describe("the cook preview", () => {
        test("answers the preview region for that many servings and takes nothing", async () => {
            const res = await get(
                `/recipes/${recipeId}/cook/preview?servings=4`,
            );
            expect(res.status).toBe(200);
            expect(res.headers.get("cache-control")).toContain("no-store");
            expect(res.html).toContain(">200 g</span>");
            expect(res.html).toContain(">Pantry</span>");
            expect(res.html).toContain("data-fd-cook-region");
            expect(res.html).not.toContain("<html");
            expect(await flourLeft()).toBe(500);
        });

        test("names what is short when the kitchen cannot cover it", async () => {
            const html = (
                await get(`/recipes/${recipeId}/cook/preview?servings=20`)
            ).html;
            expect(html).toContain("fd-item-row--warning");
            expect(html).toMatch(/<input[^>]*type="checkbox"[^>]*disabled/);
        });

        test("refuses servings that are not more than zero", async () => {
            for (const bad of ["0", "-1", "abc", ""]) {
                expect(
                    (
                        await get(
                            `/recipes/${recipeId}/cook/preview?servings=${bad}`,
                        )
                    ).status,
                ).toBe(400);
            }
        });
    });

    describe("the cook", () => {
        const confirm = (body: URLSearchParams | Record<string, string>) =>
            post(`/recipes/${recipeId}/cook/confirm`, body);
        const sheet = async () =>
            cookSheetBody((await get(`/recipes/${recipeId}`)).html);

        test("cooks and logs exactly one portion to the chosen slot, with no toast", async () => {
            const body = await sheet();
            body.set("servings", "4");
            body.set("meal_type", "lunch");
            const res = await confirm(body);
            expect(res.status).toBe(303);
            expect(res.toast).toBeNull();
            expect(await flourLeft()).toBe(300);
            expect(await cookMovements()).toBe(1);
            const [meal, ...more] = await meals();
            expect(more).toEqual([]);
            expect(meal).toMatchObject({
                meal_type: "lunch",
                recipe_id: recipeId,
                portions: 1,
                calories: 182,
            });
            expect(meal!.description).toContain("Pancakes");
            // One meal per person per day, keyed by the sheet's submit and the day.
            expect(meal!.idempotency_key).toContain(`:${ALICE}:`);
        });

        test("a double submit cooks and logs once, with the meal switch on or off", async () => {
            for (const log of ["1", "0"]) {
                await sql()`delete from public.meal_items`;
                await sql()`delete from public.meals`;
                const body = await sheet();
                body.set("log_meals", log);
                const before = await flourLeft();
                const first = await confirm(body);
                const second = await confirm(body);
                expect([first.status, second.status]).toEqual([303, 303]);
                expect([first.toast, second.toast]).toEqual([null, null]);
                expect(await flourLeft()).toBe(before - 100);
                expect(await meals()).toHaveLength(log === "1" ? 1 : 0);
            }
        });

        test("two submits in flight at once cook and log once, and neither says so", async () => {
            const body = await sheet();
            const [a, b] = await Promise.all([confirm(body), confirm(body)]);
            expect([a.status, b.status]).toEqual([303, 303]);
            expect(await cookMovements()).toBe(1);
            expect(await flourLeft()).toBe(400);
            expect(await meals()).toHaveLength(1);
            expect([a.toast, b.toast].filter((t) => t !== null)).toEqual([]);
        });

        test("a shortfall is cooked anyway and the toast names it", async () => {
            const body = await sheet();
            body.set("servings", "20");
            body.delete("expected");
            const res = await confirm(body);
            expect(res.status).toBe(303);
            expect(res.toast).toEqual({
                key: "recipes.cooked.short",
                params: { names: "Flour" },
            });
            expect(await flourLeft()).toBe(0);
        });

        test("the kitchen changed since the preview: it cooks anyway and lists what moved", async () => {
            const body = await sheet();
            await sql()`update public.fridge_items set amount = 250 where food_id = ${flour}::uuid`;
            const res = await confirm(body);
            expect(res.status).toBe(303);
            expect(res.toast?.key).toBe("recipes.cooked.changed");
            expect(res.toast?.params?.names).toBe("Flour");
            expect(await flourLeft()).toBe(150);
            expect(await meals()).toHaveLength(1);
        });

        test("bad servings re-open the sheet with the reason and change nothing", async () => {
            const res = await confirm({
                servings: "0",
                meal_type: "dinner",
                person: ALICE,
                log_meals: "1",
                submit_key: "k",
            });
            expect(res.status).toBe(400);
            expect(res.html).toContain("data-sheet-open-on-load");
            expect(res.html).toContain("greater than zero");
            expect(await flourLeft()).toBe(500);
            expect(await meals()).toEqual([]);
        });

        test("a slot that is no meal type falls back to the guess", async () => {
            const res = await confirm({
                servings: "2",
                meal_type: "brunch",
                person: ALICE,
                [`portions_${ALICE}`]: "1",
                log_meals: "1",
                submit_key: "k2",
            });
            expect(res.status).toBe(303);
            expect(["breakfast", "lunch", "dinner", "snack"]).toContain(
                String((await meals())[0]?.meal_type),
            );
        });
    });

    describe("favourites", () => {
        const starred = async (userId: string) =>
            (
                await sql()`select recipe_id::text as id from public.recipe_favourites where user_id = ${userId} order by recipe_id`
            ).map((r: { id: string }) => r.id);
        const star = (
            body: Record<string, string>,
            who = ALICE,
            id = recipeId,
        ) => post(`/recipes/${id}/favourite`, body, who);

        test("a star goes back to the list with its search and filter, or to the page", async () => {
            const res = await star({
                on: "1",
                back: "list",
                q: "pan",
                filter: "quick",
            });
            expect(res.status).toBe(303);
            expect(res.location).toBe(
                `/recipes?q=pan&filter=quick#recipe-${recipeId}`,
            );
            expect(await starred(ALICE)).toEqual([recipeId]);
            expect((await star({ on: "1", back: "recipe" })).location).toBe(
                `/recipes/${recipeId}`,
            );
        });

        test("a back or filter that is not one is not followed", async () => {
            const res = await star({
                on: "1",
                back: "https://evil.example/",
                q: "",
                filter: "//evil.example",
            });
            expect(res.location).toBe(`/recipes/${recipeId}`);
            expect(
                (
                    await star({
                        on: "1",
                        back: "list",
                        filter: "//evil.example",
                    })
                ).location,
            ).toBe(`/recipes#recipe-${recipeId}`);
        });

        test("on=0 unstars; twice changes nothing more; another member's star stays", async () => {
            await star({ on: "1" }, BOB);
            await star({ on: "1" });
            await star({ on: "1" });
            expect(await starred(ALICE)).toEqual([recipeId]);
            await star({ on: "0" });
            await star({ on: "0" });
            expect(await starred(ALICE)).toEqual([]);
            expect(await starred(BOB)).toEqual([recipeId]);
        });

        test("a recipe that is not the household's is a 404 and stars nothing", async () => {
            expect(
                (await star({ on: "1" }, ALICE, crypto.randomUUID())).status,
            ).toBe(404);
            expect(await starred(ALICE)).toEqual([]);
        });

        test("the Favourites filter lists the viewer's stars only, and says when there are none", async () => {
            expect((await get("/recipes?filter=favourites")).html).toContain(
                "No favourites yet",
            );
            const { id: porridge } = await seedRecipe(
                sql(),
                householdId,
                ALICE,
                { name: "Porridge", yieldPortions: 1 },
            );
            await star({ on: "1" });
            await star({ on: "1" }, BOB, porridge);
            const mine = (await get("/recipes?filter=favourites")).html;
            expect(mine).toContain("Pancakes");
            expect(mine).not.toContain("Porridge");
            expect(mine).toMatch(
                /aria-checked="true"[^>]*>(<span[^>]*>[\s\S]*?<\/span>)<span class="fd-menu__text"><span class="fd-menu__label">Favourites/,
            );
            expect(mine).toContain('data-fd-recipes-filter-count="1"');
            const bobs = (await get("/recipes?filter=favourites", BOB)).html;
            expect(bobs).toContain("Porridge");
            expect(bobs).not.toContain("Pancakes");
            const all = (await get("/recipes")).html;
            const card = (id: string) =>
                all.match(
                    new RegExp(
                        `<li class="fd-item-row fd-recipes-row" id="recipe-${id}">[\\s\\S]*?</li>`,
                    ),
                )![0];
            expect(card(recipeId)).toContain("fd-star--on");
            expect(card(porridge)).not.toContain("fd-star--on");
        });

        test("starring from a filtered list keeps every filter", async () => {
            const res = await star({
                on: "1",
                back: "list",
                q: "pan",
                filter: "quick,favourites,nonsense",
            });
            expect(res.location).toBe(
                `/recipes?q=pan&filter=quick,favourites#recipe-${recipeId}`,
            );
        });
    });

    describe("the step-mention card", () => {
        const STEPS = "Fry the rice.\nScramble 2 lightly beaten eggs into it.";

        /** Imported, then saved: its steps use an egg its one ingredient (rice) never lists. */
        async function friedRice(
            opts: { imported?: boolean } = {},
        ): Promise<string> {
            const { id } = await seedRecipe(sql(), householdId, ALICE, {
                name: "Fried rice",
                yieldPortions: 2,
                instructions: STEPS,
                ingredients: [{ name: "Rice", amount: 200, unit: "g" }],
                ...(opts.imported === false ? {} : { draft: {} }),
            });
            if (opts.imported !== false) {
                await web.as(
                    ALICE,
                    "POST",
                    `/api/v1/recipes/recipes/${id}/save`,
                    {},
                );
            }
            return id;
        }
        const mention = (
            action: "add" | "dismiss",
            id: string,
            key: string,
            who: string | null = ALICE,
        ) => post(`/recipes/${id}/mentions/${action}`, { key }, who);
        const ingredientNames = async (id: string) =>
            (
                await sql()`select display_name from public.recipe_ingredients where recipe_id = ${id}::uuid order by sort_order`
            ).map((r: { display_name: string }) => r.display_name);

        test("an imported recipe shows the food its steps miss, and still cooks", async () => {
            const id = await friedRice();
            const html = (await get(`/recipes/${id}`)).html;
            expect(html).toContain("fd-mention-card");
            expect(html).toContain(">Steps mention egg</p>");
            expect(html).toContain(`action="/recipes/${id}/mentions/add"`);
            expect(html).toContain(`action="/recipes/${id}/mentions/dismiss"`);
            expect(html).toContain('<span class="fd-mention-mark">eggs</span>');
            expect(html).toContain('id="fd-recipe-cook-sheet"');
            const [row] =
                await sql()`select verification from public.recipes where id = ${id}::uuid`;
            expect(row.verification).toBe("verified");
        });

        test("a hand-made recipe, and one with nothing missing, show no card and have nothing to add", async () => {
            const id = await friedRice({ imported: false });
            expect((await get(`/recipes/${id}`)).html).not.toContain(
                "fd-mention",
            );
            expect((await get(`/recipes/${recipeId}`)).html).not.toContain(
                "fd-mention",
            );
            for (const action of ["add", "dismiss"] as const) {
                const res = await mention(action, id, "egg");
                expect(res.status).toBe(303);
                expect(res.toast?.key).toBe("recipes.mention.error");
            }
            expect(await ingredientNames(id)).toEqual(["Rice"]);
        });

        test("Add puts the step's amount and note on the recipe, and the card goes", async () => {
            const id = await friedRice();
            const res = await mention("add", id, "egg");
            expect(res.status).toBe(303);
            expect(res.location).toBe(`/recipes/${id}`);
            expect(res.toast).toBeNull();
            const [egg] = await sql()`
                select amount::float8 as amount, unit, note from public.recipe_ingredients
                where recipe_id = ${id}::uuid and display_name = 'egg'
            `;
            expect(egg).toEqual({
                amount: 2,
                unit: "each",
                note: "lightly beaten",
            });
            expect((await get(`/recipes/${id}`)).html).not.toContain(
                "fd-mention",
            );
        });

        test("Dismiss hides the card and adds nothing", async () => {
            const id = await friedRice();
            const res = await mention("dismiss", id, "egg");
            expect(res.status).toBe(303);
            expect(res.toast).toBeNull();
            expect(await ingredientNames(id)).toEqual(["Rice"]);
            expect((await get(`/recipes/${id}`)).html).not.toContain(
                "fd-mention",
            );
        });

        test("a key that is not flagged, or no longer, goes back with a toast, not a 500", async () => {
            const id = await friedRice();
            for (const action of ["add", "dismiss"] as const) {
                const res = await mention(action, id, "kale");
                expect([res.status, res.location, res.toast?.key]).toEqual([
                    303,
                    `/recipes/${id}`,
                    "recipes.mention.error",
                ]);
            }
            await mention("add", id, "egg");
            const again = await mention("add", id, "egg");
            expect(again.toast?.key).toBe("recipes.mention.error");
            expect(
                (await ingredientNames(id)).filter((n: string) => n === "egg"),
            ).toHaveLength(1);
        });

        test("an unknown recipe, a bad id, or another household's recipe is a 404", async () => {
            const { householdId: otherHh, userId: other } =
                await seedHousehold(sql());
            const { id: theirs } = await seedRecipe(sql(), otherHh, other, {
                name: "Their rice",
                yieldPortions: 2,
                instructions: STEPS,
                draft: {},
            });
            for (const action of ["add", "dismiss"] as const) {
                expect(
                    (await mention(action, crypto.randomUUID(), "egg")).status,
                ).toBe(404);
                expect((await mention(action, "nope", "egg")).status).toBe(404);
                expect((await mention(action, theirs, "egg")).status).toBe(404);
            }
            expect(await ingredientNames(theirs)).toEqual([]);
        });

        test("a member may dismiss; a visitor without a session may not", async () => {
            const id = await friedRice();
            expect((await mention("dismiss", id, "egg", BOB)).status).toBe(303);
            const visitor = await mention("add", id, "egg", null);
            expect(visitor.status).not.toBe(303);
            expect(await ingredientNames(id)).toEqual(["Rice"]);
        });
    });
});
