// Settings › Saved › Possible duplicates through the web in front of the real
// api: the list, the compare page and where each form goes back to. The
// merge's ledger, Keep separate's dismissal, a keep outside the pair and an
// empty merge are in real-api-kitchen.db.test.ts.
import { beforeEach, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import { seedFood, seedHousehold } from "../support/fixtures.js";
import { useRealApi } from "../support/web-db.js";
import { noticeHref } from "../../src/web/components/notices.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

const LIST = "/settings/saved/duplicates";
const MERGE = "/settings/household/possible-duplicates/merge";
const KEEP = "/settings/household/possible-duplicates/keep-separate";

type Food = { id: string; calories: number; proteinG: number };

describeDb(
    realApiAvailable,
    "Settings › Saved › Possible duplicates",
    (getCtx) => {
        const web = useRealApi(getCtx);
        let ALICE: string;
        let householdId: string;

        beforeEach(async () => {
            const { sql, truncateAll } = getCtx();
            await truncateAll();
            ({ userId: ALICE, householdId } = await seedHousehold(sql));
        });

        async function get(path: string) {
            return app.request(`http://x${path}`, {
                headers: { cookie: await web.cookieOf(ALICE) },
            });
        }

        async function post(
            path: string,
            fields: Record<string, string> | URLSearchParams,
        ) {
            return app.request(`http://x${path}`, {
                method: "POST",
                headers: {
                    cookie: await web.cookieOf(ALICE),
                    "content-type": "application/x-www-form-urlencoded",
                },
                body: new URLSearchParams(fields).toString(),
            });
        }

        async function food(
            name: string,
            calories: number,
            proteinG: number,
            allergens: string[],
        ) {
            const { sql } = getCtx();
            const id = await seedFood(sql, householdId, { name });
            await sql`
            update public.foods set calories = ${calories}, protein_g = ${proteinG},
                allergens = ${sql.array(allergens, "text")}
            where id = ${id}::uuid
        `;
            return { id, calories, proteinG };
        }

        /** Eggs and Large Eggs: the api suggests them as one food. */
        async function seedPair(): Promise<{ egg: Food; eggs: Food }> {
            const egg = await food("Eggs", 100, 11, ["egg"]);
            const eggs = await food("Large Eggs", 140, 12, ["egg", "milk"]);
            return { egg, eggs };
        }

        async function storedFood(id: string) {
            const [row] = await getCtx().sql`
            select calories::float8 as calories, protein_g::float8 as protein_g,
                archived_at
            from public.foods where id = ${id}::uuid
        `;
            return row;
        }

        const liveFoodIds = async () =>
            (
                await getCtx()
                    .sql`select id::text as id from public.foods where archived_at is null order by id`
            ).map((r: { id: string }) => r.id);

        test("the list shows each pair with a ⋯: Compare and merge, Keep apart", async () => {
            const { egg, eggs } = await seedPair();
            const res = await get(LIST);
            expect(res.status).toBe(200);
            const html = await res.text();
            // The pair is ordered by id: the lower one is the subject.
            const [lo, hi] = [egg.id, eggs.id].sort() as [string, string];
            expect(html).toContain(`id="dup-${lo}-${hi}"`);
            expect(html).toContain('data-fd-menu data-anchor="more"');
            expect(html).toContain("Compare and merge");
            expect(html).toContain("Keep apart");
            expect(html).not.toContain("Merge into");
            expect(html).toContain(`href="${LIST}/${lo}/${hi}"`);
            expect(html).toContain(`action="${KEEP}"`);
            expect(html).toContain(
                `<input type="hidden" name="back" value="${LIST}">`,
            );
        });

        test("the compare page answers 200 for a current pair in either order and 404 otherwise", async () => {
            const { egg, eggs } = await seedPair();
            const ok = await get(`${LIST}/${egg.id}/${eggs.id}`);
            expect(ok.status).toBe(200);
            const html = await ok.text();
            expect(html).toContain("fd-dup-compare");
            expect(html).toContain("Keep apart");
            expect(html).toContain('name="keep_id"');
            expect((await get(`${LIST}/${eggs.id}/${egg.id}`)).status).toBe(
                200,
            );
            const solo = await seedFood(getCtx().sql, householdId, {
                name: "Milk",
            });
            expect((await get(`${LIST}/${egg.id}/${solo}`)).status).toBe(404);
            expect(
                (await get(`${LIST}/${egg.id}/${crypto.randomUUID()}`)).status,
            ).toBe(404);
        });

        for (const keepName of ["egg", "eggs"] as const) {
            test(`keeping ${keepName} on the compare page posts and keeps its own values`, async () => {
                const pair = await seedPair();
                const keep = pair[keepName];
                const drop = keepName === "egg" ? pair.eggs : pair.egg;
                const html = await (
                    await get(`${LIST}/${pair.egg.id}/${pair.eggs.id}`)
                ).text();
                // What a browser posts from the merge form: its hidden inputs and
                // its checked radios, with the person's Keep choice made.
                const formHtml = html.slice(
                    html.indexOf('<form method="post"'),
                    html.indexOf("</form>"),
                );
                const body = new URLSearchParams();
                for (const tag of formHtml.match(/<input\b[^>]*>/g) ?? []) {
                    const attr = (name: string) =>
                        new RegExp(`\\s${name}="([^"]*)"`).exec(tag)?.[1];
                    const type = attr("type");
                    const name = attr("name");
                    const value = attr("value");
                    if (name == null || value == null) continue;
                    if (name === "keep_id") {
                        if (value === keep.id) body.set(name, value);
                    } else if (
                        type === "hidden" ||
                        (type === "radio" && / checked\b/.test(tag))
                    ) {
                        body.set(name, value);
                    }
                }
                expect(body.get("keep_id")).toBe(keep.id);
                // Nothing is pre-checked, so nothing carries the dropped food's figure.
                expect(
                    [...body.keys()].filter((k) => k.startsWith("pick_")),
                ).toEqual([]);
                const merged = await post(MERGE, body);
                expect(merged.status).toBe(303);
                const after = await storedFood(keep.id);
                expect(after.calories).toBe(keep.calories);
                expect(after.protein_g).toBe(keep.proteinG);
                expect(drop.calories).not.toBe(keep.calories);
                expect((await storedFood(drop.id)).archived_at).not.toBeNull();
            });
        }

        test("a refused merge re-renders the list with the error and writes nothing", async () => {
            const { egg, eggs } = await seedPair();
            const before = await liveFoodIds();
            const res = await post(MERGE, {
                food_a: egg.id,
                food_b: eggs.id,
                keep_id: egg.id,
                pick_calories: crypto.randomUUID(),
            });
            expect(res.status).toBe(400);
            const html = await res.text();
            expect(html).toContain("fd-dups-page");
            expect(html).toContain("Invalid field pick.");
            expect(html).not.toContain("data-modal-open-on-load");
            expect(await liveFoodIds()).toEqual(before);
        });

        test("a refused merge from the compare page re-renders it with the chosen picks", async () => {
            const { egg, eggs } = await seedPair();
            const res = await post(MERGE, {
                food_a: egg.id,
                food_b: eggs.id,
                keep_id: egg.id,
                pick_calories: crypto.randomUUID(),
                pick_protein_g: eggs.id,
                back: LIST,
                view: "compare",
            });
            expect(res.status).toBe(400);
            const html = await res.text();
            expect(html).toContain("fd-dup-compare");
            expect(html).toContain("Invalid field pick.");
            expect(html).toMatch(
                new RegExp(`name="pick_protein_g" value="${eggs.id}" checked`),
            );
            expect(html).toMatch(
                new RegExp(`name="keep_id" value="${egg.id}" checked`),
            );
        });

        test("a merge goes back to the list whatever back it carries: the pair is gone", async () => {
            for (const back of [
                undefined,
                LIST,
                "compare",
                "https://evil.example",
                "//evil.example",
                "/settings/account",
                `${LIST}/not-a-uuid/also-not`,
                `${LIST}/${crypto.randomUUID()}/${crypto.randomUUID()}/x`,
            ]) {
                await getCtx().sql`delete from public.foods`;
                const { egg, eggs } = await seedPair();
                const fields: Record<string, string> = {
                    food_a: egg.id,
                    food_b: eggs.id,
                    keep_id: eggs.id,
                };
                if (back)
                    fields.back =
                        back === "compare"
                            ? `${LIST}/${egg.id}/${eggs.id}`
                            : back;
                const merged = await post(MERGE, fields);
                // 303, never 308: the browser must not repost to the list.
                expect(merged.status, back).toBe(303);
                expect(merged.headers.get("location"), back).toBe(LIST);
            }
        });

        test("Keep apart goes back to the list whatever back it carries", async () => {
            for (const back of [
                undefined,
                "compare",
                "https://evil.example",
                "//evil.example",
                "/settings/account",
                `${LIST}/not-a-uuid/also-not`,
            ]) {
                await getCtx().sql`delete from public.notice_dismissals`;
                await getCtx().sql`delete from public.foods`;
                const { egg, eggs } = await seedPair();
                const [lo, hi] = [egg.id, eggs.id].sort() as [string, string];
                const fields: Record<string, string> = {
                    subject_id: lo,
                    related_id: hi,
                };
                if (back)
                    fields.back =
                        back === "compare" ? `${LIST}/${lo}/${hi}` : back;
                const kept = await post(KEEP, fields);
                expect(kept.status, back).toBe(303);
                expect(kept.headers.get("location"), back).toBe(LIST);
            }
        });

        test("a refused Keep apart re-renders the list with the error", async () => {
            const { egg } = await seedPair();
            const res = await post(KEEP, {
                subject_id: egg.id,
                related_id: egg.id,
            });
            expect(res.status).toBe(400);
            expect(await res.text()).toContain("fd-dups-page");
        });

        test("the old Household path answers 301 to the new page, query kept", async () => {
            const res = await get("/settings/household/possible-duplicates");
            expect(res.status).toBe(301);
            expect(res.headers.get("location")).toBe(LIST);
            const withQuery = await get(
                "/settings/household/possible-duplicates?x=1",
            );
            expect(withQuery.status).toBe(301);
            expect(withQuery.headers.get("location")).toBe(`${LIST}?x=1`);
        });

        test("Household no longer shows Possible duplicates or its merge sheet", async () => {
            await seedPair();
            const household = await get("/settings/household");
            expect(household.status).toBe(200);
            const html = await household.text();
            expect(html).not.toContain("Possible duplicates");
            expect(html).not.toContain("dup-merge");
        });

        test("the pair's notice links to its row on the list, and that row exists", async () => {
            const { egg, eggs } = await seedPair();
            const view = await web.as(
                ALICE,
                "GET",
                "/api/v1/views/app-pages/shell",
            );
            const notice = view.page.notices.find(
                (n: { code: string }) => n.code === "food.possible_duplicate",
            );
            expect(notice).toBeDefined();
            const href = noticeHref(notice, {} as never)!;
            expect(href).toStartWith(`${LIST}#dup-`);
            const [path, anchor] = href.split("#");
            const res = await get(path!);
            expect(res.status).toBe(200);
            expect(await res.text()).toContain(`id="${anchor}"`);
            const [lo, hi] = [egg.id, eggs.id].sort() as [string, string];
            expect(anchor).toBe(`dup-${lo}-${hi}`);
        });
    },
);
