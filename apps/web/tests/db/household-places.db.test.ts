import { beforeEach, describe, expect, test } from "bun:test";
import { Hono } from "hono";
import {
    seedFood,
    seedFridgeLocation,
    seedHousehold,
    seedMember,
} from "../support/fixtures.js";
import { describeDb, realApiAvailable } from "../support/db.js";
import { useRealApi } from "../support/web-db.js";
import { ledgerMismatches } from "../support/ledger.js";
import type { WebDb } from "../support/web-db.js";
import { householdRoutes } from "../../src/web/routes/household.js";

// The real api for this file's describes (set inside each one).
let web: WebDb;

process.env.SESSION_SECRET ||= "01234567890123456789012345678901";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret-thirty-two-chars-min";

// Settings › Household › Fridge places over one real database: the list, an
// add, and a removal that takes the place's items through the stock ledger.
const app = new Hono();
app.route("/", householdRoutes);

async function request(
    userId: string,
    path: string,
    form?: Record<string, string>,
) {
    return app.request(`http://test${path}`, {
        method: form ? "POST" : "GET",
        headers: {
            cookie: await web.cookieOf(userId),
            ...(form
                ? { "content-type": "application/x-www-form-urlencoded" }
                : {}),
        },
        body: form ? new URLSearchParams(form).toString() : undefined,
    });
}

describeDb(realApiAvailable, "Settings › Fridge places", (getCtx) => {
    web = useRealApi(getCtx);
    let owner: string;
    let householdId: string;
    let member: string;

    beforeEach(async () => {
        const { sql, truncateAll } = getCtx();
        await truncateAll();
        ({ userId: owner, householdId } = await seedHousehold(sql));
        member = await seedMember(sql, householdId, { displayName: "Bob" });
    });

    async function place(name: string): Promise<string> {
        return seedFridgeLocation(getCtx().sql, householdId, name);
    }

    /** An item put in through the stock ledger, as the app and the agents do. */
    async function stock(
        locationId: string,
        name: string,
        amount: number,
    ): Promise<string> {
        const foodId = await seedFood(getCtx().sql, householdId, { name });
        await web.as(owner, "POST", "/api/v1/kitchen/fridge-items", {
            kind: "food",
            food_id: foodId,
            amount,
            unit: "g",
            location_id: locationId,
        });
        return foodId;
    }

    async function ledgerWhole(foodId: string): Promise<boolean> {
        const wrong = await ledgerMismatches(getCtx().sql, householdId);
        return !wrong.some((line) => line.includes(foodId));
    }

    async function count(table: string): Promise<number> {
        const [row] = await getCtx().sql.unsafe(
            `select count(*)::int as n from public.${table}`,
        );
        return Number(row.n);
    }

    test("the page lists each place with its item count, and the remove dialog names that count", async () => {
        const freezer = await place("Freezer");
        await place("Pantry");
        await stock(freezer, "Peas", 100);
        await stock(freezer, "Fish", 200);
        const res = await request(owner, "/settings/household/places");
        expect(res.status).toBe(200);
        const html = await res.text();
        expect(html).toContain("Fridge places");
        expect(html).toContain("2 items");
        expect(html).toContain("Empty");
        expect(html).toContain("2 items are in Freezer.");
        expect(html).toContain("Pantry is empty.");
        expect(html).toContain(
            `action="/settings/household/places/${freezer}/remove"`,
        );
        expect(html).toContain("Add a place");
    });

    test("adding a place shows it on the page and in the fridge, and a repeat name is refused in the add row", async () => {
        const added = await request(owner, "/settings/household/places/add", {
            name: "Garage",
        });
        expect(added.status).toBe(303);
        expect(added.headers.get("location")).toBe(
            "/settings/household/places",
        );
        expect(
            (
                await getCtx().sql`
                    select name from public.fridge_locations
                    where household_id = ${householdId} order by sort_order, name
                `
            ).map((row: { name: string }) => row.name),
        ).toEqual(["Garage"]);
        const again = await request(owner, "/settings/household/places/add", {
            name: "Garage",
        });
        expect(again.status).toBe(400);
        const html = await again.text();
        expect(html).toContain("That location already exists.");
        expect(html).toMatch(/fd-places-add[^>]*>\s*<details[^>]* open/);
        const cased = await request(owner, "/settings/household/places/add", {
            name: " garage ",
        });
        expect(cased.status).toBe(400);
        expect(await cased.text()).toContain("That location already exists.");
        expect(await count("fridge_locations")).toBe(1);
    });

    test("removing a place deletes its items with one adjust movement each, and the ledger still matches the stock", async () => {
        const freezer = await place("Freezer");
        const pantry = await place("Pantry");
        const peas = await stock(freezer, "Peas", 100);
        const fish = await stock(freezer, "Fish", 200);
        const salt = await stock(pantry, "Salt", 50);
        const movementsBefore = await count("stock_movements");
        expect(movementsBefore).toBe(3);

        const res = await request(
            owner,
            `/settings/household/places/${freezer}/remove`,
            {},
        );
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/settings/household/places");

        expect(await count("fridge_locations")).toBe(1);
        expect(await count("fridge_items")).toBe(1);
        const adjusts = await getCtx().sql.unsafe(
            `select food_id, delta::float as delta, reason
             from public.stock_movements
             where reason = 'adjust' and delta < 0
             order by delta`,
        );
        expect(adjusts.map((row: any) => [row.food_id, row.delta])).toEqual([
            [fish, -200],
            [peas, -100],
        ]);
        expect(await count("stock_movements")).toBe(movementsBefore + 2);
        for (const food of [peas, fish, salt]) {
            expect(await ledgerWhole(food)).toBe(true);
        }
    });

    test("a removal that fails part-way leaves the place, its items and the ledger as they were", async () => {
        const freezer = await place("Freezer");
        await stock(freezer, "Peas", 100);
        await stock(freezer, "Fish", 200);
        const before = await count("stock_movements");
        // The second stock movement of the removal fails in the database, as
        // a full disk would: the api's one transaction takes everything back.
        const { sql } = getCtx();
        await sql.unsafe(`
            create sequence test_movement_inserts;
            create function test_fail_second_movement() returns trigger
            language plpgsql as $$
            begin
                if nextval('test_movement_inserts') = 2 then
                    raise exception 'disk full';
                end if;
                return new;
            end $$;
            create trigger test_fail_second_movement
                before insert on public.stock_movements
                for each row execute function test_fail_second_movement();
        `);
        let inserts = 0;
        try {
            const res = await request(
                owner,
                `/settings/household/places/${freezer}/remove`,
                {},
            );
            expect(res.status).toBe(400);
            expect(await res.text()).toContain("Could not save that.");
            const [row] =
                await sql`select last_value::int as n from test_movement_inserts`;
            inserts = row.n;
        } finally {
            await sql.unsafe(`
                drop trigger test_fail_second_movement on public.stock_movements;
                drop function test_fail_second_movement();
                drop sequence test_movement_inserts;
            `);
        }
        expect(inserts).toBe(2);
        expect(await count("fridge_locations")).toBe(1);
        expect(await count("fridge_items")).toBe(2);
        expect(await count("stock_movements")).toBe(before);
    });

    test("removing a place that is gone says so and changes nothing", async () => {
        const kept = await place("Pantry");
        await stock(kept, "Salt", 50);
        const res = await request(
            owner,
            `/settings/household/places/${crypto.randomUUID()}/remove`,
            {},
        );
        expect(res.status).toBe(400);
        expect(await res.text()).toContain("That place is already gone.");
        expect(await count("fridge_locations")).toBe(1);
        expect(await count("fridge_items")).toBe(1);
    });

    test("a member reads the list but can neither add nor remove", async () => {
        const freezer = await place("Freezer");
        const res = await request(member, "/settings/household/places");
        expect(res.status).toBe(200);
        const html = await res.text();
        expect(html).toContain("Freezer");
        expect(html).not.toContain("Add a place");
        expect(html).not.toContain("/remove");
        const add = await request(member, "/settings/household/places/add", {
            name: "Garage",
        });
        expect(add.status).toBe(403);
        const remove = await request(
            member,
            `/settings/household/places/${freezer}/remove`,
            {},
        );
        expect(remove.status).toBe(403);
        expect(await count("fridge_locations")).toBe(1);
    });

    describe("the plurals switch", () => {
        test("the household page posts it, and the owner's post turns it on and off", async () => {
            const page = await (
                await request(owner, "/settings/household")
            ).text();
            expect(page).toContain("Plurals are the same food");
            expect(page).toContain(
                'action="/settings/household/plurals-same-food"',
            );
            expect(page).toContain('name="plurals_same_food" value="true"');
            const on = await request(
                owner,
                "/settings/household/plurals-same-food",
                { plurals_same_food: "true" },
            );
            expect(on.status).toBe(303);
            const after = await (
                await request(owner, "/settings/household")
            ).text();
            expect(after).toContain('name="plurals_same_food" value="false"');
            const off = await request(
                owner,
                "/settings/household/plurals-same-food",
                { plurals_same_food: "false" },
            );
            expect(off.status).toBe(303);
            expect(
                await (await request(owner, "/settings/household")).text(),
            ).toContain('name="plurals_same_food" value="true"');
        });

        test("a member cannot change it", async () => {
            const res = await request(
                member,
                "/settings/household/plurals-same-food",
                { plurals_same_food: "true" },
            );
            expect(res.status).toBe(403);
        });
    });
});
