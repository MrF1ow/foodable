// The recipe, week-plan and share-link forms against the real api (P17): each
// rewired POST, one success and one refusal, through the web's whole route
// table with the api it runs beside in production (`startRealApi`, on this
// test's database). Each asserts the status, the redirect, the words the
// person sees and the rows written, as d9caf985 (the web on the TS stores)
// answered; cooking also asserts the stock ledger still matches the fridge.
import {
    afterAll,
    beforeAll,
    beforeEach,
    describe,
    expect,
    test,
} from "bun:test";
import { SQL } from "bun";
import { liveFoodsStore } from "../db/foods.js";
import { liveFridgeStore } from "../db/fridge.js";
import { liveRecipesStore } from "../db/recipes.js";
import { liveStockStore } from "../db/stock.js";
import { setSqlForTests } from "../db/sql.js";
import { describeDb } from "../db/testing/pg.js";
import {
    asUser,
    seedFood,
    seedFridgeLocation,
    seedGrocerySection,
    seedGroceryStore,
    seedHousehold,
    seedMember,
} from "../db/testing/fixtures.js";
import { findPgBin } from "../db/testing/pg-temp.js";
import { findFoodById } from "../domain/foods.js";
import { importRecipeFromText, saveRecipeDraft } from "../domain/recipes.js";
import { ledgerMatchesStock } from "../domain/stock.js";
import { resetFlagsForTests } from "../flags.js";
import { startRealApi, type RealApi } from "../test-support/real-api.js";
import { TOAST_COOKIE } from "./components/toast.js";

process.env.OAUTH_CLIENT_ID ||= "test-client";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";
process.env.SESSION_SECRET ||= "test-session-secret-0123456789abcdef";

const { app } = await import("../index.js");

const pgAvailable = await findPgBin();
const uvAvailable = Bun.which("uv") !== null;

const FORM = { "content-type": "application/x-www-form-urlencoded" };
const GONE = "00000000-0000-4000-8000-000000000000";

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

/** The toast a redirect carries, decoded; null when it carries none. */
function toastOf(res: Answer): string | null {
    const cookie = res.cookies.find((c) => c.startsWith(`${TOAST_COOKIE}=`));
    if (!cookie) return null;
    const value = decodeURIComponent(cookie.split(";")[0]!.split("=")[1] ?? "");
    return Buffer.from(value, "base64url").toString("utf8");
}

function addDays(day: string, n: number): string {
    const d = new Date(`${day}T00:00:00Z`);
    d.setUTCDate(d.getUTCDate() + n);
    return d.toISOString().slice(0, 10);
}

describeDb(
    pgAvailable !== null && uvAvailable,
    "the recipe forms against the real api",
    (getCtx) => {
        let api: RealApi;
        let owner: string;
        let member: string;
        let householdId: string;
        let fridgeId: string;
        let leek: string;
        const cookies = new Map<string, string>();

        beforeAll(async () => {
            api = await startRealApi({ databaseUrl: getCtx().pg.url });
        }, 120_000);

        afterAll(async () => {
            await api?.stop();
            setSqlForTests(null);
            resetFlagsForTests();
        });

        beforeEach(async () => {
            const { sql, truncateAll } = getCtx();
            await truncateAll();
            setSqlForTests(sql);
            ({ userId: owner, householdId } = await seedHousehold(sql));
            member = await seedMember(sql, householdId, {
                displayName: "Bob",
            });
            fridgeId = await seedFridgeLocation(sql, householdId, "Fridge");
            leek = await seedFood(sql, householdId, { name: "Leek" });
            await sql`insert into public.feature_flag_values (household_id, name, value) values (${householdId}, 'off-lookups', 'false'::jsonb)`;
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

        async function post(
            userId: string | null,
            path: string,
            form: Record<string, string> | [string, string][] = {},
        ) {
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

        async function get(userId: string, path: string) {
            return answer(
                await app.request(`http://x${path}`, {
                    headers: { cookie: await cookieOf(userId) },
                }),
            );
        }

        async function rows<T = Record<string, unknown>>(
            query: string,
        ): Promise<T[]> {
            return (await getCtx().sql.unsafe(query)) as T[];
        }

        async function shareLinksOn(): Promise<void> {
            await getCtx()
                .sql`insert into public.feature_flag_values (household_id, name, value) values (${householdId}, 'mcp-share-links', 'true'::jsonb)`;
        }

        /** A store with its catch-all section, so a line has somewhere to go. */
        async function marketWithOther(): Promise<void> {
            const store = await seedGroceryStore(
                getCtx().sql,
                householdId,
                "Market",
            );
            const other = await seedGrocerySection(
                getCtx().sql,
                householdId,
                store,
                "Other",
            );
            await getCtx()
                .sql`update public.grocery_sections set is_other = true, sort_order = 99 where id = ${other}`;
        }

        /** An imported draft by `creator`: 200 g of leek a serving of 2, steps given. */
        async function draft(
            name = "Leek soup",
            creator = owner,
        ): Promise<string> {
            return asUser(
                creator,
                async () =>
                    (
                        await importRecipeFromText(
                            liveRecipesStore(),
                            liveFoodsStore(),
                            {
                                householdId,
                                creatorId: creator,
                                text: "pasted",
                                instructions: "1. Simmer the leek.",
                                name,
                                yieldPortions: 2,
                                ingredients: [
                                    { name: "Leek", amount: 200, unit: "g" },
                                ],
                            },
                            { lookup: async () => null },
                        )
                    ).recipe.id,
                householdId,
            );
        }

        /** `draft`, saved. */
        async function saved(
            name = "Leek soup",
            creator = owner,
        ): Promise<string> {
            const id = await draft(name, creator);
            await asUser(
                creator,
                () => saveRecipeDraft(liveRecipesStore(), householdId, id),
                householdId,
            );
            return id;
        }

        async function ingredientIds(recipeId: string): Promise<string[]> {
            return (
                await rows<{ id: string }>(
                    `select id::text from public.recipe_ingredients where recipe_id = '${recipeId}' order by sort_order`,
                )
            ).map((r) => r.id);
        }

        async function today(): Promise<string> {
            const res = await get(owner, "/recipes");
            expect(res.status).toBe(200);
            const [row] = await rows<{ today: string }>(
                "select to_char(now() at time zone 'UTC', 'YYYY-MM-DD') as today",
            );
            return row!.today;
        }

        /** The stock ledger sums to what the fridge holds, for every live food. */
        async function ledgerWhole(): Promise<void> {
            const foodIds = (
                await rows<{ id: string }>(
                    "select id::text from public.foods where archived_at is null",
                )
            ).map((r) => r.id);
            for (const foodId of foodIds) {
                const whole = await asUser(
                    owner,
                    async () =>
                        ledgerMatchesStock(
                            (
                                await liveFridgeStore().listItems(householdId)
                            ).filter((item) => item.foodId === foodId),
                            await liveStockStore().listMovements(
                                householdId,
                                foodId,
                            ),
                            await findFoodById(
                                liveFoodsStore(),
                                householdId,
                                foodId,
                            ),
                        ),
                    householdId,
                );
                expect(whole).toBe(true);
            }
        }

        describe("a recipe's page", () => {
            test("the star is set; a draft cannot be starred", async () => {
                const id = await saved();
                const res = await post(member, `/recipes/${id}/favourite`, {
                    on: "1",
                    back: "detail",
                });
                expect(res.status).toBe(303);
                expect(
                    await rows(
                        "select recipe_id::text as recipe_id from public.recipe_favourites",
                    ),
                ).toEqual([{ recipe_id: id }]);
                const loose = await draft("Loose draft");
                const refused = await post(
                    member,
                    `/recipes/${loose}/favourite`,
                    { on: "1", back: "detail" },
                );
                // A draft is not in the list yet: Save it first.
                expect(refused.status).toBe(409);
                expect(refused.html).toBe(
                    "That recipe is a draft; save it first.",
                );
                expect(
                    await rows("select 1 from public.recipe_favourites"),
                ).toHaveLength(1);
            });

            test("an ingredient goes on the list; a food the recipe does not use is refused", async () => {
                const id = await saved();
                await marketWithOther();
                const res = await post(
                    member,
                    `/recipes/${id}/ingredients/${leek}/add-to-grocery`,
                );
                expect(res.status).toBe(303);
                expect(
                    await rows("select display_name from public.grocery_lines"),
                ).toEqual([{ display_name: "Leek" }]);
                const other = await seedFood(getCtx().sql, householdId, {
                    name: "Salt",
                });
                const refused = await post(
                    member,
                    `/recipes/${id}/ingredients/${other}/add-to-grocery`,
                );
                expect(refused.status).toBe(404);
                expect(
                    await rows("select 1 from public.grocery_lines"),
                ).toHaveLength(1);
            });

            test("an ingredient is edited; an amount below zero keeps the sheet open", async () => {
                const id = await draft();
                const [line] = await ingredientIds(id);
                const res = await post(
                    owner,
                    `/recipes/${id}/ingredients/${line}`,
                    { amount: "300", unit: "g", note: "sliced" },
                );
                expect(res.status).toBe(303);
                expect(
                    await rows(
                        "select amount::float8 as amount, unit, note from public.recipe_ingredients",
                    ),
                ).toEqual([{ amount: 300, unit: "g", note: "sliced" }]);
                const refused = await post(
                    owner,
                    `/recipes/${id}/ingredients/${line}`,
                    { amount: "-1", unit: "g" },
                );
                expect(refused.status).toBe(400);
                expect(refused.html).toContain("data-sheet-open-on-load");
                expect(
                    await rows(
                        "select amount::float8 as amount from public.recipe_ingredients",
                    ),
                ).toEqual([{ amount: 300 }]);
            });

            test("an ingredient is added by food; a blank name is refused", async () => {
                const id = await draft();
                const onion = await seedFood(getCtx().sql, householdId, {
                    name: "Onion",
                });
                const res = await post(owner, `/recipes/${id}/ingredients`, {
                    food_id: onion,
                    amount: "1",
                    unit: "each",
                });
                expect(res.status).toBe(303);
                expect(await ingredientIds(id)).toHaveLength(2);
                const refused = await post(
                    owner,
                    `/recipes/${id}/ingredients`,
                    { food_name: "", amount: "1", unit: "g" },
                );
                expect(refused.status).toBe(400);
                expect(refused.html).toContain("Enter a food name.");
                expect(await ingredientIds(id)).toHaveLength(2);
            });

            test("an ingredient is removed; one already gone goes back to the page", async () => {
                const id = await draft();
                const onion = await seedFood(getCtx().sql, householdId, {
                    name: "Onion",
                });
                await post(owner, `/recipes/${id}/ingredients`, {
                    food_id: onion,
                    amount: "1",
                    unit: "each",
                });
                const [, second] = await ingredientIds(id);
                const res = await post(
                    owner,
                    `/recipes/${id}/ingredients/${second}/remove`,
                );
                expect(res.status).toBe(303);
                expect(await ingredientIds(id)).toHaveLength(1);
                const again = await post(
                    owner,
                    `/recipes/${id}/ingredients/${second}/remove`,
                );
                expect(again.status).toBe(303);
                expect(again.location).toContain(`/recipes/${id}`);
                // A recipe that is not the household's is its page's 404.
                const gone = await post(
                    owner,
                    `/recipes/${GONE}/ingredients/${second}/remove`,
                );
                expect(gone.status).toBe(404);
            });

            test("an unreadable line becomes an ingredient, or is dropped; a blank food is refused", async () => {
                const id = await draft();
                await getCtx()
                    .sql`update public.recipe_imports set unresolved_lines = ${["2 tbsp of butter", "a pinch of luck"]} where recipe_id = ${id}`;
                const refused = await post(
                    owner,
                    `/recipes/${id}/unresolved/resolve`,
                    { line: "2 tbsp of butter", food_name: "" },
                );
                expect(refused.status).toBe(400);
                expect(refused.html).toContain("Enter a food name.");
                const butter = await seedFood(getCtx().sql, householdId, {
                    name: "Butter",
                });
                const res = await post(
                    owner,
                    `/recipes/${id}/unresolved/resolve`,
                    {
                        line: "2 tbsp of butter",
                        food_id: butter,
                        amount: "2",
                        unit: "tbsp",
                    },
                );
                expect(res.status).toBe(303);
                expect(await ingredientIds(id)).toHaveLength(2);
                const dropped = await post(
                    owner,
                    `/recipes/${id}/unresolved/drop`,
                    { line: "a pinch of luck" },
                );
                expect(dropped.status).toBe(303);
                expect(
                    await rows(
                        "select unresolved_lines from public.recipe_imports",
                    ),
                ).toEqual([{ unresolved_lines: [] }]);
                const gone = await post(
                    owner,
                    `/recipes/${GONE}/unresolved/drop`,
                    {
                        line: "a pinch of luck",
                    },
                );
                expect(gone.status).toBe(404);
            });

            test("a step's food is added and another dismissed; a blank key is refused", async () => {
                const id = await saved();
                await getCtx()
                    .sql`update public.recipes set instructions = ${"Simmer the leek. Add 2 eggs and 1 tbsp butter."} where id = ${id}`;
                await seedFood(getCtx().sql, householdId, { name: "Eggs" });
                await seedFood(getCtx().sql, householdId, { name: "Butter" });
                const page = await get(owner, `/recipes/${id}`);
                expect(page.html).toContain("fd-mention-card");
                const dismissed = await post(
                    owner,
                    `/recipes/${id}/mentions/dismiss`,
                    { key: "eggs" },
                );
                expect(dismissed.status).toBe(303);
                expect(
                    await rows(
                        "select dismissed_mentions from public.recipe_imports",
                    ),
                ).toEqual([{ dismissed_mentions: ["egg"] }]);
                const added = await post(owner, `/recipes/${id}/mentions/add`, {
                    key: "butter",
                });
                expect(added.status).toBe(303);
                expect(await ingredientIds(id)).toHaveLength(2);
                // A refusal is a toast on the page, as d9caf985 answered.
                const refused = await post(
                    owner,
                    `/recipes/${id}/mentions/add`,
                    { key: "" },
                );
                expect(refused.status).toBe(303);
                expect(toastOf(refused)).toContain("recipes.mention.error");
                expect(await ingredientIds(id)).toHaveLength(2);
                const blank = await post(
                    owner,
                    `/recipes/${id}/mentions/dismiss`,
                    { key: "" },
                );
                expect(blank.status).toBe(303);
                expect(toastOf(blank)).toContain("recipes.mention.error");
            });
        });

        describe("each person's version", () => {
            test("a member's change is saved and cleared; an unknown action is refused", async () => {
                const id = await saved();
                const [line] = await ingredientIds(id);
                const res = await post(member, `/recipes/${id}/variant`, {
                    action: "amount",
                    ingredient_id: line!,
                    amount: "100",
                    unit: "g",
                });
                expect(res.status).toBe(303);
                expect(
                    await rows(
                        "select action, amount::float8 as amount from public.recipe_variant_overrides",
                    ),
                ).toEqual([{ action: "amount", amount: 100 }]);
                const refused = await post(member, `/recipes/${id}/variant`, {
                    action: "melt",
                });
                expect(refused.status).toBe(400);
                expect(refused.html).toContain("Pick what to change");
                const cleared = await post(
                    member,
                    `/recipes/${id}/variant/clear`,
                );
                expect(cleared.status).toBe(303);
                expect(
                    await rows("select 1 from public.recipe_variant_overrides"),
                ).toEqual([]);
                // As d9caf985: the page's refusal, not its 404.
                const gone = await post(
                    member,
                    `/recipes/${GONE}/variant/clear`,
                );
                expect(gone.status).toBe(400);
                expect(gone.html).toContain("<title>Recipes</title>");
            });

            test("the owner adopts a member's change and resets the rest; a member may not", async () => {
                const id = await saved();
                const [line] = await ingredientIds(id);
                await post(member, `/recipes/${id}/variant`, {
                    action: "amount",
                    ingredient_id: line!,
                    amount: "100",
                    unit: "g",
                });
                const compared = await app.request(
                    `http://x/recipes/${id}/versions`,
                    { headers: { cookie: await cookieOf(owner) } },
                );
                expect(compared.status).toBe(200);
                const versions = (await compared.json()) as {
                    versions: {
                        userId: string;
                        differences: { ref: string; rowKey: string }[];
                    }[];
                };
                const diff = versions.versions[0]!.differences[0]!;
                const refused = await post(
                    member,
                    `/recipes/${id}/versions/align`,
                    {
                        user_id: member,
                        ingredient_id: diff.ref,
                        row_key: diff.rowKey,
                    },
                );
                expect(refused.status).toBe(403);
                const aligned = await post(
                    owner,
                    `/recipes/${id}/versions/align`,
                    {
                        user_id: member,
                        ingredient_id: diff.ref,
                        row_key: diff.rowKey,
                    },
                );
                expect(aligned.status).toBe(303);
                expect(
                    await rows(
                        "select amount::float8 as amount from public.recipe_ingredients",
                    ),
                ).toEqual([{ amount: 100 }]);
                // Adopted, the change is the base now: nothing to reset.
                await post(member, `/recipes/${id}/variant`, {
                    action: "remove",
                    ingredient_id: line!,
                });
                const preview = await post(
                    owner,
                    `/recipes/${id}/versions/reset`,
                    { user_id: member },
                );
                expect(preview.status).toBe(200);
                const shown = JSON.parse(preview.html) as {
                    rowKeys: string[];
                };
                expect(shown.rowKeys).toHaveLength(1);
                const reset = await post(
                    owner,
                    `/recipes/${id}/versions/reset`,
                    [
                        ["user_id", member],
                        ["confirm", "1"],
                        ...shown.rowKeys.map((key): [string, string] => [
                            "row_keys",
                            key,
                        ]),
                    ],
                );
                expect(reset.status).toBe(303);
                expect(
                    await rows("select 1 from public.recipe_variant_overrides"),
                ).toEqual([]);
                const noOne = await post(
                    owner,
                    `/recipes/${id}/versions/reset`,
                    { user_id: "nobody", confirm: "1" },
                );
                expect(noOne.status).toBe(400);
                expect(noOne.html).toContain("Pick whose version to reset.");
            });
        });

        describe("drafts and deleting", () => {
            test("a draft is saved; a recipe that is not the household's is not found", async () => {
                const id = await draft();
                const res = await post(owner, `/recipes/${id}/save`);
                expect(res.status).toBe(303);
                expect(res.location).toBe(`/recipes/${id}`);
                expect(
                    await rows("select verification from public.recipes"),
                ).toEqual([{ verification: "verified" }]);
                const gone = await post(owner, `/recipes/${GONE}/save`);
                expect(gone.status).toBe(404);
            });

            test("a draft is discarded; a saved recipe is not", async () => {
                const id = await draft();
                const res = await post(owner, `/recipes/${id}/discard`);
                expect(res.status).toBe(303);
                expect(res.location).toBe("/recipes");
                const kept = await saved("Kept");
                const refused = await post(owner, `/recipes/${kept}/discard`);
                expect(refused.status).toBe(409);
                expect(refused.html).toContain(
                    "Kept was already saved, so it was not discarded.",
                );
                expect(await rows("select name from public.recipes")).toEqual([
                    { name: "Kept" },
                ]);
            });

            test("the creator deletes a recipe; a member may not delete the owner's", async () => {
                const mine = await saved("Bob's soup", member);
                const res = await post(member, `/recipes/${mine}/delete`);
                expect(res.status).toBe(303);
                const theirs = await saved("Owner's soup");
                const refused = await post(member, `/recipes/${theirs}/delete`);
                expect(refused.status).toBe(403);
                expect(await rows("select name from public.recipes")).toEqual([
                    { name: "Owner's soup" },
                ]);
            });
        });

        describe("cooking", () => {
            async function stockLeek(amount: string): Promise<void> {
                const res = await post(member, "/kitchen/fridge/items", {
                    location_id: fridgeId,
                    kind: "food",
                    food_id: leek,
                    qty_amount: amount,
                    qty_unit: "g",
                });
                expect(res.status).toBe(303);
            }

            test("a cook takes the leek through the ledger and logs a serving; no servings re-open the sheet", async () => {
                const id = await saved();
                await stockLeek("500");
                const res = await post(owner, `/recipes/${id}/cook/confirm`, {
                    servings: "2",
                    log_serving: "1",
                    meal_type: "dinner",
                    submit_key: "k1",
                });
                expect(res.status).toBe(303);
                expect(
                    await rows(
                        "select amount::float8 as amount from public.fridge_items",
                    ),
                ).toEqual([{ amount: 300 }]);
                expect(
                    await rows("select meal_type from public.meals"),
                ).toEqual([{ meal_type: "dinner" }]);
                await ledgerWhole();
                // The same sheet again cooks nothing.
                const again = await post(owner, `/recipes/${id}/cook/confirm`, {
                    servings: "2",
                    log_serving: "1",
                    meal_type: "dinner",
                    submit_key: "k1",
                });
                expect(again.status).toBe(303);
                expect(
                    await rows(
                        "select amount::float8 as amount from public.fridge_items",
                    ),
                ).toEqual([{ amount: 300 }]);
                const refused = await post(
                    owner,
                    `/recipes/${id}/cook/confirm`,
                    { servings: "0" },
                );
                expect(refused.status).toBe(400);
                expect(refused.html).toContain(
                    "Enter servings greater than zero.",
                );
                expect(refused.html).toContain("data-sheet-open-on-load");
                await ledgerWhole();
            });

            test("a draft is not cooked", async () => {
                const id = await draft();
                await stockLeek("500");
                const res = await post(owner, `/recipes/${id}/cook/confirm`, {
                    servings: "2",
                });
                expect(res.status).toBe(303);
                expect(res.location).toBe(`/recipes/${id}`);
                expect(
                    await rows(
                        "select amount::float8 as amount from public.fridge_items",
                    ),
                ).toEqual([{ amount: 500 }]);
                await ledgerWhole();
            });
        });

        describe("the week plan", () => {
            test("a recipe is planned, moved and removed; a day in the past is refused", async () => {
                const id = await saved();
                const day = await today();
                const res = await post(owner, `/recipes/${id}/plan`, {
                    date: day,
                    slot: "dinner",
                    servings: "2",
                });
                expect(res.status).toBe(303);
                const [plan] = await rows<{ id: string }>(
                    "select id::text from public.recipe_plans",
                );
                const moved = await post(
                    owner,
                    `/recipes/plan/${plan!.id}/move`,
                    {
                        date: addDays(day, 1),
                        slot: "lunch",
                        back: "plan",
                    },
                );
                expect(moved.status).toBe(303);
                expect(
                    await rows(
                        "select to_char(date, 'YYYY-MM-DD') as date, slot from public.recipe_plans",
                    ),
                ).toEqual([{ date: addDays(day, 1), slot: "lunch" }]);
                const past = await post(owner, `/recipes/${id}/plan`, {
                    date: addDays(day, -3),
                    slot: "dinner",
                    servings: "2",
                });
                expect(past.status).toBe(400);
                expect(past.html).toContain("data-sheet-open-on-load");
                const removed = await post(
                    owner,
                    `/recipes/plan/${plan!.id}/remove`,
                    { back: "plan" },
                );
                expect(removed.status).toBe(303);
                expect(await rows("select 1 from public.recipe_plans")).toEqual(
                    [],
                );
                const gone = await post(
                    owner,
                    `/recipes/plan/${plan!.id}/remove`,
                    { back: "plan" },
                );
                expect(gone.status).toBe(303);
                const movedGone = await post(
                    owner,
                    `/recipes/plan/${plan!.id}/move`,
                    { date: day, slot: "dinner", back: "plan" },
                );
                expect(movedGone.status).toBe(303);
            });

            test("what the week needs goes on the list; nothing missing says so", async () => {
                const id = await saved();
                await marketWithOther();
                const none = await post(owner, "/recipes/plan/add-missing", {
                    back: "plan",
                });
                expect(none.status).toBe(303);
                expect(toastOf(none)).toContain("plan.missing.none");
                const day = await today();
                await post(owner, `/recipes/${id}/plan`, {
                    date: day,
                    slot: "dinner",
                    servings: "2",
                });
                const res = await post(owner, "/recipes/plan/add-missing", {
                    back: "plan",
                });
                expect(res.status).toBe(303);
                expect(
                    await rows("select display_name from public.grocery_lines"),
                ).toEqual([{ display_name: "Leek" }]);
            });

            test("signed out, a plan form answers 401 and writes nothing", async () => {
                const res = await post(null, "/recipes/plan/add-missing", {
                    back: "plan",
                });
                expect(res.status).toBe(401);
                expect(
                    await rows("select 1 from public.grocery_lines"),
                ).toEqual([]);
            });
        });

        describe("importing", () => {
            test("pasted text becomes a draft; a link that is not one is refused", async () => {
                const res = await post(owner, "/recipes/import", {
                    import_step: "paste",
                    text_only: "1",
                    text: "Leek soup\n\nIngredients\n200 g leek\n\nSteps\n1. Simmer the leek.",
                });
                expect(res.status).toBe(303);
                expect(res.location).toMatch(
                    /^\/recipes\/[0-9a-f-]{36}\?imported=1$/,
                );
                expect(
                    await rows("select verification from public.recipes"),
                ).toHaveLength(1);
                const refused = await post(owner, "/recipes/import", {
                    url: "not a link",
                });
                expect(refused.status).toBe(422);
                expect(await rows("select 1 from public.recipes")).toHaveLength(
                    1,
                );
            });

            test("a shared document is imported; a link that is not a share link is refused", async () => {
                const doc = JSON.stringify({
                    version: 1,
                    name: "Shared soup",
                    portions: 2,
                    instructions: "Simmer.",
                    tags: [],
                    ingredients: [
                        {
                            food_name: "Leek",
                            amount: 200,
                            unit: "g",
                            food: {
                                calories: 31,
                                protein_g: null,
                                carbs_g: null,
                                fat_g: null,
                                fiber_g: null,
                                sugar_g: null,
                                saturated_fat_g: null,
                                alcohol_g: null,
                                caffeine_mg: null,
                                grams_per_ml: null,
                                grams_per_each: null,
                            },
                        },
                    ],
                });
                await shareLinksOn();
                resetFlagsForTests();
                const res = await post(owner, "/recipes/import-shared", {
                    shared: doc,
                });
                expect(res.status).toBe(303);
                expect(await rows("select name from public.recipes")).toEqual([
                    { name: "Shared soup" },
                ]);
                const refused = await post(owner, "/recipes/import-shared", {
                    shared: "https://example.com/recipe",
                });
                // In place with the panel open, as d9caf985 answered.
                expect(refused.status).toBe(422);
                expect(refused.html).toContain("https://example.com/recipe");
                expect(await rows("select 1 from public.recipes")).toHaveLength(
                    1,
                );
            });
        });

        describe("share links (mcp-share-links)", () => {
            test("off, every share form and the shared import are a 404", async () => {
                const id = await saved();
                expect(
                    (
                        await post(owner, "/recipes/import-shared", {
                            shared: "{}",
                        })
                    ).status,
                ).toBe(404);
                expect(
                    (
                        await post(owner, `/recipes/${id}/share`, {
                            expires: "7",
                        })
                    ).status,
                ).toBe(404);
                expect(
                    (
                        await post(owner, "/kitchen/groceries/share", {
                            expires: "7",
                        })
                    ).status,
                ).toBe(404);
            });

            test("a recipe link is made, opens and is revoked; a draft has none", async () => {
                await shareLinksOn();
                resetFlagsForTests();
                const id = await saved();
                const res = await post(owner, `/recipes/${id}/share`, {
                    expires: "7",
                });
                expect(res.status).toBe(200);
                const token = /\/s\/([A-Za-z0-9_-]{43})/.exec(res.html)?.[1];
                expect(token).toBeDefined();
                const opened = await app.request(`http://x/s/${token}`);
                expect(opened.status).toBe(200);
                expect(await opened.text()).toContain("Leek soup");
                const [link] = await rows<{ id: string }>(
                    "select id::text from public.share_links",
                );
                const revoked = await post(
                    owner,
                    `/settings/household/shared-links/${link!.id}/revoke`,
                );
                expect(revoked.status).toBe(303);
                expect((await app.request(`http://x/s/${token}`)).status).toBe(
                    404,
                );
                const loose = await draft("Loose");
                const refused = await post(owner, `/recipes/${loose}/share`, {
                    expires: "7",
                });
                expect(refused.status).toBe(404);
                const badExpiry = await post(owner, `/recipes/${id}/share`, {
                    expires: "forever",
                });
                expect(badExpiry.status).toBe(400);
                const revokeGone = await post(
                    owner,
                    `/settings/household/shared-links/${GONE}/revoke`,
                );
                expect(revokeGone.status).toBe(404);
            });

            test("a grocery-list link is made; an expiry the form never offered is refused", async () => {
                await shareLinksOn();
                resetFlagsForTests();
                const res = await post(owner, "/kitchen/groceries/share", {
                    expires: "never",
                });
                expect(res.status).toBe(200);
                expect(
                    await rows("select kind from public.share_links"),
                ).toEqual([{ kind: "grocery_list" }]);
                const refused = await post(owner, "/kitchen/groceries/share", {
                    expires: "1",
                });
                expect(refused.status).toBe(400);
                expect(
                    await rows("select 1 from public.share_links"),
                ).toHaveLength(1);
            });
        });

        describe("Settings", () => {
            test("Saved deletes ticked recipes with foods; a member cannot delete the owner's recipe", async () => {
                const mine = await saved("Bob's soup", member);
                const theirs = await saved("Owner's soup");
                const salt = await seedFood(getCtx().sql, householdId, {
                    name: "Salt",
                });
                const refused = await post(
                    member,
                    "/settings/saved/bulk/delete",
                    [
                        ["recipe_ids[]", theirs],
                        ["food_ids[]", salt],
                        ["return_to", "/settings/saved"],
                    ],
                );
                expect(refused.status).toBe(400);
                expect(
                    await rows("select count(*)::int as n from public.recipes"),
                ).toEqual([{ n: 2 }]);
                expect(
                    await rows(
                        "select archived_at from public.foods where name = 'Salt'",
                    ),
                ).toEqual([{ archived_at: null }]);
                const res = await post(member, "/settings/saved/bulk/delete", [
                    ["recipe_ids[]", mine],
                    ["food_ids[]", salt],
                    ["return_to", "/settings/saved"],
                ]);
                expect(res.status).toBe(303);
                expect(res.location).toBe("/settings/saved");
                expect(await rows("select name from public.recipes")).toEqual([
                    { name: "Owner's soup" },
                ]);
            });

            test("a manager clears a blocked link; a host that is no host is refused", async () => {
                await getCtx()
                    .sql`insert into public.fetch_host_refusals (household_id, host, status, expires_at) values (${householdId}, 'example.com', 403, now() + interval '1 day')`;
                const refused = await post(
                    owner,
                    "/settings/household/fetch-refusals/clear",
                    // Nothing is left of it once normalized.
                    { host: "." },
                );
                expect(refused.status).toBe(400);
                expect(refused.html).toContain("Enter a valid host.");
                const res = await post(
                    owner,
                    "/settings/household/fetch-refusals/clear",
                    { host: "example.com" },
                );
                expect(res.status).toBe(303);
                expect(
                    await rows("select 1 from public.fetch_host_refusals"),
                ).toEqual([]);
            });
        });

        // The rewired paths QA listed (F164, F166): each against the real api,
        // with the status, way back, words and rows d9caf985 gave.
        describe("ingredient sheets, in depth", () => {
            async function lineRow(id: string) {
                const [row] = await rows<{
                    food_id: string;
                    display_name: string;
                    amount: number | null;
                    unit: string | null;
                    note: string | null;
                }>(
                    `select food_id::text as food_id, display_name, amount::float8 as amount, unit, note from public.recipe_ingredients where id = '${id}'`,
                );
                return row;
            }

            test("an edit with no unit or note keeps the unit and clears the note, and 0 is to taste and back", async () => {
                const id = await draft();
                const [line] = await ingredientIds(id);
                await post(owner, `/recipes/${id}/ingredients/${line}`, {
                    amount: "300",
                    unit: "g",
                    note: "sliced",
                });
                const bare = await post(
                    owner,
                    `/recipes/${id}/ingredients/${line}`,
                    { amount: "250" },
                );
                expect(bare.status).toBe(303);
                expect(bare.location).toBe(`/recipes/${id}`);
                expect(await lineRow(line!)).toMatchObject({
                    amount: 250,
                    unit: "g",
                    note: null,
                });
                const zero = await post(
                    owner,
                    `/recipes/${id}/ingredients/${line}`,
                    { amount: "0", unit: "g", note: "sliced" },
                );
                expect(zero.status).toBe(303);
                expect(await lineRow(line!)).toMatchObject({
                    amount: null,
                    note: "sliced, to taste",
                });
                const back = await post(
                    owner,
                    `/recipes/${id}/ingredients/${line}`,
                    { amount: "120", unit: "g", note: "sliced, to taste" },
                );
                expect(back.status).toBe(303);
                expect(await lineRow(line!)).toMatchObject({
                    amount: 120,
                    unit: "g",
                    note: "sliced",
                });
            });

            test("an edit swaps the food by name, asks about a similar one, makes a new one and remembers the name", async () => {
                const id = await draft();
                const [line] = await ingredientIds(id);
                const onion = await seedFood(getCtx().sql, householdId, {
                    name: "Onion",
                });
                const swapped = await post(
                    owner,
                    `/recipes/${id}/ingredients/${line}`,
                    { amount: "200", unit: "g", food_name: "Onion" },
                );
                expect(swapped.status).toBe(303);
                expect(await lineRow(line!)).toMatchObject({
                    food_id: onion,
                    display_name: "Onion",
                });
                // "Onions" is like Onion: the sheet asks which, and writes nothing.
                const asked = await post(
                    owner,
                    `/recipes/${id}/ingredients/${line}`,
                    { amount: "200", unit: "g", food_name: "Onions" },
                );
                expect(asked.status).toBe(409);
                expect(asked.html).toContain("data-sheet-open-on-load");
                expect(asked.html).toContain("Onions");
                expect(await lineRow(line!)).toMatchObject({ food_id: onion });
                const made = await post(
                    owner,
                    `/recipes/${id}/ingredients/${line}`,
                    {
                        amount: "200",
                        unit: "g",
                        food_name: "Onions",
                        new_food: "1",
                    },
                );
                expect(made.status).toBe(303);
                const [onions] = await rows<{ id: string }>(
                    "select id::text from public.foods where name = 'Onions'",
                );
                expect(await lineRow(line!)).toMatchObject({
                    food_id: onions!.id,
                });
                // Picking Onion from the question keeps "Onyon" as its alias.
                const picked = await post(
                    owner,
                    `/recipes/${id}/ingredients/${line}`,
                    {
                        amount: "200",
                        unit: "g",
                        food_id: onion,
                        remember_alias: "1",
                        alias_name: "Onyon",
                    },
                );
                expect(picked.status).toBe(303);
                expect(await lineRow(line!)).toMatchObject({ food_id: onion });
                expect(
                    await rows(
                        "select alias, food_id::text as food_id from public.food_aliases",
                    ),
                ).toEqual([{ alias: "onyon", food_id: onion }]);
            });

            test("an add of a name like a food already there asks which, and writes nothing", async () => {
                const id = await draft();
                const asked = await post(owner, `/recipes/${id}/ingredients`, {
                    food_name: "Leeks",
                    amount: "1",
                    unit: "each",
                });
                expect(asked.status).toBe(409);
                expect(asked.html).toContain("data-sheet-open-on-load");
                expect(asked.html).toContain("Leeks");
                expect(await ingredientIds(id)).toHaveLength(1);
                expect(
                    await rows(
                        "select 1 from public.foods where name = 'Leeks'",
                    ),
                ).toEqual([]);
            });
        });

        describe("cooking, in depth", () => {
            async function stock(amount: string): Promise<void> {
                const res = await post(member, "/kitchen/fridge/items", {
                    location_id: fridgeId,
                    kind: "food",
                    food_id: leek,
                    qty_amount: amount,
                    qty_unit: "g",
                });
                expect(res.status).toBe(303);
            }

            async function leekLeft(): Promise<number[]> {
                return (
                    await rows<{ amount: number }>(
                        "select amount::float8 as amount from public.fridge_items order by amount",
                    )
                ).map((r) => r.amount);
            }

            test("with the meal switch off a submit key cooks once and logs nothing", async () => {
                const id = await saved();
                await stock("500");
                const form = { servings: "2", submit_key: "k-off" };
                const first = await post(
                    owner,
                    `/recipes/${id}/cook/confirm`,
                    form,
                );
                expect(first.status).toBe(303);
                expect(first.location).toBe(`/recipes/${id}?member=base`);
                expect(toastOf(first)).toBeNull();
                const again = await post(
                    owner,
                    `/recipes/${id}/cook/confirm`,
                    form,
                );
                expect(again.status).toBe(303);
                expect(await leekLeft()).toEqual([300]);
                expect(await rows("select 1 from public.meals")).toEqual([]);
                await ledgerWhole();
            });

            test("the owner cooks a member's version, and a shortfall says what ran short", async () => {
                const id = await saved();
                await stock("150");
                const [line] = await ingredientIds(id);
                const changed = await post(member, `/recipes/${id}/variant`, {
                    action: "amount",
                    ingredient_id: line!,
                    amount: "50",
                    unit: "g",
                });
                expect(changed.status).toBe(303);
                const theirs = await post(
                    owner,
                    `/recipes/${id}/cook/confirm`,
                    {
                        servings: "2",
                        version: member,
                    },
                );
                expect(theirs.status).toBe(303);
                expect(theirs.location).toBe(`/recipes/${id}?member=${member}`);
                expect(await leekLeft()).toEqual([100]);
                const short = await post(owner, `/recipes/${id}/cook/confirm`, {
                    servings: "2",
                });
                expect(short.status).toBe(303);
                expect(JSON.parse(toastOf(short)!)).toEqual({
                    k: "recipes.cooked.short",
                    p: { names: "Leek" },
                });
                expect(await leekLeft()).toEqual([]);
                await ledgerWhole();
            });

            test("an api failure while cooking re-opens the sheet and leaves no meal", async () => {
                const { sql } = getCtx();
                const id = await saved();
                await stock("500");
                await sql.unsafe(
                    "create function public.p17_fail() returns trigger language plpgsql as $$ begin raise exception 'p17 test failure'; end $$",
                );
                await sql.unsafe(
                    "create trigger p17_fail before insert on public.stock_movements for each row when (new.reason = 'cook') execute function public.p17_fail()",
                );
                try {
                    const res = await post(
                        owner,
                        `/recipes/${id}/cook/confirm`,
                        {
                            servings: "2",
                            log_serving: "1",
                            meal_type: "dinner",
                            submit_key: "k-fail",
                        },
                    );
                    expect(res.status).toBe(400);
                    expect(res.html).toContain(
                        "Could not cook that. Try again.",
                    );
                    expect(res.html).toContain("data-sheet-open-on-load");
                } finally {
                    await sql.unsafe(
                        "drop trigger p17_fail on public.stock_movements",
                    );
                    await sql.unsafe("drop function public.p17_fail()");
                }
                expect(await rows("select 1 from public.meals")).toEqual([]);
                expect(await leekLeft()).toEqual([500]);
                await ledgerWhole();
            });
        });

        describe("the week plan, in depth", () => {
            async function planRows() {
                return rows<{
                    servings: number;
                    member_ids: string[];
                    date: string;
                    slot: string;
                }>(
                    "select servings::float8 as servings, member_ids::text[] as member_ids, to_char(date, 'YYYY-MM-DD') as date, slot from public.recipe_plans order by date",
                );
            }

            test("planned again with other servings says it is already planned, and the same servings says nothing", async () => {
                const id = await saved();
                const day = await today();
                const form = { date: day, slot: "dinner", servings: "2" };
                expect(
                    (await post(owner, `/recipes/${id}/plan`, form)).status,
                ).toBe(303);
                const same = await post(owner, `/recipes/${id}/plan`, form);
                expect(same.status).toBe(303);
                expect(toastOf(same)).toBeNull();
                const other = await post(owner, `/recipes/${id}/plan`, {
                    ...form,
                    servings: "3",
                });
                expect(other.status).toBe(303);
                expect(other.location).toBe(`/recipes/${id}`);
                expect(JSON.parse(toastOf(other)!)).toEqual({
                    k: "plan.already",
                    p: { when: expect.stringContaining("dinner") },
                });
                expect(await planRows()).toEqual([
                    { servings: 2, member_ids: [], date: day, slot: "dinner" },
                ]);
            });

            test("a plan for named people takes their portions, and its servings are theirs to change", async () => {
                const id = await saved();
                const day = await today();
                const res = await post(owner, `/recipes/${id}/plan`, [
                    ["date", day],
                    ["slot", "lunch"],
                    ["member_ids", member],
                    ["member_ids", owner],
                ]);
                expect(res.status).toBe(303);
                const [plan] = await rows<{ id: string; servings: number }>(
                    "select id::text, servings::float8 as servings from public.recipe_plans",
                );
                // One portion each by default.
                expect(plan!.servings).toBe(2);
                expect((await planRows())[0]!.member_ids.toSorted()).toEqual(
                    [member, owner].toSorted(),
                );
                const refused = await post(
                    owner,
                    `/recipes/plan/${plan!.id}/move`,
                    { date: day, slot: "lunch", servings: "5", back: "plan" },
                );
                expect(refused.status).toBe(400);
                expect(refused.html).toContain(
                    "This plan is for named people; change their portions instead.",
                );
                expect((await planRows())[0]!.servings).toBe(2);
            });

            test("a repeat is planned and its series removed, and an unknown repeat says which there are", async () => {
                const id = await saved();
                const day = await today();
                const junk = await post(owner, `/recipes/${id}/plan`, {
                    date: day,
                    slot: "dinner",
                    servings: "2",
                    repeat: "Weekly",
                });
                expect(junk.status).toBe(400);
                expect(junk.html).toContain(
                    "A repeat must be one of once, weekly, daily, weekdays, days.",
                );
                expect(junk.html).not.toContain("body.repeat");
                expect(junk.html).toContain("data-sheet-open-on-load");
                expect(await rows("select 1 from public.plan_rules")).toEqual(
                    [],
                );
                const weekly = await post(owner, `/recipes/${id}/plan`, {
                    date: day,
                    slot: "dinner",
                    servings: "2",
                    repeat: "weekly",
                });
                expect(weekly.status).toBe(303);
                const [rule] = await rows<{ id: string; rule: string }>(
                    "select id::text, rule from public.plan_rules",
                );
                expect(rule!.rule).toBe("weekly");
                const series = await post(
                    owner,
                    `/recipes/plan/rule:${rule!.id}:${day}/remove`,
                    { scope: "series", back: "plan" },
                );
                expect(series.status).toBe(303);
                expect(series.location).toBe("/recipes");
                // Removed from its first day, the repeat ends the day before
                // it starts, so it plans no day at all.
                expect(
                    await rows(
                        "select (ends_on < starts_on) as gone from public.plan_rules",
                    ),
                ).toEqual([{ gone: true }]);
            });

            test("a move with no, blank or 0 servings keeps or refuses them as the sheet did", async () => {
                const id = await saved();
                const day = await today();
                await post(owner, `/recipes/${id}/plan`, {
                    date: day,
                    slot: "dinner",
                    servings: "3",
                });
                const [plan] = await rows<{ id: string }>(
                    "select id::text from public.recipe_plans",
                );
                const path = `/recipes/plan/${plan!.id}/move`;
                const none = await post(owner, path, {
                    date: addDays(day, 1),
                    slot: "dinner",
                    back: "plan",
                });
                expect(none.status).toBe(303);
                const blank = await post(owner, path, {
                    date: addDays(day, 2),
                    slot: "dinner",
                    servings: "",
                    back: "plan",
                });
                expect(blank.status).toBe(303);
                expect(await planRows()).toEqual([
                    {
                        servings: 3,
                        member_ids: [],
                        date: addDays(day, 2),
                        slot: "dinner",
                    },
                ]);
                const zero = await post(owner, path, {
                    date: addDays(day, 2),
                    slot: "dinner",
                    servings: "0",
                    back: "plan",
                });
                expect(zero.status).toBe(400);
                expect(zero.html).toContain("data-sheet-open-on-load");
                expect((await planRows())[0]!.servings).toBe(3);
            });

            test("add-missing puts only the ticked foods on the list", async () => {
                const id = await saved();
                await marketWithOther();
                const onion = await seedFood(getCtx().sql, householdId, {
                    name: "Onion",
                });
                await post(owner, `/recipes/${id}/ingredients`, {
                    food_id: onion,
                    amount: "1",
                    unit: "each",
                });
                await post(owner, `/recipes/${id}/plan`, {
                    date: await today(),
                    slot: "dinner",
                    servings: "2",
                });
                const res = await post(owner, "/recipes/plan/add-missing", [
                    ["back", "plan"],
                    ["food_ids_sent", "1"],
                    ["food_ids[]", onion],
                ]);
                expect(res.status).toBe(303);
                expect(res.location).toBe("/recipes");
                expect(
                    await rows("select display_name from public.grocery_lines"),
                ).toEqual([{ display_name: "Onion" }]);
            });
        });

        describe("blocked links", () => {
            test("clear with no host empties every refusal in force", async () => {
                const { sql } = getCtx();
                for (const host of ["a.example", "b.example"]) {
                    await sql`insert into public.fetch_host_refusals (household_id, host, status, expires_at) values (${householdId}, ${host}, 403, now() + interval '1 day')`;
                }
                const res = await post(
                    owner,
                    "/settings/household/fetch-refusals/clear",
                );
                expect(res.status).toBe(303);
                expect(res.location).toBe("/settings/household/readers");
                expect(
                    await rows("select 1 from public.fetch_host_refusals"),
                ).toEqual([]);
            });
        });

        describe("a lock race", () => {
            // Council C240 (Sonnet's real-merge probe), 90 rounds in six tests
            // of 15 (one test stays inside the suite's timeout): each round
            // seeds a recipe whose one line is on food B, stock of B and of A,
            // then sends the web cook and the api's merge of B into A together,
            // with 0-39 ms of jitter on one side. A cook takes its
            // foods before its fridge items, so one waits for the other: the
            // cook goes through (from B, or from A once the merge repointed its
            // line) and the merge goes through, never "Try again" or a 409.
            for (const first of [0, 15, 30, 45, 60, 75]) {
                test(`a cook and a real merge of its food at once never deadlock (rounds ${first}-${first + 14} of 90)`, async () => {
                    const { sql } = getCtx();
                    const cookie = await cookieOf(owner);
                    const letters = (n: number) =>
                        String.fromCharCode(97 + (n % 26)) +
                        String.fromCharCode(97 + Math.floor(n / 26));
                    const tally: Record<string, number> = {};
                    for (let round = first; round < first + 15; round++) {
                        await sql.unsafe(
                            "delete from public.meals; delete from public.fridge_items; delete from public.recipes; delete from public.stock_movements",
                        );
                        const a = await seedFood(sql, householdId, {
                            name: `Keep ${letters(round)}x`,
                        });
                        const b = await seedFood(sql, householdId, {
                            name: `Drop ${letters(round)}x`,
                        });
                        const id = await saved(`Merged ${letters(round)}x`);
                        await sql.unsafe(
                            `update public.recipe_ingredients set food_id = '${b}', display_name = 'Drop' where recipe_id = '${id}'`,
                        );
                        for (const food of [b, a]) {
                            const res = await post(
                                member,
                                "/kitchen/fridge/items",
                                {
                                    location_id: fridgeId,
                                    kind: "food",
                                    food_id: food,
                                    qty_amount: "1000",
                                    qty_unit: "g",
                                },
                            );
                            expect(res.status).toBe(303);
                        }
                        // The jitter is the race: the council's probe crossed the
                        // cook and the merge 0-39 ms apart, which is what made the
                        // old lock order deadlock (event-loop turns are too close).
                        const jitter = (round * 7) % 40;
                        const apart = (ms: number) =>
                            // oxlint-disable-next-line foodable/no-wall-clock-waits -- the wait is the race under test: 0-39 ms between a cook and a merge, as the council's probe sent them
                            Bun.sleep(ms);
                        const [cook, merge] = await Promise.all([
                            (async () => {
                                if (round % 2) await apart(jitter);
                                return post(
                                    owner,
                                    `/recipes/${id}/cook/confirm`,
                                    {
                                        servings: "1",
                                        log_serving: round % 2 ? "1" : "",
                                        meal_type: "dinner",
                                        submit_key: `mc${round}`,
                                    },
                                );
                            })(),
                            (async () => {
                                if (!(round % 2)) await apart(jitter);
                                const res = await fetch(
                                    `${api.url}/api/v1/foods/merges`,
                                    {
                                        method: "POST",
                                        headers: {
                                            cookie,
                                            "content-type": "application/json",
                                        },
                                        body: JSON.stringify({
                                            keep_id: a,
                                            drop_id: b,
                                        }),
                                    },
                                );
                                await res.text();
                                return res.status;
                            })(),
                        ]);
                        const key = `cook ${cook.status}${cook.html.includes("Try again") ? " try again" : ""} merge ${merge}`;
                        tally[key] = (tally[key] ?? 0) + 1;
                        // The serving came out of one food or the other, once.
                        expect(
                            await rows(
                                "select sum(delta)::float8 as taken from public.stock_movements where reason = 'cook'",
                            ),
                        ).toEqual([{ taken: -100 }]);
                        await ledgerWhole();
                    }
                    expect(tally).toEqual({ "cook 303 merge 200": 15 });
                });
            }

            // Council C243 and C244 (Opus's c13, Sonnet's WHOLERACE), 40 rounds
            // in four tests of 10: the api's whole-recipe grocery add (the
            // add_recipe_to_grocery tool's path) and a real delete of its store,
            // 0-29 ms apart. Each line holds its store and section after its
            // food, so the add goes through or is refused "Unknown store." /
            // "Unknown section." in place, never a foreign-key 500, and no line
            // is left on a store that is gone.
            for (const first of [0, 10, 20, 30]) {
                test(`a whole-recipe grocery add and a real delete of its store at once never 500 (rounds ${first}-${first + 9} of 40)`, async () => {
                    const { sql } = getCtx();
                    const cookie = await cookieOf(owner);
                    const id = await saved("Whole race");
                    const tally: Record<string, number> = {};
                    const send = (path: string, init: RequestInit) =>
                        fetch(`${api.url}${path}`, {
                            ...init,
                            headers: {
                                cookie,
                                "content-type": "application/json",
                            },
                        });
                    for (let round = first; round < first + 10; round++) {
                        await sql.unsafe(
                            "delete from public.grocery_lines; delete from public.grocery_stores",
                        );
                        const store = await seedGroceryStore(
                            sql,
                            householdId,
                            `Market ${round}`,
                        );
                        const other = await seedGrocerySection(
                            sql,
                            householdId,
                            store,
                            "Other",
                        );
                        await sql`update public.grocery_sections set is_other = true, sort_order = 99 where id = ${other}`;
                        // The jitter is the race: the council's probes sent the
                        // add and the delete 0-29 ms apart.
                        const jitter = (round * 5) % 30;
                        const [added, deleted] = await Promise.all([
                            send(`/api/v1/recipes/recipes/${id}/grocery`, {
                                method: "POST",
                                body: JSON.stringify({
                                    store_id: store,
                                    total_portions: 2,
                                }),
                            }),
                            (async () => {
                                // oxlint-disable-next-line foodable/no-wall-clock-waits -- the wait is the race under test: 0-29 ms between the add and the delete, as the council's probes sent them
                                await Bun.sleep(jitter);
                                return send(
                                    `/api/v1/kitchen/stores/${store}?mode=delete&lines=0`,
                                    { method: "DELETE" },
                                );
                            })(),
                        ]);
                        const detail = added.ok
                            ? ""
                            : ` ${String(((await added.json()) as { detail?: string }).detail)}`;
                        await deleted.text();
                        const key = `add ${added.status}${detail} delete ${deleted.status}`;
                        tally[key] = (tally[key] ?? 0) + 1;
                        expect(
                            await rows(
                                "select 1 from public.grocery_lines gl where not exists (select 1 from public.grocery_stores s where s.id = gl.store_id)",
                            ),
                        ).toEqual([]);
                    }
                    for (const key of Object.keys(tally)) {
                        expect([
                            "add 200 delete 204",
                            "add 200 delete 422",
                            "add 422 Unknown store. delete 204",
                            "add 422 Unknown section. delete 204",
                        ]).toContain(key);
                    }
                });
            }

            // Council C245 (Sonnet's "opposite order" probe), 25 rounds in
            // five tests of 5: the owner and a member each paste a recipe that
            // makes the same two new foods, in opposite order, at the same
            // moment. An import makes its new foods in name order, so the
            // second waits for the first and finds its foods: both go through,
            // as on d9caf985, never "Try again".
            for (const first of [0, 5, 10, 15, 20]) {
                test(`two imports making the same new foods in opposite order both go through (rounds ${first}-${first + 4} of 25)`, async () => {
                    const letters = (n: number) =>
                        String.fromCharCode(97 + (n % 26)) +
                        String.fromCharCode(97 + Math.floor(n / 26));
                    const tally: Record<string, number> = {};
                    for (let round = first; round < first + 5; round++) {
                        const a = `Zucchini${letters(round)}x`;
                        const b = `Yam${letters(round)}y`;
                        const paste = (name: string, lines: string[]) => ({
                            import_step: "paste",
                            text_only: "1",
                            text: `${name}\n\nIngredients\n${lines.map((l) => `100 g ${l}`).join("\n")}\n\nSteps\n1. Bake.`,
                        });
                        const [one, two] = await Promise.all([
                            post(
                                owner,
                                "/recipes/import",
                                paste("Pie one", [a, b]),
                            ),
                            post(
                                member,
                                "/recipes/import",
                                paste("Pie two", [b, a]),
                            ),
                        ]);
                        const key = [one, two]
                            .map(
                                (r) =>
                                    `${r.status}${r.html.includes("Try again") ? " try again" : ""}`,
                            )
                            .join("/");
                        tally[key] = (tally[key] ?? 0) + 1;
                    }
                    expect(tally).toEqual({ "303/303": 5 });
                    // One food per name, each recipe filed under both.
                    expect(
                        await rows(
                            "select normalized_name, count(*)::int as n from public.foods where normalized_name like 'zucchini%' or normalized_name like 'yam%' group by normalized_name having count(*) > 1",
                        ),
                    ).toEqual([]);
                    expect(
                        await rows(
                            "select count(*)::int as n from public.recipe_ingredients",
                        ),
                    ).toEqual([{ n: 20 }]);
                });
            }

            test("a Saved recipe delete that loses a lock race says try again in place", async () => {
                const { sql, pg } = getCtx();
                const mine = await saved("Bob's soup", member);
                const salt = await seedFood(sql, householdId, {
                    name: "Salt",
                });
                const cookie = await cookieOf(member);
                let res: Answer | undefined;
                const other = new SQL(pg.url);
                // The delete locks the recipe, then the food; this holds the
                // food and then asks for the recipe, so the two cross and
                // Postgres breaks the cycle on the side that waited first.
                await other.begin(async (tx) => {
                    await tx`select 1 from public.foods where id = ${salt} for update`;
                    const sent = Promise.resolve(
                        app.request("http://x/settings/saved/bulk/delete", {
                            method: "POST",
                            headers: { ...FORM, cookie },
                            body: new URLSearchParams([
                                ["recipe_ids[]", mine],
                                ["food_ids[]", salt],
                                ["return_to", "/settings/saved"],
                            ]).toString(),
                        }),
                    ).then(answer);
                    let waiting = 0;
                    while (waiting === 0) {
                        const [row] = await sql`
                            select count(*)::int as n from pg_stat_activity
                            where datname = current_database()
                            and wait_event_type = 'Lock'`;
                        waiting = row.n;
                    }
                    await tx`select 1 from public.recipes where id = ${mine} for update`;
                    res = await sent;
                });
                await other.close();
                expect(res?.status).toBe(400);
                expect(res?.html).toContain(
                    "Someone else changed this at the same time. Try again.",
                );
                expect(
                    await rows("select count(*)::int as n from public.recipes"),
                ).toEqual([{ n: 1 }]);
            });
        });
    },
);
