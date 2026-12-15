// Each person's version of a recipe through the web in front of the real api:
// the compare read, align and reset (owner and admins), the version pull-down
// on the recipe page, cooking a version, and the Compare versions page.
import { beforeEach, describe, expect, test } from "bun:test";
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
    type: string;
    toast: ReturnType<typeof toastOf>;
};

/**
 * The cook sheet's form as a browser would post it, after a press of Ate it
 * (`log_meals=1`, the default) or of Cooked it (`0`): the buttons sit outside
 * the form and carry the value.
 */
function cookSheetBody(html: string, logMeals = "1"): URLSearchParams {
    const form = html.match(
        /<form\b[^>]*\bid="fd-recipe-cook-form"[^>]*>[\s\S]*?<\/form>/,
    )?.[0];
    if (!form) throw new Error("cook sheet form not found in page HTML");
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
        params.append(
            name,
            (/value="([^"]*)"/.exec(attrs)?.[1] ?? "on").replaceAll(
                "&amp;",
                "&",
            ),
        );
    }
    params.set("log_meals", logMeals);
    return params;
}

/** The hidden fields of the first form posting to `action`. */
function formFields(html: string, action: string): URLSearchParams {
    const at = html.indexOf(`action="${action}"`);
    const start = at < 0 ? -1 : html.lastIndexOf("<form", at);
    const end = start < 0 ? -1 : html.indexOf("</form>", at);
    expect(end).toBeGreaterThan(0);
    const form = html.slice(start, end + 7);
    return new URLSearchParams(
        [
            ...form.matchAll(
                /<input type="hidden" name="([^"]+)" value="([^"]*)">/g,
            ),
        ].map((m): [string, string] => [m[1]!, m[2]!]),
    );
}

const pullDown = (html: string) =>
    html.match(
        /<div class="fd-menu fd-menu--anchored fd-menu--link fd-recipe-version"[\s\S]*?<\/div><\/div>/,
    )?.[0] ?? "";
const labelsOf = (html: string) =>
    [...html.matchAll(/<span class="fd-menu__label">([^<]*)<\/span>/g)].map(
        (m) => m[1]!,
    );

describeDb(realApiAvailable, "each person's version of a recipe", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let BOB: string;
    let householdId: string;
    let recipeId: string;
    let flour: string;
    let line: string;
    const sql = () => getCtx().sql;

    beforeEach(async () => {
        await getCtx().truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql()));
        await sql()`update public.household_members set display_name = 'Alice' where user_id = ${ALICE}`;
        BOB = await seedMember(sql(), householdId, { displayName: "Bob" });
        flour = await seedFood(sql(), householdId, { name: "Flour" });
        await sql()`
            update public.foods set default_unit = 'g', calories = 364, protein_g = 10, carbs_g = 76, fat_g = 1
            where id = ${flour}::uuid
        `;
        ({
            id: recipeId,
            ingredientIds: [line],
        } = (await seedRecipe(sql(), householdId, ALICE, {
            name: "Pancakes",
            yieldPortions: 2,
            ingredients: [{ name: "Flour", amount: 100, unit: "g" }],
        })) as { id: string; ingredientIds: [string] });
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

    async function req(
        who: string,
        method: "GET" | "POST",
        path: string,
        body?: URLSearchParams | Record<string, string | string[]>,
    ): Promise<Res> {
        const init: RequestInit = {
            method,
            headers: { cookie: await web.cookieOf(who) },
        };
        if (body) {
            const params =
                body instanceof URLSearchParams
                    ? body
                    : new URLSearchParams(
                          Object.entries(body).flatMap(([k, v]) =>
                              [v]
                                  .flat()
                                  .map((one): [string, string] => [k, one]),
                          ),
                      );
            (init.headers as Record<string, string>)["content-type"] =
                "application/x-www-form-urlencoded";
            init.body = params.toString();
        }
        const res = await app.request(`http://x${path}`, init);
        return {
            status: res.status,
            location: res.headers.get("location"),
            type: res.headers.get("content-type") ?? "",
            toast: toastOf(res),
            html: await res.text(),
        };
    }
    const get = (who: string, path: string) => req(who, "GET", path);
    const post = (
        who: string,
        path: string,
        body: URLSearchParams | Record<string, string | string[]> = {},
    ) => req(who, "POST", `/recipes/${recipeId}/${path}`, body);
    const page = async (who: string, query = "") =>
        (await get(who, `/recipes/${recipeId}${query}`)).html;

    async function version(who: string, amount: number) {
        const res = await post(who, "variant", {
            action: "amount",
            ingredient_id: line,
            amount: String(amount),
            unit: "g",
        });
        expect(res.status).toBe(303);
    }
    const twoVersions = async () => {
        await version(ALICE, 60);
        await version(BOB, 80);
    };
    const makeAdmin = (who: string) =>
        sql()`update public.household_members set role = 'admin' where user_id = ${who}`;
    async function compareJson(who = ALICE) {
        const res = await get(who, `/recipes/${recipeId}/versions`);
        return { status: res.status, json: JSON.parse(res.html) };
    }
    const alignKey = async (who: string) =>
        (await compareJson()).json.versions
            .find((v: { userId: string }) => v.userId === who)
            ?.differences.find((d: { ref: string }) => d.ref === line)
            ?.rowKey ?? "";
    const shownRows = async (who: string) =>
        JSON.parse((await post(ALICE, "versions/reset", { user_id: who })).html)
            .rowKeys as string[];
    const base = async () =>
        (
            await sql()`select amount::float8 as amount, unit from public.recipe_ingredients where recipe_id = ${recipeId}::uuid order by sort_order`
        ).map((r: { amount: number; unit: string }) => ({
            amount: r.amount,
            unit: r.unit,
        }));
    const overrides = async () =>
        (
            await sql()`select user_id::text as user_id, amount::float8 as amount from public.recipe_variant_overrides order by user_id`
        ).map((r: { user_id: string; amount: number }) => [
            r.user_id,
            r.amount,
        ]);
    const flourLeft = async () =>
        (
            await sql()`select coalesce(sum(amount), 0)::float8 as n from public.fridge_items where food_id = ${flour}::uuid`
        )[0].n as number;
    const aliceMeals = async () =>
        (
            await sql()`select calories::float8 as calories from public.meals where user_id = ${ALICE}`
        ).map((r: { calories: number }) => r.calories);

    describe("compare, align and reset", () => {
        test("the owner pushes one person's change into the base; the other version stays", async () => {
            await twoVersions();
            const res = await post(ALICE, "versions/align", {
                user_id: ALICE,
                ingredient_id: line,
                row_key: await alignKey(ALICE),
            });
            expect([res.status, res.location, res.toast]).toEqual([
                303,
                `/recipes/${recipeId}`,
                null,
            ]);
            expect(await base()).toEqual([{ amount: 60, unit: "g" }]);
            expect(await overrides()).toEqual([[BOB, 80]]);
        });

        test("an admin can align too; a member is refused align, reset and the compare read", async () => {
            await twoVersions();
            const key = await alignKey(ALICE);
            expect(
                (
                    await post(BOB, "versions/align", {
                        user_id: ALICE,
                        ingredient_id: line,
                        row_key: key,
                    })
                ).status,
            ).toBe(403);
            expect(
                (
                    await post(BOB, "versions/reset", {
                        user_id: ALICE,
                        confirm: "1",
                    })
                ).status,
            ).toBe(403);
            expect((await compareJson(BOB)).status).toBe(403);
            expect(await base()).toEqual([{ amount: 100, unit: "g" }]);
            await makeAdmin(BOB);
            expect(
                (
                    await post(BOB, "versions/align", {
                        user_id: ALICE,
                        ingredient_id: line,
                        row_key: key,
                    })
                ).status,
            ).toBe(303);
            expect(await base()).toEqual([{ amount: 60, unit: "g" }]);
        });

        test("compare answers the base, each version's differences and who uses the base", async () => {
            await version(ALICE, 60);
            const { status, json } = await compareJson();
            expect(status).toBe(200);
            expect(json.recipeId).toBe(recipeId);
            expect(json.base[0]).toMatchObject({
                ingredientId: line,
                displayName: "Flour",
            });
            expect(json.versions).toHaveLength(1);
            expect(json.versions[0]).toMatchObject({
                userId: ALICE,
                displayName: "Alice",
            });
            expect(json.versions[0].differences[0]).toMatchObject({
                kind: "amount",
                ref: line,
                version: { amount: 60, unit: "g" },
            });
            expect(json.usingBase).toEqual([
                { userId: BOB, displayName: "Bob" },
            ]);
        });

        test("align refuses a change saved again since the compare read, or one that is gone", async () => {
            await twoVersions();
            const stale = await alignKey(ALICE);
            await version(ALICE, 500);
            const changed = await post(ALICE, "versions/align", {
                user_id: ALICE,
                ingredient_id: line,
                row_key: stale,
            });
            expect(changed.status).toBe(400);
            expect(changed.html).toContain("Their change changed; look again.");
            expect(await base()).toEqual([{ amount: 100, unit: "g" }]);
            const fresh = await alignKey(ALICE);
            await post(ALICE, "variant/clear");
            const gone = await post(ALICE, "versions/align", {
                user_id: ALICE,
                ingredient_id: line,
                row_key: fresh,
            });
            expect(gone.status).toBe(400);
            expect(gone.html).toContain("That change no longer exists.");
            expect(await base()).toEqual([{ amount: 100, unit: "g" }]);
        });

        test("reset without confirm says what would go; with the rows shown it clears that person only", async () => {
            await twoVersions();
            const preview = await post(ALICE, "versions/reset", {
                user_id: BOB,
            });
            expect(preview.status).toBe(200);
            const json = JSON.parse(preview.html);
            expect(json).toMatchObject({
                confirmRequired: true,
                userId: BOB,
                overrideCount: 1,
            });
            expect(json.rowKeys).toHaveLength(1);
            expect(json.differences[0]).toMatchObject({
                kind: "amount",
                version: { amount: 80, unit: "g" },
            });
            expect(
                (
                    await post(ALICE, "versions/reset", {
                        user_id: BOB,
                        confirm: "0",
                    })
                ).status,
            ).toBe(200);
            expect(await overrides()).toHaveLength(2);
            const res = await post(ALICE, "versions/reset", {
                user_id: BOB,
                confirm: "1",
                row_keys: await shownRows(BOB),
            });
            expect([res.status, res.location, res.toast]).toEqual([
                303,
                `/recipes/${recipeId}`,
                null,
            ]);
            expect((await overrides()).map(([who]: string[]) => who)).toEqual([
                ALICE,
            ]);
        });

        test("a confirm refuses rows that changed since the preview, no rows, or a person with no version", async () => {
            await twoVersions();
            const keys = await shownRows(BOB);
            const added = await post(BOB, "variant", {
                action: "add",
                food_id: flour,
                amount: "5",
                unit: "g",
            });
            expect(added.status).toBe(303);
            const stale = await post(ALICE, "versions/reset", {
                user_id: BOB,
                confirm: "1",
                row_keys: keys,
            });
            expect(stale.status).toBe(400);
            expect(stale.html).toContain("Their version changed");
            expect(
                (
                    await post(ALICE, "versions/reset", {
                        user_id: BOB,
                        confirm: "1",
                    })
                ).status,
            ).toBe(400);
            expect(await overrides()).toHaveLength(3);
            expect(
                (
                    await post(ALICE, "versions/reset", {
                        user_id: BOB,
                        confirm: "1",
                        row_keys: await shownRows(BOB),
                    })
                ).status,
            ).toBe(303);
            expect((await overrides()).map(([who]: string[]) => who)).toEqual([
                ALICE,
            ]);
            const none = await post(ALICE, "versions/reset", {
                user_id: BOB,
                confirm: "1",
                row_keys: keys,
            });
            expect(none.status).toBe(400);
        });

        test("the compare read and the reset preview answer errors as JSON; the confirmed form answers the page", async () => {
            await version(ALICE, 60);
            const asJson = (res: Res, status: number) => {
                expect(res.status).toBe(status);
                expect(res.type).toContain("application/json");
                const error = JSON.parse(res.html).error;
                expect(typeof error).toBe("string");
                return error as string;
            };
            asJson(await get(BOB, `/recipes/${recipeId}/versions`), 403);
            asJson(
                await get(ALICE, `/recipes/${crypto.randomUUID()}/versions`),
                404,
            );
            asJson(await get(ALICE, "/recipes/not-an-id/versions"), 404);
            asJson(await post(BOB, "versions/reset", { user_id: ALICE }), 403);
            asJson(
                await post(ALICE, "versions/reset", { user_id: "not-an-id" }),
                400,
            );
            expect(
                asJson(
                    await post(ALICE, "versions/reset", { user_id: BOB }),
                    400,
                ),
            ).toContain("no version");
            const confirmed = await post(ALICE, "versions/reset", {
                user_id: BOB,
                confirm: "1",
            });
            expect(confirmed.status).toBe(400);
            expect(confirmed.type).toContain("text/html");
        });

        test("another household's recipe, a stranger or an id that is not one is refused, and nothing changes", async () => {
            await twoVersions();
            const { householdId: otherHh, userId: other } =
                await seedHousehold(sql());
            const { id: theirs } = await seedRecipe(sql(), otherHh, other, {
                name: "Theirs",
                yieldPortions: 2,
            });
            const key = await alignKey(ALICE);
            for (const [path, fields] of [
                [
                    "versions/align",
                    { user_id: ALICE, ingredient_id: line, row_key: key },
                ],
                ["versions/reset", { user_id: ALICE, confirm: "1" }],
            ] as const) {
                expect(
                    (
                        await req(
                            ALICE,
                            "POST",
                            `/recipes/${theirs}/${path}`,
                            fields,
                        )
                    ).status,
                ).toBe(400);
            }
            expect(
                (
                    await post(ALICE, "versions/reset", {
                        user_id: crypto.randomUUID(),
                        confirm: "1",
                    })
                ).status,
            ).toBe(400);
            expect(
                (
                    await post(ALICE, "versions/reset", {
                        user_id: "not-an-id",
                        confirm: "1",
                    })
                ).status,
            ).toBe(400);
            expect(
                (
                    await post(ALICE, "versions/align", {
                        user_id: "not-an-id",
                        ingredient_id: line,
                        row_key: key,
                    })
                ).status,
            ).toBe(400);
            expect(
                (
                    await post(ALICE, "versions/align", {
                        user_id: ALICE,
                        ingredient_id: crypto.randomUUID(),
                        row_key: key,
                    })
                ).status,
            ).toBe(400);
            expect(
                (await get(ALICE, `/recipes/${theirs}/versions`)).status,
            ).toBe(404);
            expect(await base()).toEqual([{ amount: 100, unit: "g" }]);
            expect(await overrides()).toHaveLength(2);
        });
    });

    describe("on the recipe page", () => {
        test("the page shows the viewer's own version, and the pull-down lists the household", async () => {
            await version(ALICE, 60);
            const html = await page(ALICE);
            expect(html).toContain("Per serving · Alice · 1 change from base");
            expect(html).toContain("Yours · base 100 g");
            expect(html).toContain(">60 g</span>");
            const menu = pullDown(html);
            expect(labelsOf(menu)).toEqual([
                "Base",
                "Alice",
                "Bob",
                "Compare versions",
            ]);
            expect(menu).toContain(`href="/recipes/${recipeId}?member=base"`);
            expect(menu).toContain(`href="/recipes/${recipeId}"`);
            expect(menu).toContain(`href="/recipes/${recipeId}?member=${BOB}"`);
            expect(menu).toContain(`href="/recipes/${recipeId}/compare"`);
            expect(menu).toMatch(/aria-checked="true"[^>]*>[\s\S]*?Alice/);
        });

        test("another person's version and the base are one address away; a stranger's is the viewer's own", async () => {
            await version(BOB, 40);
            const bob = await page(ALICE, `?member=${BOB}`);
            expect(bob).toContain("Per serving · Bob · 1 change from base");
            expect(bob).toMatch(/Bob(?:&#0?39;|&#x27;|')s · base 100 g/);
            expect(bob).toContain(">40 g</span>");
            const baseHtml = await page(ALICE, "?member=base");
            expect(baseHtml).toContain("Per serving · Base");
            expect(baseHtml).not.toContain("from base");
            expect(baseHtml).toContain(">100 g</span>");
            expect(
                await page(ALICE, `?member=${crypto.randomUUID()}`),
            ).toContain("Per serving · Alice");
        });

        test("only the owner and admins are offered Compare versions", async () => {
            const member = await page(BOB);
            expect(labelsOf(pullDown(member))).toEqual([
                "Base",
                "Bob",
                "Alice",
            ]);
            expect(member).not.toContain("/compare");
            expect(member).not.toContain("versions/align");
            expect(member).not.toContain("versions/reset");
            await makeAdmin(BOB);
            expect(labelsOf(pullDown(await page(BOB)))).toContain(
                "Compare versions",
            );
        });

        test("the cook follows the version shown, and logs the cook's portion from their own version", async () => {
            await version(BOB, 40);
            const html = await page(ALICE, `?member=${BOB}`);
            expect(html).toContain(
                `data-fd-cook-preview-url="/recipes/${recipeId}/cook/preview/${BOB}"`,
            );
            const body = cookSheetBody(html);
            expect(body.get("version")).toBe(BOB);
            body.set("servings", "4");
            const res = await post(ALICE, "cook/confirm", body);
            expect([res.status, res.location]).toEqual([
                303,
                `/recipes/${recipeId}?member=${BOB}`,
            ]);
            // 4 servings at Bob's 40 g for 2 portions: 80 g, not the base's 200 g.
            expect(await flourLeft()).toBe(420);
            // Alice has no version: her portion is the base's 50 g of flour.
            const [kcal] = await aliceMeals();
            expect(kcal).toBeCloseTo(182, 1);
        });

        test("cooking Bob's version as Alice logs her portion from her own version", async () => {
            await version(BOB, 40);
            await version(ALICE, 60);
            const body = cookSheetBody(await page(ALICE, `?member=${BOB}`));
            body.set("servings", "4");
            expect((await post(ALICE, "cook/confirm", body)).status).toBe(303);
            expect(await flourLeft()).toBe(420);
            // Alice's 60 g over 2 portions is 30 g of flour: 109.2 kcal, which
            // the api's cook logs as whole kcal.
            const [kcal] = await aliceMeals();
            expect(kcal).toBeCloseTo(109.2, 0);
        });

        test("the base is cooked when the base is shown, after a failed cook, or for a forged version", async () => {
            await version(ALICE, 60);
            await version(BOB, 40);
            const body = cookSheetBody(await page(ALICE, "?member=base"));
            expect(body.has("version")).toBe(false);
            body.set("servings", "0");
            const failed = await post(ALICE, "cook/confirm", body);
            expect(failed.status).toBe(400);
            expect(failed.html).toContain("Per serving · Base");
            const again = cookSheetBody(failed.html);
            expect(again.has("version")).toBe(false);
            again.set("servings", "4");
            const cooked = await post(ALICE, "cook/confirm", again);
            expect([cooked.status, cooked.location]).toEqual([
                303,
                `/recipes/${recipeId}?member=base`,
            ]);
            expect(await flourLeft()).toBe(300);
            // Alice and Bob are logged today by now, so the sheet starts them
            // unticked: this one is Cooked it.
            const forged = cookSheetBody(
                await page(ALICE, "?member=base"),
                "0",
            );
            forged.set("servings", "4");
            forged.set("version", crypto.randomUUID());
            expect((await post(ALICE, "cook/confirm", forged)).status).toBe(
                303,
            );
            expect(await flourLeft()).toBe(100);
        });

        test("the cook preview can be asked for one version; a name that is no member is the base", async () => {
            await version(BOB, 40);
            expect(
                (
                    await get(
                        ALICE,
                        `/recipes/${recipeId}/cook/preview/${BOB}?servings=4`,
                    )
                ).html,
            ).toContain(">80 g</span>");
            expect(
                (
                    await get(
                        ALICE,
                        `/recipes/${recipeId}/cook/preview?servings=4`,
                    )
                ).html,
            ).toContain(">200 g</span>");
            expect(
                (
                    await get(
                        ALICE,
                        `/recipes/${recipeId}/cook/preview/not-a-person?servings=4`,
                    )
                ).html,
            ).toContain(">200 g</span>");
        });
    });

    describe("the Compare versions page", () => {
        const compare = (who = ALICE, query = "") =>
            get(who, `/recipes/${recipeId}/compare${query}`);
        const ALIGN = () => `/recipes/${recipeId}/versions/align`;
        const RESET = () => `/recipes/${recipeId}/versions/reset`;

        test("lists what differs and who has a version, for the owner and admins; a member is refused on the recipe page", async () => {
            await version(BOB, 40);
            const res = await compare();
            expect(res.status).toBe(200);
            expect(res.html).toContain(">Compare versions</h1>");
            expect(res.html).toContain("Base 100 g · Bob 40 g");
            expect(res.html).toContain("1 change");
            expect(res.html).toContain("No version yet");
            const member = await compare(BOB);
            expect(member.status).toBe(403);
            expect(member.html).toContain("fd-recipe-detail");
            expect(member.html).toContain('role="alert"');
            expect(member.html).not.toContain("Compare versions</h1>");
            expect(member.html).not.toContain("versions/align");
            await makeAdmin(BOB);
            expect((await compare(BOB)).status).toBe(200);
        });

        test("an unknown recipe, or an id that is not one, is a 404", async () => {
            expect(
                (await get(ALICE, `/recipes/${crypto.randomUUID()}/compare`))
                    .status,
            ).toBe(404);
            expect(
                (await get(ALICE, "/recipes/not-a-recipe/compare")).status,
            ).toBe(404);
        });

        test("Use posts what align wants and comes back to the page; without back=compare it lands on the recipe", async () => {
            await version(BOB, 40);
            const fields = formFields((await compare()).html, ALIGN());
            expect(fields.get("user_id")).toBe(BOB);
            expect(fields.get("ingredient_id")).toBe(line);
            expect(fields.get("back")).toBe("compare");
            const res = await req(ALICE, "POST", ALIGN(), fields);
            expect([res.status, res.location, res.toast]).toEqual([
                303,
                `/recipes/${recipeId}/compare?make=${BOB}`,
                null,
            ]);
            expect(await base()).toEqual([{ amount: 40, unit: "g" }]);
            await version(BOB, 30);
            const plain = formFields((await compare()).html, ALIGN());
            plain.delete("back");
            const landed = await req(ALICE, "POST", ALIGN(), plain);
            expect([landed.status, landed.location]).toEqual([
                303,
                `/recipes/${recipeId}`,
            ]);
        });

        test("a stale Use is refused in place on the compare page", async () => {
            await version(BOB, 40);
            const fields = formFields((await compare()).html, ALIGN());
            expect((await req(ALICE, "POST", ALIGN(), fields)).status).toBe(
                303,
            );
            const used = await req(ALICE, "POST", ALIGN(), fields);
            expect(used.status).toBe(400);
            expect(used.html).toContain(">Compare versions</h1>");
            expect(used.html).toContain('role="alert"');
            expect(used.html).not.toContain("data-sheet-open-on-load");
            await version(BOB, 45);
            const changed = await req(ALICE, "POST", ALIGN(), fields);
            expect(changed.status).toBe(400);
            expect(changed.html).toContain("Their change changed; look again.");
        });

        test("?make reopens a person's sheet only while they have changes to use", async () => {
            await version(BOB, 40);
            expect((await compare(ALICE, `?make=${BOB}`)).html).toContain(
                "data-sheet-open-on-load",
            );
            expect((await compare(ALICE, `?make=${ALICE}`)).html).not.toContain(
                "data-sheet-open-on-load",
            );
            expect((await compare()).html).not.toContain(
                "data-sheet-open-on-load",
            );
        });

        test("Delete posts the rows it showed and comes back; stale, it is refused in place", async () => {
            await version(BOB, 40);
            const fields = formFields((await compare()).html, RESET());
            expect(fields.get("user_id")).toBe(BOB);
            expect(fields.get("confirm")).toBe("1");
            expect(fields.get("back")).toBe("compare");
            expect(fields.getAll("row_keys")).toHaveLength(1);
            await version(BOB, 45);
            const stale = await req(ALICE, "POST", RESET(), fields);
            expect(stale.status).toBe(400);
            expect(stale.html).toContain(">Compare versions</h1>");
            expect(stale.html).toContain("Their version changed; look again.");
            expect(await overrides()).toHaveLength(1);
            const fresh = formFields((await compare()).html, RESET());
            const res = await req(ALICE, "POST", RESET(), fresh);
            expect([res.status, res.location]).toEqual([
                303,
                `/recipes/${recipeId}/compare`,
            ]);
            expect(await overrides()).toEqual([]);
            await version(BOB, 40);
            const plain = formFields((await compare()).html, RESET());
            plain.delete("back");
            const landed = await req(ALICE, "POST", RESET(), plain);
            expect([landed.status, landed.location]).toEqual([
                303,
                `/recipes/${recipeId}`,
            ]);
        });

        test("a member's forged align and reset change nothing, back=compare or not", async () => {
            await version(ALICE, 60);
            expect(
                (
                    await post(BOB, "versions/align", {
                        user_id: ALICE,
                        ingredient_id: line,
                        row_key: "x",
                    })
                ).status,
            ).toBe(403);
            expect(
                (
                    await post(BOB, "versions/reset", {
                        user_id: ALICE,
                        confirm: "1",
                    })
                ).status,
            ).toBe(403);
            expect(
                (
                    await post(BOB, "versions/reset", {
                        user_id: ALICE,
                        confirm: "1",
                        back: "compare",
                    })
                ).status,
            ).toBe(403);
            expect(await overrides()).toHaveLength(1);
            expect(await base()).toEqual([{ amount: 100, unit: "g" }]);
        });
    });
});
