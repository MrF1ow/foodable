// Kitchen › Fridge and Kitchen › Groceries forms through the web in front of
// the real api, on a test database: the parts real-api-kitchen.db.test.ts
// does not walk (the usuals in the Add sheet, put-away with its own places and
// dates, the store filter, where an add lands and how much it adds).
import { beforeEach, describe, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import { seedFood, seedHousehold } from "../support/fixtures.js";
import { ledgerMismatches } from "../support/ledger.js";
import { shiftDate, utcToday } from "../support/plans.js";
import { useRealApi } from "../support/web-db.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

type Store = {
    id: string;
    sections: { id: string; name: string; is_other?: boolean }[];
};

describeDb(realApiAvailable, "kitchen routes", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let householdId: string;
    let store: Store;
    let other: Store;
    let fridge: { id: string };
    let pantry: { id: string };
    let lineA: string;
    let lineB: string;

    const as = (method: string, path: string, body?: unknown) =>
        web.as(ALICE, method, path, body);

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql));
        store = await as("POST", "/api/v1/kitchen/stores", { name: "Main" });
        other = await as("POST", "/api/v1/kitchen/stores", { name: "Market" });
        fridge = await as("POST", "/api/v1/kitchen/fridge-locations", {
            name: "Fridge",
        });
        pantry = await as("POST", "/api/v1/kitchen/fridge-locations", {
            name: "Pantry",
        });
        lineA = (await addLine("Oats", 1, "bag", store.id)).id;
        lineB = (await addLine("Oil", 1, "bottle", store.id)).id;
        // Both ticked in the shop, ready to put away.
        await sql`update public.grocery_lines set checked = true`;
    });

    async function addLine(
        name: string,
        amount: number,
        unit: string,
        storeId: string,
    ) {
        const foodId = await seedFood(getCtx().sql, householdId, { name });
        return as("POST", "/api/v1/kitchen/grocery-lines", {
            kind: "food",
            food_id: foodId,
            amount,
            unit,
            store_id: storeId,
        }) as Promise<{ id: string; food_id: string }>;
    }

    async function lines() {
        const rows: any[] = await getCtx().sql`
            select id::text as id, store_id::text as store_id, section_id::text as section_id,
                food_id::text as food_id, display_name, amount::float8 as amount, unit, note
            from public.grocery_lines where household_id = ${householdId}
            order by created_at, id
        `;
        return rows;
    }

    async function items() {
        const rows: any[] = await getCtx().sql`
            select id::text as id, location_id::text as location_id, food_id::text as food_id,
                kind, display_name, amount::float8 as amount, unit, expires_on::text as expires_on
            from public.fridge_items where household_id = ${householdId}
            order by created_at, id
        `;
        return rows;
    }

    async function get(path: string) {
        const res = await app.request(`http://x${path}`, {
            headers: { cookie: await web.cookieOf(ALICE) },
        });
        expect(res.status).toBe(200);
        return res.text();
    }

    async function post(
        path: string,
        fields: Record<string, string | string[]>,
    ) {
        const body = new URLSearchParams();
        for (const [name, value] of Object.entries(fields)) {
            for (const v of Array.isArray(value) ? value : [value])
                body.append(name, v);
        }
        return app.request(`http://x${path}`, {
            method: "POST",
            headers: {
                cookie: await web.cookieOf(ALICE),
                "content-type": "application/x-www-form-urlencoded",
            },
            body: body.toString(),
        });
    }

    /** A food made a usual (`usual_added_at` set), with what else is given. */
    async function usual(
        name: string,
        fields: Record<string, unknown> = {},
        kind: "food" | "supply" = "food",
    ): Promise<string> {
        const { sql } = getCtx();
        const id = await seedFood(sql, householdId, { name, kind });
        await sql`
            update public.foods set ${sql({ usual_added_at: new Date().toISOString(), ...fields })}
            where id = ${id}::uuid
        `;
        return id;
    }

    describe("Kitchen › Fridge", () => {
        test("GET /kitchen/fridge serves the kitchen page", async () => {
            const html = await get("/kitchen/fridge");
            expect(html).toContain("fd-kitchen-fridge-page");
            expect(html).not.toContain("fridge-add-location");
        });

        test("the Add sheet offers the household's usuals with their usual amount", async () => {
            const eggs = await usual("Eggs", {
                usual_amount: 12,
                usual_unit: "each",
            });
            const html = await get("/kitchen/fridge");
            const row = html.match(
                /<li [^>]*data-fd-fridge-usual="eggs"[\s\S]*?<\/li>/,
            )?.[0];
            expect(row).toContain(
                '<span class="fd-item-row__subtitle">12</span>',
            );
            expect(row).toContain(`name="food_id" value="${eggs}"`);
            expect(row).toContain('name="qty_amount" value="12"');
            expect(row).toContain('name="qty_unit" value="each"');
        });

        test("a supply usual in the Add sheet posts the fields the add route accepts and lands in the fridge", async () => {
            const towels = await usual("Paper towels", {}, "supply");
            const html = await get("/kitchen/fridge");
            const row = html.match(
                /<li [^>]*data-fd-fridge-usual="paper towels"[\s\S]*?<\/li>/,
            )?.[0];
            expect(row).toBeDefined();
            const fields: Record<string, string> = {};
            for (const m of row!.matchAll(
                /<input type="hidden" name="([^"]+)" value="([^"]*)"/g,
            )) {
                fields[m[1]!] = m[2]!;
            }
            expect(fields.kind).toBe("supply");
            const res = await post("/kitchen/fridge/items", fields);
            expect(res.status).toBe(303);
            const added = (await items()).find((i) => i.food_id === towels);
            expect(added?.kind).toBe("supply");
            expect([added?.amount, added?.unit]).toEqual([1, "each"]);
            expect(await ledgerMismatches(getCtx().sql, householdId)).toEqual(
                [],
            );
        });

        test("an unknown item query opens no sheet, and a blank add reopens the Add sheet", async () => {
            const unknown = await get("/kitchen/fridge?item=does-not-exist");
            expect(unknown).not.toContain("data-sheet-open-on-load");
            const blank = await post("/kitchen/fridge/items", {
                kind: "food",
                location_id: fridge.id,
                food_name: "  ",
                qty_amount: "1",
                qty_unit: "each",
            });
            expect(blank.status).toBe(400);
            const html = await blank.text();
            expect(html).toContain('id="fd-fridge-add"');
            expect(html).toContain("data-sheet-open-on-load");
            expect(await items()).toEqual([]);
        });

        test("eating a negative amount is a 400 and leaves the stock", async () => {
            const rice = await seedFood(getCtx().sql, householdId, {
                name: "Rice",
            });
            const added = await as("POST", "/api/v1/kitchen/fridge-items", {
                kind: "food",
                food_id: rice,
                amount: 100,
                unit: "g",
                location_id: fridge.id,
            });
            const itemId = (added.item?.id ?? added.id) as string;
            const res = await post(`/kitchen/fridge/items/${itemId}/eat`, {
                qty_amount: "-50",
                return_to: "/kitchen/fridge",
            });
            expect(res.status).toBe(400);
            expect((await items()).find((i) => i.id === itemId)?.amount).toBe(
                100,
            );
            const [{ n }] = await getCtx().sql`
                select count(*)::int as n from public.stock_movements where reason = 'eat'
            `;
            expect(n).toBe(0);
            const [{ meals }] = await getCtx().sql`
                select count(*)::int as meals from public.meals
            `;
            expect(meals).toBe(0);
        });
    });

    describe("Kitchen › Groceries", () => {
        test("GET /kitchen/groceries serves the groceries page", async () => {
            const html = await get("/kitchen/groceries");
            expect(html).toContain("fd-kitchen-groceries-page");
            expect(html).not.toContain("grocery-store panel");
        });

        test("the share sheet is on Groceries only while mcp-share-links is on, and no tab-row ⋯ offers it", async () => {
            const off = await get("/kitchen/groceries");
            expect(off).toContain("fd-kitchen-groceries-page");
            expect(off).not.toContain("fd-grocery-share-sheet");
            await web.flag(ALICE, "mcp-share-links", true);
            const on = await get("/kitchen/groceries");
            // The ⋯ that held Share list is gone; the sheet stays for a follow-up.
            expect(on).not.toContain("Share list");
            expect(on).not.toContain('aria-label="Groceries options"');
            expect(on).toContain('action="/kitchen/groceries/share"');
        });

        test("put-away writes each checked line to its own place and date", async () => {
            const a = shiftDate(utcToday(), 10);
            const b = shiftDate(utcToday(), 20);
            const res = await post("/kitchen/groceries/put-away", {
                line_ids: `${lineA},${lineB}`,
                [`location_id_${lineA}`]: fridge.id,
                [`location_id_${lineB}`]: pantry.id,
                [`expires_on_${lineA}`]: a,
                [`expires_on_${lineB}`]: b,
                return_to: "/kitchen/groceries",
            });
            expect(res.status).toBe(303);
            const stocked = await items();
            expect(stocked).toHaveLength(2);
            const oats = stocked.find((r) => r.display_name === "Oats");
            const oil = stocked.find((r) => r.display_name === "Oil");
            expect([oats?.location_id, oats?.expires_on]).toEqual([
                fridge.id,
                a,
            ]);
            expect([oil?.location_id, oil?.expires_on]).toEqual([pantry.id, b]);
            expect(await lines()).toEqual([]);
            const [{ n }] = await getCtx().sql`
                select count(*)::int as n from public.stock_movements where reason = 'purchase'
            `;
            expect(n).toBe(2);
            expect(await ledgerMismatches(getCtx().sql, householdId)).toEqual(
                [],
            );
        });

        test("put-away with a line that is not one is a 400 that keeps the draft and moves nothing", async () => {
            const day = shiftDate(utcToday(), 10);
            const res = await post("/kitchen/groceries/put-away", {
                line_ids: `${lineA},${crypto.randomUUID()}`,
                [`location_id_${lineA}`]: fridge.id,
                [`expires_on_${lineA}`]: day,
                return_to: "/kitchen/groceries?put-away=1",
            });
            expect(res.status).toBe(400);
            const html = await res.text();
            expect(html).toContain('id="fd-grocery-put-away"');
            expect(html).toContain(`value="${day}"`);
            expect(await lines()).toHaveLength(2);
            expect(await items()).toEqual([]);
        });

        test("ticking a line stamps its usual's last restocked day", async () => {
            await getCtx()
                .sql`update public.grocery_lines set checked = false where id = ${lineA}::uuid`;
            const oats = (await lines()).find((l) => l.id === lineA)!.food_id;
            const res = await post(`/kitchen/groceries/lines/${lineA}/check`, {
                checked: "1",
            });
            expect(res.status).toBe(303);
            const [row] = await getCtx().sql`
                select last_restocked_on::text as day from public.foods where id = ${oats}::uuid
            `;
            expect(row.day).toBe(utcToday());
        });

        test("ticking honours return_to on the list", async () => {
            const res = await post(`/kitchen/groceries/lines/${lineA}/check`, {
                checked: "1",
                return_to: "/kitchen/groceries?store=ignored",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toContain("/kitchen/groceries");
        });

        test("two store params show only those stores and keep them for the actions", async () => {
            await addLine("Plums", 2, "each", other.id);
            const third = await as("POST", "/api/v1/kitchen/stores", {
                name: "Corner",
            });
            await addLine("Figs", 2, "each", third.id);
            const mine = await get(`/kitchen/groceries?store=${store.id}`);
            expect(mine).toContain("Oats");
            expect(mine).not.toContain("Plums");
            expect(mine).toContain(
                `name="return_to" value="/kitchen/groceries?store=${store.id}"`,
            );
            const both = await get(
                `/kitchen/groceries?store=${store.id}&store=${other.id}`,
            );
            expect(both).toContain("Oats");
            expect(both).toContain("Plums");
            expect(both).not.toContain("Figs");
            expect(both).toContain(
                `value="/kitchen/groceries?store=${store.id}&amp;store=${other.id}"`,
            );
            // A store that is not the household's is not a filter.
            const unknown = await get("/kitchen/groceries?store=nope");
            expect(unknown).toContain("Oats");
            expect(unknown).toContain("Plums");
        });

        test("an edit with a blank note removes it, and a store move lands in a section of that store", async () => {
            await post(`/kitchen/groceries/lines/${lineA}/edit`, {
                note: "tasty",
            });
            expect((await lines()).find((r) => r.id === lineA)?.note).toBe(
                "tasty",
            );
            const res = await post(`/kitchen/groceries/lines/${lineA}/edit`, {
                note: "",
                store_id: other.id,
                return_to: `/kitchen/groceries?line=${lineA}`,
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe(
                `/kitchen/groceries?line=${lineA}`,
            );
            const moved = (await lines()).find((r) => r.id === lineA)!;
            expect(moved.note).toBeNull();
            expect(moved.store_id).toBe(other.id);
            expect(other.sections.map((s) => s.id)).toContain(moved.section_id);
        });

        test("an edit into a section of the store, by id", async () => {
            const current = (await lines()).find(
                (r) => r.id === lineA,
            )!.section_id;
            const target = store.sections.find((s) => s.id !== current)!;
            const res = await post(`/kitchen/groceries/lines/${lineA}/edit`, {
                section: target.id,
            });
            expect(res.status).toBe(303);
            expect(
                (await lines()).find((r) => r.id === lineA)?.section_id,
            ).toBe(target.id);
        });

        test("an add with no store lands in the usual's own store, and an explicit store beats it", async () => {
            const bean = (id: string) => ({
                kind: "food",
                food_id: id,
                qty_amount: "1",
                qty_unit: "bag",
                return_to: "/kitchen/groceries",
            });
            const coffee = await usual("Coffee", { usual_store_id: other.id });
            expect(
                (await post("/kitchen/groceries/lines", bean(coffee))).status,
            ).toBe(303);
            expect(
                (await lines()).find((r) => r.food_id === coffee)?.store_id,
            ).toBe(other.id);

            // Posting the filtered store (the one-store filter) is a choice: it wins.
            const tea = await usual("Tea", { usual_store_id: other.id });
            const chosen = await post("/kitchen/groceries/lines", {
                ...bean(tea),
                store_id: store.id,
            });
            expect(chosen.status).toBe(303);
            expect(
                (await lines()).find((r) => r.food_id === tea)?.store_id,
            ).toBe(store.id);

            // A food with no store of its own goes to the household's first store.
            const rice = await seedFood(getCtx().sql, householdId, {
                name: "Rice",
            });
            expect(
                (await post("/kitchen/groceries/lines", bean(rice))).status,
            ).toBe(303);
            expect(
                (await lines()).find((r) => r.food_id === rice)?.store_id,
            ).toBe(store.id);
        });

        test("an add of a usual with a blank amount uses the usual's amount", async () => {
            const flour = await usual("Flour", {
                usual_amount: 2.5,
                usual_unit: "kg",
            });
            const res = await post("/kitchen/groceries/lines", {
                kind: "food",
                food_id: flour,
                qty_amount: "",
                qty_unit: "",
                return_to: "/kitchen/groceries",
            });
            expect(res.status).toBe(303);
            const added = (await lines()).find((r) => r.food_id === flour);
            expect([added?.amount, added?.unit]).toEqual([2.5, "kg"]);
        });

        test("a blank amount with the by-hand form's hidden each uses the usual's amount, by name and by id", async () => {
            const flour = await usual("Flour", {
                usual_amount: 2.5,
                usual_unit: "kg",
            });
            const byName = await post("/kitchen/groceries/lines", {
                kind: "food",
                food_name: "Flour",
                qty_amount: "",
                qty_unit: "each",
                return_to: "/kitchen/groceries",
            });
            expect(byName.status).toBe(303);
            let added = (await lines()).find((r) => r.food_id === flour);
            expect([added?.amount, added?.unit]).toEqual([2.5, "kg"]);
            await getCtx()
                .sql`delete from public.grocery_lines where food_id = ${flour}::uuid`;
            const byId = await post("/kitchen/groceries/lines", {
                kind: "food",
                food_id: flour,
                qty_amount: "",
                qty_unit: "each",
                return_to: "/kitchen/groceries",
            });
            expect(byId.status).toBe(303);
            added = (await lines()).find((r) => r.food_id === flour);
            expect([added?.amount, added?.unit]).toEqual([2.5, "kg"]);
        });

        test("a blank amount with no usual amount keeps one each, by name and by id", async () => {
            const salt = await seedFood(getCtx().sql, householdId, {
                name: "Salt",
            });
            const byName = await post("/kitchen/groceries/lines", {
                kind: "food",
                food_name: "Pepper",
                qty_amount: "",
                qty_unit: "each",
                return_to: "/kitchen/groceries",
            });
            expect(byName.status).toBe(303);
            const byId = await post("/kitchen/groceries/lines", {
                kind: "food",
                food_id: salt,
                qty_amount: "",
                qty_unit: "each",
                return_to: "/kitchen/groceries",
            });
            expect(byId.status).toBe(303);
            const all = await lines();
            const pepper = all.find((r) => r.display_name === "Pepper");
            const saltLine = all.find((r) => r.food_id === salt);
            expect([pepper?.amount, pepper?.unit]).toEqual([1, "each"]);
            expect([saltLine?.amount, saltLine?.unit]).toEqual([1, "each"]);
        });

        test("an add by hand with a section of no store files it under a store, not an error", async () => {
            const res = await post("/kitchen/groceries/lines", {
                kind: "food",
                food_name: "Pears",
                qty_amount: "3",
                qty_unit: "each",
                section_id: "a-section-of-no-store",
                return_to: "/kitchen/groceries",
            });
            expect(res.status).toBe(303);
            expect(
                (await lines()).some((r) => r.display_name === "Pears"),
            ).toBe(true);
        });

        test("an edit of a line that is gone is a plain 303", async () => {
            const res = await post("/kitchen/groceries/lines/not-a-line/edit", {
                qty_amount: "2",
            });
            expect(res.status).toBe(303);
            expect(await lines()).toHaveLength(2);
        });

        test("an add lands on the page it was posted from, store filter included", async () => {
            const rice = await seedFood(getCtx().sql, householdId, {
                name: "Rice",
            });
            const filtered = `/kitchen/groceries?store=${store.id}`;
            const res = await post("/kitchen/groceries/lines", {
                kind: "food",
                food_id: rice,
                store_id: store.id,
                qty_amount: "1",
                qty_unit: "bag",
                return_to: filtered,
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe(filtered);
            // No return_to: the whole list.
            const beans = await seedFood(getCtx().sql, householdId, {
                name: "Beans",
            });
            const plain = await post("/kitchen/groceries/lines", {
                kind: "food",
                food_id: beans,
                qty_amount: "1",
                qty_unit: "can",
            });
            expect(plain.headers.get("location")).toBe("/kitchen/groceries");
        });

        test("a delete removes one line and lands where it was told; a repeat is the same answer", async () => {
            const res = await post(`/kitchen/groceries/lines/${lineA}/delete`, {
                return_to: "/kitchen/groceries?store=x",
            });
            expect(res.status).toBe(303);
            expect(res.headers.get("location")).toBe(
                "/kitchen/groceries?store=x",
            );
            expect((await lines()).map((r) => r.id)).toEqual([lineB]);
            const again = await post(
                `/kitchen/groceries/lines/${lineA}/delete`,
                {},
            );
            expect(again.status).toBe(303);
        });
    });
});
