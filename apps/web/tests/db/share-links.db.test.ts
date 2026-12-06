// The public share page against real Postgres, driven the way a visitor
// reaches it: no actor of its own, so the route has to bring the household
// scope it needs, and a code path that forgot to would throw here.
import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import type { SQL } from "bun";
import { Hono } from "hono";
import {
    seedFood,
    seedGroceryLine,
    seedHousehold,
    seedMember,
    seedRecipe as seedRecipeRows,
} from "../support/fixtures.js";
import { describeDb, realApiAvailable } from "../support/db.js";
import { useRealApi } from "../support/web-db.js";
import { hashToken, mintShareToken } from "../../src/view/lib/sharing.js";
import { parseShareDocument } from "../../src/view/lib/sharing-document.js";
import { createShareLinksRoutes } from "../../src/web/routes/share-links.js";

process.env.SESSION_SECRET ||= "01234567890123456789012345678901";

// Strings that must never reach a visitor, each distinctive enough that a hit
// anywhere in the HTML is a leak.
const SECRET = {
    memberName: "Zorblax Quillfeather",
    email: "zorblax.quillfeather@leak-check.test",
    household: "Quillfeather Household Secret",
    recipeNotes: "NOTES-7731-do-not-share",
    sourceUrl: "https://secret-source.leak-check.test/recipe",
    lineNote: "LINENOTE-4419-do-not-share",
};

describeDb(realApiAvailable, "public share page", (getCtx) => {
    let sql: SQL;
    let householdId: string;
    let ownerId: string;
    let otherHouseholdId: string;
    let otherOwnerId: string;

    const web = useRealApi(getCtx);

    beforeEach(async () => {
        const ctx = getCtx();
        sql = ctx.sql;
        await ctx.truncateAll();
        const a = await seedHousehold(sql);
        householdId = a.householdId;
        ownerId = a.userId;
        const b = await seedHousehold(sql);
        otherHouseholdId = b.householdId;
        otherOwnerId = b.userId;
        await sql`update public.users set email = ${SECRET.email} where id = ${ownerId}`;
        await sql`update public.households set name = ${SECRET.household} where id = ${householdId}`;
        await sql`update public.household_members set display_name = ${SECRET.memberName} where user_id = ${ownerId}`;
        await web.flag(ownerId, "mcp-share-links", true);
    });

    const app = () => new Hono().route("/", createShareLinksRoutes());

    async function seedRecipe(
        hh: string,
        by: string,
        name: string,
        notes: string | null = null,
    ) {
        const foodId = await seedFood(sql, hh, { name: `${name} lentils` });
        const { id } = await seedRecipeRows(sql, hh, by, {
            name,
            yieldPortions: 4,
            instructions: "1. Rinse.\n2. Simmer.",
            tags: ["dinner"],
            notes,
            sourceUrl: SECRET.sourceUrl,
            ingredients: [
                { name: "Red lentils", foodId, amount: 300, unit: "g" },
            ],
        });
        return { recipe: { id }, foodId };
    }

    /** Another line on a recipe, pointed at any food. */
    async function insertIngredient(line: {
        householdId: string;
        recipeId: string;
        displayName: string;
        amount: number;
        unit: string;
        foodId: string;
        sortOrder: number;
    }) {
        await sql`
                insert into public.recipe_ingredients (
                    household_id, recipe_id, kind, display_name, amount, unit,
                    sort_order, food_id
                )
                values (
                    ${line.householdId}, ${line.recipeId}, ${"food"}, ${line.displayName},
                    ${line.amount}, ${line.unit}, ${line.sortOrder}, ${line.foodId}
                )
            `;
    }

    const revoke = (linkId: string) =>
        web.as(ownerId, "DELETE", `/api/v1/recipes/share-links/${linkId}`);

    async function mint(
        _hh: string,
        by: string,
        kind: "recipe" | "grocery_list",
        targetId: string | null,
    ) {
        return web.shareLink(by, kind, targetId);
    }

    test("a live recipe token shows the recipe", async () => {
        const { recipe } = await seedRecipe(
            householdId,
            ownerId,
            "Lentil soup",
        );
        const { token } = await mint(householdId, ownerId, "recipe", recipe.id);
        const res = await app().request(`/s/${token}`);
        expect(res.status).toBe(200);
        const html = await res.text();
        expect(html).toContain("Lentil soup");
        expect(html).toContain("Red lentils");
        expect(html).toContain("300 g");
        expect(html).toContain("Rinse.");
        expect(html).toContain("dinner");
        expect(html).toContain("4 servings");
    });

    async function seedGroceryList() {
        // Two stores whose sort order is the reverse of their insert order,
        // sections likewise, and lines inserted against aisle order.
        const marketId = crypto.randomUUID();
        const cornerId = crypto.randomUUID();
        await sql`insert into public.grocery_stores (id, household_id, name, sort_order) values (${marketId}, ${householdId}, ${"Market"}, ${1}), (${cornerId}, ${householdId}, ${"Corner Shop"}, ${0})`;
        const dairy = crypto.randomUUID();
        const produce = crypto.randomUUID();
        await sql`insert into public.grocery_sections (id, household_id, store_id, name, sort_order, hidden, is_other) values (${dairy}, ${householdId}, ${cornerId}, ${"Dairy"}, ${1}, ${false}, ${false}), (${produce}, ${householdId}, ${cornerId}, ${"Produce"}, ${0}, ${false}, ${false})`;
        const marketSection = crypto.randomUUID();
        await sql`insert into public.grocery_sections (id, household_id, store_id, name, sort_order, hidden, is_other) values (${marketSection}, ${householdId}, ${marketId}, ${"Aisle"}, ${0}, ${false}, ${false})`;
        const add = async (
            displayName: string,
            storeId: string,
            sectionId: string,
            amount: number,
            unit: string,
            checked = false,
        ) => {
            const foodId = await seedFood(sql, householdId, {
                name: `${displayName} food`,
            });
            await seedGroceryLine(sql, {
                householdId,
                storeId,
                sectionId,
                foodId,
                displayName,
                amount,
                unit,
                checked,
                note: SECRET.lineNote,
            });
            return foodId;
        };
        const foodIds = [
            await add("Rice", marketId, marketSection, 1, "kg"),
            await add("Milk", cornerId, dairy, 2, "l"),
            await add("Leeks", cornerId, produce, 3, "each", true),
        ];
        return { foodIds };
    }

    test("a grocery token shows the lines grouped by store, in the app's order", async () => {
        await seedGroceryList();
        const { token } = await mint(
            householdId,
            ownerId,
            "grocery_list",
            null,
        );
        const res = await app().request(`/s/${token}`);
        expect(res.status).toBe(200);
        const html = await res.text();
        const at = (s: string) => html.indexOf(s);
        // Corner Shop (sort 0) before Market (sort 1); within the corner
        // shop, Produce's Leeks before Dairy's Milk, though Milk was
        // inserted first.
        expect(at("Corner Shop")).toBeGreaterThan(-1);
        expect(at("Corner Shop")).toBeLessThan(at("Leeks"));
        expect(at("Leeks")).toBeLessThan(at("Milk"));
        expect(at("Milk")).toBeLessThan(at("Market"));
        expect(at("Market")).toBeLessThan(at("Rice"));
        expect(html).toContain("fd-item-row__done");
    });

    test("the page carries nothing of the household's people, ids or notes", async () => {
        const { recipe, foodId } = await seedRecipe(
            householdId,
            ownerId,
            "Lentil soup",
            SECRET.recipeNotes,
        );
        const { foodIds } = await seedGroceryList();
        const tokens = [
            (await mint(householdId, ownerId, "recipe", recipe.id)).token,
            (await mint(householdId, ownerId, "grocery_list", null)).token,
        ];
        const ids = [
            householdId,
            ownerId,
            otherHouseholdId,
            otherOwnerId,
            recipe.id,
            foodId,
            ...foodIds,
        ];
        for (const token of tokens) {
            const res = await app().request(`/s/${token}`);
            expect(res.status).toBe(200);
            const html = await res.text();
            for (const secret of [
                ...Object.values(SECRET),
                ...ids,
                "test-" + ownerId,
            ]) {
                expect(html).not.toContain(secret);
            }
            // and not the token itself either
            expect(html).not.toContain(token);
        }
    });

    test("a signed-in member of another household sees the same page and none of their own data", async () => {
        const mine = await seedRecipe(
            otherHouseholdId,
            otherOwnerId,
            "VIEWER-ONLY-RECIPE",
        );
        await sql`update public.household_members set display_name = ${"VIEWER-DISPLAY-NAME"} where user_id = ${otherOwnerId}`;
        const { recipe } = await seedRecipe(
            householdId,
            ownerId,
            "Lentil soup",
        );
        const { token } = await mint(householdId, ownerId, "recipe", recipe.id);
        const bare = await app().request(`/s/${token}`);
        const cookie = await web.cookieOf(otherOwnerId);
        const signedIn = await app().request(`/s/${token}`, {
            headers: { cookie },
        });
        expect(signedIn.status).toBe(200);
        const html = await signedIn.text();
        expect(html).toBe(await bare.text());
        for (const mine_ of [
            "VIEWER-ONLY-RECIPE",
            "VIEWER-DISPLAY-NAME",
            mine.recipe.id,
            otherOwnerId,
            otherHouseholdId,
        ]) {
            expect(html).not.toContain(mine_);
        }
        expect(html).not.toContain("toast");
        expect(html).not.toContain("/logout");
    });

    test("a link cannot be pointed at another household's recipe", async () => {
        const theirs = await seedRecipe(
            otherHouseholdId,
            otherOwnerId,
            "Secret stew",
        );
        const token = mintShareToken();
        await sql`
                insert into public.share_links (
                    household_id, kind, target_id, token_hash, created_by
                )
                values (
                    ${householdId}, ${"recipe"}, ${theirs.recipe.id},
                    ${hashToken(token)}, ${ownerId}
                )
            `;
        const res = await app().request(`/s/${token}`);
        expect(res.status).toBe(404);
        expect(await res.text()).toBe("Not found");
    });

    test("revoked, expired, unknown, malformed, deleted-recipe and flag-off give byte-identical 404s", async () => {
        const { recipe } = await seedRecipe(
            householdId,
            ownerId,
            "Lentil soup",
        );
        const revoked = await mint(householdId, ownerId, "recipe", recipe.id);
        await revoke(revoked.link.id);
        const expired = await mint(householdId, ownerId, "recipe", recipe.id);
        await sql`update public.share_links set expires_at = now() - interval '1 hour' where id = ${expired.link.id}`;
        const deleted = await seedRecipe(householdId, ownerId, "Gone soon");
        const orphaned = await mint(
            householdId,
            ownerId,
            "recipe",
            deleted.recipe.id,
        );
        await sql`delete from public.recipes where id = ${deleted.recipe.id}`;
        const live = await mint(householdId, ownerId, "recipe", recipe.id);

        const shoot = async (path: string) => {
            const res = await app().request(path);
            return {
                status: res.status,
                body: await res.text(),
                headers: [...res.headers.entries()].sort(([a], [b]) =>
                    a.localeCompare(b),
                ),
            };
        };
        const refusals = [
            await shoot(`/s/${revoked.token}`),
            await shoot(`/s/${expired.token}`),
            await shoot(`/s/${orphaned.token}`),
            await shoot(`/s/${mintShareToken()}`),
            await shoot("/s/not-a-token"),
        ];
        await web.flag(ownerId, "mcp-share-links", false);
        refusals.push(await shoot(`/s/${live.token}`));
        for (const refusal of refusals) {
            expect(refusal.status).toBe(404);
            expect(refusal).toEqual(refusals[0]!);
        }
        expect(refusals[0]!.body).toBe("Not found");
        const names = refusals[0]!.headers.map(([n]) => n);
        expect(names).toContain("x-robots-tag");
        expect(names).toContain("referrer-policy");
        expect(names).toContain("cache-control");
    });

    test("a link to a recipe that is now a draft is the unknown-token 404, as a page and as a document", async () => {
        const { recipe } = await seedRecipe(
            householdId,
            ownerId,
            "Lentil soup",
        );
        // Minted while the recipe was saved; an old unverified import
        // became a draft since.
        const old = await mint(householdId, ownerId, "recipe", recipe.id);
        await sql`update public.recipes set verification = 'unverified' where id = ${recipe.id}`;
        const shoot = async (path: string) => {
            const res = await app().request(path);
            return {
                status: res.status,
                body: await res.text(),
                headers: [...res.headers.entries()].sort(([a], [b]) =>
                    a.localeCompare(b),
                ),
            };
        };
        const unknown = await shoot(`/s/${mintShareToken()}`);
        expect(unknown.status).toBe(404);
        expect(await shoot(`/s/${old.token}`)).toEqual(unknown);
        expect(await shoot(`/s/${old.token}.json`)).toEqual(unknown);
    });

    describe("the portable recipe document", () => {
        test("a live recipe token answers a document that parses, with the headers", async () => {
            const { recipe, foodId } = await seedRecipe(
                householdId,
                ownerId,
                "Lentil soup",
                SECRET.recipeNotes,
            );
            await sql`update public.foods set calories = ${352}, protein_g = ${24.6}, grams_per_ml = ${0.85}, brand = ${"BRAND-9921"} where id = ${foodId}`;
            const { token } = await mint(
                householdId,
                ownerId,
                "recipe",
                recipe.id,
            );
            const res = await app().request(`/s/${token}.json`);
            expect(res.status).toBe(200);
            expect(res.headers.get("content-type")).toContain(
                "application/json",
            );
            expect(res.headers.get("cache-control")).toBe("no-store");
            expect(res.headers.get("x-robots-tag")).toBe("noindex");
            expect(res.headers.get("referrer-policy")).toBe("no-referrer");
            expect(res.headers.get("content-security-policy")).toContain(
                "default-src 'none'",
            );
            expect(res.headers.get("access-control-allow-origin")).toBeNull();
            const text = await res.text();
            const doc = parseShareDocument(text);
            expect(doc).toMatchObject({
                version: 1,
                name: "Lentil soup",
                portions: 4,
                instructions: "1. Rinse.\n2. Simmer.",
                tags: ["dinner"],
            });
            expect(doc.ingredients).toHaveLength(1);
            expect(doc.ingredients[0]).toMatchObject({
                food_name: "Lentil soup lentils",
                amount: 300,
                unit: "g",
                food: {
                    calories: 352,
                    protein_g: 24.6,
                    grams_per_ml: 0.85,
                    fat_g: null,
                    grams_per_each: null,
                },
            });
            for (const secret of [
                ...Object.values(SECRET),
                "BRAND-9921",
                householdId,
                ownerId,
                recipe.id,
                foodId,
                token,
            ]) {
                expect(text).not.toContain(secret);
            }
        });

        test("an ingredient pointed at another household's food never ships that food", async () => {
            const { recipe } = await seedRecipe(
                householdId,
                ownerId,
                "Lentil soup",
            );
            const theirFood = await seedFood(sql, otherHouseholdId, {
                name: "THEIR-FOOD-NAME",
            });
            await sql`update public.foods set calories = ${999} where id = ${theirFood}`;
            // Nothing in the schema stops an ingredient naming a food of
            // another household; the load is scoped to the link's own.
            await insertIngredient({
                householdId,
                recipeId: recipe.id,
                displayName: "Stew base",
                amount: 100,
                unit: "g",
                foodId: theirFood,
                sortOrder: 1,
            });
            const { token } = await mint(
                householdId,
                ownerId,
                "recipe",
                recipe.id,
            );
            const res = await app().request(`/s/${token}.json`);
            expect(res.status).toBe(200);
            const text = await res.text();
            expect(text).not.toContain("THEIR-FOOD-NAME");
            expect(text).not.toContain("999");
            const doc = parseShareDocument(text);
            const stew = doc.ingredients.find(
                (i) => i.food_name === "Stew base",
            );
            expect(stew?.food.calories).toBeNull();
        });

        test("a grocery link, revoked, expired, unknown, malformed, deleted and flag-off all give the HTML page's 404", async () => {
            const { recipe } = await seedRecipe(
                householdId,
                ownerId,
                "Lentil soup",
            );
            const grocery = await mint(
                householdId,
                ownerId,
                "grocery_list",
                null,
            );
            const revoked = await mint(
                householdId,
                ownerId,
                "recipe",
                recipe.id,
            );
            await revoke(revoked.link.id);
            const expired = await mint(
                householdId,
                ownerId,
                "recipe",
                recipe.id,
            );
            await sql`update public.share_links set expires_at = now() - interval '1 hour' where id = ${expired.link.id}`;
            const deleted = await seedRecipe(householdId, ownerId, "Gone soon");
            const orphaned = await mint(
                householdId,
                ownerId,
                "recipe",
                deleted.recipe.id,
            );
            await sql`delete from public.recipes where id = ${deleted.recipe.id}`;
            const live = await mint(householdId, ownerId, "recipe", recipe.id);

            const shoot = async (path: string) => {
                const res = await app().request(path);
                return {
                    status: res.status,
                    body: await res.text(),
                    headers: [...res.headers.entries()].sort(([a], [b]) =>
                        a.localeCompare(b),
                    ),
                };
            };
            const html404 = await shoot(`/s/${mintShareToken()}`);
            expect(html404.status).toBe(404);
            const refusals = [
                await shoot(`/s/${grocery.token}.json`),
                await shoot(`/s/${revoked.token}.json`),
                await shoot(`/s/${expired.token}.json`),
                await shoot(`/s/${orphaned.token}.json`),
                await shoot(`/s/${mintShareToken()}.json`),
                await shoot("/s/not-a-token.json"),
                await shoot(`/s/${live.token}.JSON`),
                await shoot(`/s/${live.token}.json.json`),
            ];
            await web.flag(ownerId, "mcp-share-links", false);
            refusals.push(await shoot(`/s/${live.token}.json`));
            for (const refusal of refusals) {
                expect(refusal).toEqual(html404);
            }
        });

        test("a recipe with stray control characters in its text still answers a document, with the characters removed", async () => {
            const { recipe } = await seedRecipe(
                householdId,
                ownerId,
                "Lentil soup",
            );
            // What pasted Word or PDF text leaves behind: the recipe
            // writes accept them, the document parser does not.
            await sql`
                    update public.recipes
                    set name = ${"Lentil\u000b soup"},
                        instructions = ${"Mix.\u000bBake.\u000c\u0007Serve."},
                        tags = ${sql.array(["so\u0007up"], "text")}
                    where id = ${recipe.id}
                `;
            const { token } = await mint(
                householdId,
                ownerId,
                "recipe",
                recipe.id,
            );
            const html = await app().request(`/s/${token}`);
            expect(html.status).toBe(200);
            const res = await app().request(`/s/${token}.json`);
            expect(res.status).toBe(200);
            const doc = parseShareDocument(await res.text());
            expect(doc).toMatchObject({
                name: "Lentil soup",
                instructions: "Mix.Bake.Serve.",
                tags: ["soup"],
            });
        });

        test("a recipe outside the document's bounds is the same 404, not a truncated document", async () => {
            const { recipe } = await seedRecipe(
                householdId,
                ownerId,
                "Lentil soup",
            );
            await sql`update public.recipes set name = ${"x".repeat(250)} where id = ${recipe.id}`;
            const { token } = await mint(
                householdId,
                ownerId,
                "recipe",
                recipe.id,
            );
            const html404 = await app().request(`/s/${mintShareToken()}`);
            const res = await app().request(`/s/${token}.json`);
            expect(res.status).toBe(404);
            expect(await res.text()).toBe(await html404.text());
        });
    });

    test("mcp-share-links is judged for the member who made the link", async () => {
        // The api's flag is the household's (Settings › Flags), judged with
        // the role of whoever made the link; the owner-only (internal)
        // reading is covered in "share links under an internal flag" below.
        const { recipe } = await seedRecipe(
            householdId,
            ownerId,
            "Lentil soup",
        );
        const { token } = await mint(householdId, ownerId, "recipe", recipe.id);
        expect((await app().request(`/s/${token}`)).status).toBe(200);
        await web.flag(ownerId, "mcp-share-links", false);
        expect((await app().request(`/s/${token}`)).status).toBe(404);
    });
});

// With the flag set to owner-only (`internal`, a user-unit flag judged by role),
// a link answers when an owner or admin made it and not when a member did: the
// flag is judged for the member who made the link, not for the visitor.
describeDb(realApiAvailable, "share links under an internal flag", (getCtx) => {
    const web = useRealApi(getCtx, {
        env: { FOODABLE_FLAGS: "off-lookups:off,mcp-share-links:internal" },
    });
    const app = () => new Hono().route("/", createShareLinksRoutes());

    test("an owner's link answers and a member's does not", async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        const { userId: ownerId, householdId } = await seedHousehold(sql);
        const memberId = await seedMember(sql, householdId);
        const { id: recipeId } = await seedRecipeRows(
            sql,
            householdId,
            ownerId,
            {
                name: "Lentil soup",
                ingredients: [{ name: "Red lentils", amount: 300, unit: "g" }],
            },
        );
        const mine = await web.shareLink(ownerId, "recipe", recipeId);
        expect((await app().request(`/s/${mine.token}`)).status).toBe(200);
        const token = mintShareToken();
        await sql`
            insert into public.share_links (household_id, kind, target_id, token_hash, created_by)
            values (${householdId}, ${"recipe"}, ${recipeId}, ${hashToken(token)}, ${memberId})
        `;
        expect((await app().request(`/s/${token}`)).status).toBe(404);
    });
});
