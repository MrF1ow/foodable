// Settings › Stores' pages through the web in front of the real api, on a test
// database: what the list and a store's page show, the states a URL opens,
// the delete confirms that a changed list refuses, and the no-toast saves.
// The writes themselves are in real-api-kitchen.db.test.ts (Settings › Stores).
import { beforeEach, describe, expect, test } from "bun:test";
import { describeDb, realApiAvailable } from "../support/db.js";
import {
    seedFood,
    seedGroceryLine,
    seedHousehold,
    seedMember,
} from "../support/fixtures.js";
import { useRealApi } from "../support/web-db.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

const STORES = "/settings/household/stores";
const FORM = "application/x-www-form-urlencoded";

type Store = { id: string; sections: { id: string; is_other: boolean }[] };

describeDb(realApiAvailable, "Settings › Stores pages", (getCtx) => {
    const web = useRealApi(getCtx);
    let ALICE: string;
    let BOB: string;
    let householdId: string;

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: ALICE, householdId } = await seedHousehold(sql));
        BOB = await seedMember(sql, householdId, { displayName: "Bob" });
    });

    async function get(path: string, as = ALICE) {
        const res = await app.request(`http://x${path}`, {
            headers: { cookie: await web.cookieOf(as) },
        });
        return { status: res.status, html: await res.text() };
    }
    async function post(path: string, as: string, body = "") {
        return app.request(`http://x${STORES}${path}`, {
            method: "POST",
            headers: { cookie: await web.cookieOf(as), "content-type": FORM },
            body,
        });
    }
    async function seed(): Promise<{ costco: Store; trader: Store }> {
        const costco = await web.as(ALICE, "POST", "/api/v1/kitchen/stores", {
            name: "Costco",
        });
        const trader = await web.as(ALICE, "POST", "/api/v1/kitchen/stores", {
            name: "Trader Joe's",
        });
        return { costco, trader };
    }
    async function addLines(store: Store, names: string[]) {
        const other = store.sections.find((s) => s.is_other)!;
        for (const name of names) {
            const foodId = await seedFood(getCtx().sql, householdId, { name });
            await seedGroceryLine(getCtx().sql, {
                householdId,
                storeId: store.id,
                sectionId: other.id,
                foodId,
                displayName: name,
                amount: 1,
                unit: "each",
            });
        }
    }
    async function storeNames(): Promise<string[]> {
        const rows: { name: string }[] = await getCtx().sql`
            select name from public.grocery_stores
            where household_id = ${householdId} order by name
        `;
        return rows.map((r) => r.name);
    }
    async function defaultStore(): Promise<string | null> {
        const [row] = await getCtx().sql`
            select household_preferences ->> 'grocery.default_store_id' as id
            from public.households where id = ${householdId}
        `;
        return row.id ?? null;
    }

    test("the list shows sections, lines on the list and the default store", async () => {
        const { costco, trader } = await seed();
        await addLines(costco, ["Oats", "Rice"]);
        await addLines(trader, ["Beans"]);
        expect(
            (await post("/preferences", ALICE, `default_store_id=${costco.id}`))
                .status,
        ).toBe(303);
        const { html } = await get(STORES);
        expect(html).toContain(`${costco.sections.length} sections`);
        expect(html).toContain("2 on the list");
        expect(html).toContain("1 on the list");
        expect(html).toContain(
            `href="/settings/household/stores/${costco.id}"`,
        );
        expect(html).toContain('class="fd-item-row__value">Costco</span>');
    });

    test("a plain confirm quoting 0 lines refuses once lines arrive", async () => {
        const { costco } = await seed();
        await addLines(costco, ["Oats"]);
        const res = await post(`/${costco.id}/delete`, ALICE, "lines=0");
        expect(res.status).toBe(400);
        expect(await res.text()).toContain("now has 1 line on the list, not 0");
        expect(await storeNames()).toEqual(["Costco", "Trader Joe's"]);
    });

    test("a plain confirm on a store that gained lines asks again and deletes nothing", async () => {
        const { costco } = await seed();
        await addLines(costco, ["Oats"]);
        const res = await post(`/${costco.id}/delete`, ALICE, "");
        expect(res.status).toBe(400);
        const html = await res.text();
        expect(html).toContain("Choose what to do with it.");
        expect(html).toContain("data-sheet-open-on-load");
        expect(await storeNames()).toEqual(["Costco", "Trader Joe's"]);
    });

    test("deleting the default store clears the default; the delete dialog offers the move", async () => {
        const { costco, trader } = await seed();
        await addLines(costco, ["Oats", "Rice", "Beans"]);
        await post("/preferences", ALICE, `default_store_id=${trader.id}`);
        const { html } = await get(`${STORES}/${costco.id}`);
        expect(html).toContain("Move 3 lines<");
        expect(html).toContain("Delete the store and its 3 lines");
        expect(await defaultStore()).toBe(trader.id);
        const res = await post(`/${trader.id}/delete`, ALICE, "mode=delete");
        expect(res.status).toBe(303);
        expect(await defaultStore()).toBeNull();
    });

    test("an unknown store page is 404 and deleting it is an error", async () => {
        await seed();
        const id = crypto.randomUUID();
        expect((await get(`${STORES}/${id}`)).status).toBe(404);
        const res = await post(`/${id}/delete`, ALICE, "mode=delete");
        expect(res.status).toBe(400);
        expect(await res.text()).toContain("Unknown store.");
    });

    test("the store page opens Rename and a section rename from the URL, for managers", async () => {
        const { costco } = await seed();
        const section = costco.sections[0]!;
        const page = async (query: string, as = ALICE) =>
            (await get(`${STORES}/${costco.id}${query}`, as)).html;
        expect(await page("")).not.toContain(
            `action="/settings/household/stores/${costco.id}/rename"`,
        );
        expect(await page("?rename=1")).toContain(
            `action="/settings/household/stores/${costco.id}/rename"`,
        );
        expect(await page(`?rename_section=${section.id}`)).toContain(
            `/sections/${section.id}/rename"`,
        );
        const member = await page(
            `?rename=1&rename_section=${section.id}`,
            BOB,
        );
        expect(member).not.toContain('/rename"');
        expect(member).not.toContain("data-fd-autosave");
    });

    test("the stores list goes into reorder mode from the URL, for managers with two stores", async () => {
        await seed();
        const owner = (await get(`${STORES}?reorder=1`)).html;
        expect(owner).toContain("data-fd-order-form");
        expect(owner).toContain('name="order"');
        expect((await get(`${STORES}?reorder=1`, BOB)).html).not.toContain(
            "data-fd-order-form",
        );
        const plain = (await get(STORES)).html;
        expect(plain).not.toContain("data-fd-order-form");
        expect(plain).toContain("?reorder=1");
    });

    test("a member cannot post a section move, rename or visibility", async () => {
        const { costco } = await seed();
        const section = costco.sections[0]!;
        for (const [path, body] of [
            [`/${costco.id}/sections/order`, `move=${section.id}%3Adown`],
            [`/${costco.id}/sections/${section.id}/rename`, "name=Nope"],
            [`/${costco.id}/sections/${section.id}/visibility`, "hidden=1"],
        ] as const) {
            const res = await post(path, BOB, body);
            expect([path, res.status]).toEqual([path, 403]);
        }
    });

    test("every save answers 303 with no toast", async () => {
        const { costco, trader } = await seed();
        const section = costco.sections.find((s) => !s.is_other)!;
        for (const [path, body] of [
            ["/add", "name=Aldi"],
            ["/preferences", `default_store_id=${trader.id}`],
            ["/preferences", "use_usual_store=1"],
            [`/${costco.id}/rename`, "name=Costco+2"],
            [`/${costco.id}/sections`, "name=Deli"],
            [`/${costco.id}/sections/${section.id}/rename`, "name=Fruit"],
            [`/${costco.id}/sections/order`, `move=${section.id}%3Adown`],
            [`/${costco.id}/sections/${section.id}/visibility`, "hidden=1"],
            [`/${costco.id}/rules/add`, "body=Bags"],
        ] as const) {
            const res = await post(path, ALICE, body);
            expect([path, res.status]).toEqual([path, 303]);
            expect(res.headers.get("set-cookie") ?? "").not.toContain("toast");
        }
    });

    describe("Settings › Household › Restock", () => {
        test("the switch posts alone and leaves the day and time", async () => {
            await app.request("http://x/settings/household/restock", {
                method: "POST",
                headers: {
                    cookie: await web.cookieOf(ALICE),
                    "content-type": FORM,
                },
                body: "restock_enabled=on&restock_weekday=2&restock_time=08%3A30",
            });
            const off = await app.request(
                "http://x/settings/household/restock",
                {
                    method: "POST",
                    headers: {
                        cookie: await web.cookieOf(ALICE),
                        "content-type": FORM,
                    },
                    body: "restock_enabled=off",
                },
            );
            expect(off.status).toBe(303);
            const s = await web.as(ALICE, "GET", "/api/v1/household/settings");
            expect([
                s.restock_enabled,
                s.restock_weekday,
                s.restock_time,
            ]).toEqual([false, 2, "08:30"]);
        });
    });
});
