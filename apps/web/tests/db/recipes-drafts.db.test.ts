// An imported draft in the app, through the web in front of the real api:
// the leave guard on the importer's landing, the draft card and Save, what a
// draft cannot do (cook, plan, star), Discard, and drafts in the list.
import { beforeEach, expect, test } from "bun:test";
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
import { TOASTS } from "../../src/copy/toasts.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

/** A fixed expiry far ahead, so the words never depend on the day the test runs. */
const EXPIRES = "2030-12-03T12:00:00.000Z";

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

describeDb(realApiAvailable, "drafts in the app", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let BOB: string;
    let householdId: string;
    let recipeId: string;
    let flour: string;
    const sql = () => getCtx().sql;

    beforeEach(async () => {
        await getCtx().truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql()));
        BOB = await seedMember(sql(), householdId, { displayName: "Bob" });
        flour = await seedFood(sql(), householdId, { name: "Flour" });
        await sql()`update public.foods set default_unit = 'g', calories = 364, protein_g = 10, carbs_g = 76, fat_g = 1 where id = ${flour}::uuid`;
        ({ id: recipeId } = await seedRecipe(sql(), householdId, ALICE, {
            name: "Pancakes",
            yieldPortions: 2,
            instructions: "1. Fry.",
            ingredients: [{ name: "Flour", amount: 100, unit: "g" }],
        }));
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

    /** A draft imported from pasted text: no steps yet unless given, so the check fails. */
    async function draftOf(
        opts: {
            creatorId?: string;
            name?: string;
            steps?: string;
            expiresAt?: string;
            importedAt?: string;
        } = {},
    ) {
        const { id } = await seedRecipe(
            sql(),
            householdId,
            opts.creatorId ?? ALICE,
            {
                name: opts.name ?? "Imported stew",
                yieldPortions: 2,
                instructions: opts.steps ?? null,
                ingredients: [{ name: "Flour", amount: 100, unit: "g" }],
                draft: {},
            },
        );
        await sql()`update public.recipes set draft_expires_at = ${opts.expiresAt ?? EXPIRES} where id = ${id}::uuid`;
        if (opts.importedAt) {
            await sql()`update public.recipe_imports set imported_at = ${opts.importedAt} where recipe_id = ${id}::uuid`;
        }
        return id;
    }

    async function req(
        method: "GET" | "POST",
        path: string,
        body: Record<string, string> | string | null = null,
        who = ALICE,
    ): Promise<Res> {
        const headers: Record<string, string> = {
            cookie: await web.cookieOf(who),
        };
        if (method === "POST")
            headers["content-type"] = "application/x-www-form-urlencoded";
        const res = await app.request(`http://x${path}`, {
            method,
            headers,
            ...(method === "POST"
                ? {
                      body:
                          typeof body === "string"
                              ? body
                              : new URLSearchParams(body ?? {}).toString(),
                  }
                : {}),
        });
        return {
            status: res.status,
            location: res.headers.get("location"),
            html: await res.text(),
            toast: toastOf(res),
        };
    }
    const page = async (id: string, query = "", who = ALICE) =>
        (await req("GET", `/recipes/${id}${query}`, null, who)).html;
    const list = async (who = ALICE, query = "") =>
        (await req("GET", `/recipes${query}`, null, who)).html;
    const save = (id: string, body: string = "", who = ALICE) =>
        req("POST", `/recipes/${id}/save`, body, who);
    const discard = (id: string, who = ALICE) =>
        req("POST", `/recipes/${id}/discard`, "", who);
    async function recipeRow(id: string) {
        const [row] =
            await sql()`select verification, draft_expires_at from public.recipes where id = ${id}::uuid`;
        return row ?? null;
    }

    test("the leave guard is on the importer's landing (?imported=1), and a refresh keeps it", async () => {
        const id = await draftOf();
        const landing = await page(id, "?imported=1");
        expect(landing).toContain('id="fd-recipe-leave-sheet"');
        expect(landing).toContain("Discard this recipe?");
        expect(landing).toContain(
            "Discard deletes it now. A draft you leave unsaved is deleted on Tue 3 Dec.",
        );
        expect(landing).not.toContain("Leaving deletes the draft");
        expect(landing).toContain(
            '<input type="hidden" name="imported" value="1">',
        );
        expect(await page(id, "?imported=1")).toContain(
            'id="fd-recipe-leave-sheet"',
        );
    });

    test("a later visit, another marker value, or a saved recipe has no leave guard", async () => {
        const id = await draftOf();
        const later = await page(id);
        expect(later).toContain('id="fd-recipe-draft"');
        expect(later).not.toContain("fd-recipe-leave-sheet");
        expect(later).not.toContain('name="imported"');
        expect(await page(id, "?imported=0")).not.toContain(
            "fd-recipe-leave-sheet",
        );
        const saved = await page(recipeId, "?imported=1");
        expect(saved).not.toContain("fd-recipe-leave-sheet");
        expect(saved).not.toContain('name="imported"');
    });

    test("the owner opening a member's draft is never held; the member's own landing is", async () => {
        const theirs = await draftOf({ creatorId: BOB });
        const owner = await page(theirs, "?imported=1");
        expect(owner).toContain('id="fd-recipe-draft"');
        expect(owner).toContain(`action="/recipes/${theirs}/discard"`);
        expect(owner).not.toContain("fd-recipe-leave-sheet");
        expect(owner).not.toContain('name="imported"');
        expect(await page(theirs, "?imported=1", BOB)).toContain(
            "fd-recipe-leave-sheet",
        );
    });

    test("a refused Save on the landing keeps the guard; one without the marker does not", async () => {
        const id = await draftOf();
        const marked = await save(id, "imported=1");
        expect(marked.status).toBe(422);
        expect(marked.html).toContain("fd-recipe-leave-sheet");
        const plain = await save(id);
        expect(plain.status).toBe(422);
        expect(plain.html).not.toContain("fd-recipe-leave-sheet");
    });

    test("a draft's page shows what is left and Save, and no Cook, Plan or Share", async () => {
        await web.flag(ALICE, "mcp-share-links", true);
        const id = await draftOf();
        const html = await page(id);
        expect(html).toContain('id="fd-recipe-draft"');
        expect(html).toContain(`action="/recipes/${id}/save"`);
        expect(html).toContain("Add the steps.");
        expect(html).toContain("deleted on Tue 3 Dec");
        expect(html).toContain('id="fd-recipe-draft-bar"');
        for (const gone of [
            'id="fd-recipe-cook-sheet"',
            'id="fd-recipe-plan-sheet"',
            'id="fd-recipe-share-sheet"',
            ">Cook<",
            ">Plan<",
        ]) {
            expect(html).not.toContain(gone);
        }
        expect(html.toLowerCase()).not.toContain("unverified");
        const saved = await page(recipeId);
        expect(saved).not.toContain("/save");
        expect(saved).not.toContain("fd-recipe-draft");
        expect(saved).toContain(">Cook<");
        expect(saved.toLowerCase()).not.toContain("unverified");
    });

    test("Save refuses a failing check in place, listing what is left once, and saves once it passes", async () => {
        const id = await draftOf();
        const refused = await save(id);
        expect(refused.status).toBe(422);
        expect(refused.toast).toBeNull();
        expect(refused.html).toContain("Not saved yet.");
        expect(refused.html).toContain('id="fd-recipe-draft-bar"');
        expect(refused.html.split("Add the steps.")).toHaveLength(2);
        expect((await recipeRow(id)).verification).toBe("unverified");
        const ready = await draftOf({ name: "Ready stew", steps: "1. Simmer" });
        const ok = await save(ready);
        expect([ok.status, ok.location, ok.toast]).toEqual([
            303,
            `/recipes/${ready}`,
            null,
        ]);
        expect(await recipeRow(ready)).toEqual({
            verification: "verified",
            draft_expires_at: null,
        });
        expect((await save(ready)).status).toBe(303);
        expect((await save("nope")).status).toBe(404);
        // A uuid that is no recipe of the household's is the api's 404.
        expect((await save(crypto.randomUUID())).status).toBe(404);
        const after = await page(ready);
        expect(after).not.toContain("fd-recipe-draft");
        expect(after).toContain(">Cook<");
    });

    test("an older import the backfill made a draft shows the draft bar and saves once the check passes", async () => {
        const old = await draftOf({
            name: "Old import",
            steps: "1. Simmer",
            importedAt: "2026-09-01T12:00:00.000Z",
        });
        const html = await page(old);
        expect(html).toContain('id="fd-recipe-draft-bar"');
        expect(html).toContain(`action="/recipes/${old}/save"`);
        expect(html).toContain("deleted on Tue 3 Dec");
        expect(html).not.toContain(">Cook<");
        const res = await save(old);
        expect([res.status, res.location, res.toast]).toEqual([
            303,
            `/recipes/${old}`,
            null,
        ]);
        expect((await recipeRow(old)).verification).toBe("verified");
    });

    test("cooking a draft is refused with the toast that says to save it first", async () => {
        const id = await draftOf({ steps: "1. Simmer" });
        const res = await req("POST", `/recipes/${id}/cook/confirm`, {
            servings: "2",
            meal_type: "dinner",
            log_meals: "0",
            submit_key: "k",
        });
        expect([res.status, res.location]).toEqual([303, `/recipes/${id}`]);
        expect(res.toast?.key).toBe("recipes.unverified.blocked");
        expect(TOASTS[res.toast!.key as keyof typeof TOASTS].text).toBe(
            "This recipe is a draft. Save it before you cook it.",
        );
        expect(await sql()`select id from public.meals`).toHaveLength(0);
        const [left] =
            await sql()`select sum(amount)::float8 as n from public.fridge_items`;
        expect(left.n).toBe(500);
        expect(
            await sql()`select id from public.stock_movements where reason = 'cook'`,
        ).toHaveLength(0);
    });

    test("logging or starring a draft says it is a draft", async () => {
        const id = await draftOf({ steps: "1. Simmer" });
        const logged = await req(
            "POST",
            `/recipes/${id}/log`,
            new URLSearchParams([
                ["date", shiftDate(utcToday(), 1)],
                ["meal_type", "dinner"],
                ["person", ALICE],
                [`portions_${ALICE}`, "1"],
            ]).toString(),
        );
        expect([logged.status, logged.location]).toEqual([
            303,
            `/recipes/${id}`,
        ]);
        expect(logged.toast?.key).toBe("recipes.unverified.blocked");
        expect(await sql()`select id from public.meals`).toHaveLength(0);
        expect(await page(id)).not.toContain("favourites");
        expect(await page(recipeId)).toContain("favourites");
        const starred = await req("POST", `/recipes/${id}/favourite`, {
            on: "1",
            back: "recipe",
        });
        expect(starred.status).toBe(409);
        expect(starred.html).toContain(
            "That recipe is a draft; save it first.",
        );
        expect(
            await sql()`select recipe_id from public.recipe_favourites`,
        ).toHaveLength(0);
    });

    test("a member's list shows their own drafts with the expiry, apart from the recipes", async () => {
        const mine = await draftOf({ name: "Bob draft", creatorId: BOB });
        await draftOf({ name: "Alice draft" });
        const html = await list(BOB);
        expect(html).toContain('id="fd-recipes-drafts"');
        expect(html).toContain(`href="/recipes/${mine}"`);
        expect(html).toContain("deleted Tue 3 Dec unless saved");
        expect(html).not.toContain("Alice draft");
        expect(
            html.slice(html.indexOf("fd-recipes-all-heading")),
        ).not.toContain("Bob draft");
        expect(html).toContain("1 saved");
        expect(await list(BOB, "?q=draft")).not.toContain(
            'class="fd-recipe-card',
        );
    });

    test("the owner's list shows every household draft", async () => {
        const theirs = await draftOf({ name: "Bob draft", creatorId: BOB });
        const mine = await draftOf({ name: "Alice draft" });
        const html = await list();
        const drafts = html.slice(
            html.indexOf('id="fd-recipes-drafts"'),
            html.indexOf("fd-recipes-all-heading"),
        );
        expect(drafts).toContain(`href="/recipes/${theirs}"`);
        expect(drafts).toContain(`href="/recipes/${mine}"`);
    });

    test("a draft's expiry is the household's local day, on its page and in the list", async () => {
        await sql()`
            insert into public.profiles (user_id, timezone) values (${ALICE}, 'America/New_York')
            on conflict (user_id) do update set timezone = excluded.timezone
        `;
        // 02:00 UTC on Tue 3 Dec is the evening of Mon 2 Dec in New York.
        const id = await draftOf({ expiresAt: "2030-12-03T02:00:00.000Z" });
        const html = await page(id);
        expect(html).toContain("deleted on Mon 2 Dec");
        expect(html).not.toContain("2030-12-03");
        expect(await list()).toContain("deleted Mon 2 Dec unless saved");
    });

    test("with only drafts, the list does not say there are no recipes", async () => {
        await sql()`delete from public.recipes where id = ${recipeId}::uuid`;
        expect(await list()).toContain("No recipes yet");
        await draftOf({ name: "Alice draft" });
        const html = await list();
        expect(html).toContain('id="fd-recipes-drafts"');
        expect(html).toContain("0 saved");
        expect(html).not.toContain("No recipes yet");
    });

    test("Discard draft deletes it and goes back to Recipes; a saved recipe has none", async () => {
        const id = await draftOf();
        const html = await page(id);
        expect(html).toContain("Discard draft");
        expect(html).toContain(`action="/recipes/${id}/discard"`);
        expect(html).not.toContain(`action="/recipes/${id}/delete"`);
        expect(await page(recipeId)).not.toContain("Discard draft");
        const res = await discard(id);
        expect([res.status, res.location]).toEqual([303, "/recipes"]);
        expect(await recipeRow(id)).toBeNull();
        expect((await discard(id)).status).toBe(404);
        expect((await discard("nope")).status).toBe(404);
    });

    test("Discard from a stale page keeps a draft saved since, and says so in place", async () => {
        const id = await draftOf({ steps: "1. Simmer" });
        expect(await page(id)).toContain(`action="/recipes/${id}/discard"`);
        expect((await save(id, "", BOB)).status).toBe(303);
        const res = await discard(id);
        expect(res.status).toBe(409);
        expect(res.html).toContain(
            "Imported stew was already saved, so it was not discarded.",
        );
        expect((await recipeRow(id)).verification).toBe("verified");
    });

    test("only the importer or the owner sees and may use Discard draft", async () => {
        const id = await draftOf();
        const asBob = await page(id, "", BOB);
        expect(asBob).toContain(`action="/recipes/${id}/save"`);
        expect(asBob).not.toContain("Discard draft");
        expect(asBob).not.toContain(`/recipes/${id}/discard`);
        expect((await discard(id, BOB)).status).toBe(403);
        expect(await recipeRow(id)).not.toBeNull();
        const bobs = await draftOf({ name: "Bob stew", creatorId: BOB });
        expect(await page(bobs, "", BOB)).toContain(
            `action="/recipes/${bobs}/discard"`,
        );
        expect((await discard(bobs, BOB)).status).toBe(303);
        expect(await recipeRow(bobs)).toBeNull();
    });
});
