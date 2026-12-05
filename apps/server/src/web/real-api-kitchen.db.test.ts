// The Kitchen's forms against the real api (P16): each fridge, grocery, store,
// place, usual and saved-item form, one success and one refusal, through the
// web's whole route table with the api it runs beside in production
// (`startRealApi`, on this test's database). Each asserts the status, the
// redirect, the words the person sees and the rows written, as c3cb1483 (the
// web on the TS stores) answered, and that the stock ledger still matches the
// fridge after every stock write.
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
import { liveStockStore } from "../db/stock.js";
import { setSqlForTests } from "../db/sql.js";
import { describeDb } from "../db/testing/pg.js";
import {
    asUser,
    seedFood,
    seedFridgeItem,
    seedFridgeLocation,
    seedGrocerySection,
    seedGroceryStore,
    seedHousehold,
    seedMember,
} from "../db/testing/fixtures.js";
import { findPgBin } from "../db/testing/pg-temp.js";
import { findFoodById } from "../domain/foods.js";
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

function toasted(res: Answer): boolean {
    return res.cookies.some((c) => c.startsWith(`${TOAST_COOKIE}=`));
}

describeDb(
    pgAvailable !== null && uvAvailable,
    "the Kitchen's forms against the real api",
    (getCtx) => {
        let api: RealApi;
        let owner: string;
        let member: string;
        let householdId: string;
        let fridgeId: string;
        let eggs: string;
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
            eggs = await seedFood(sql, householdId, { name: "Eggs" });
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
            form: Record<string, string> = {},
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

        async function rows<T = Record<string, unknown>>(
            query: string,
        ): Promise<T[]> {
            return (await getCtx().sql.unsafe(query)) as T[];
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

        /** A store's catch-all section, as every store has one. */
        async function otherSection(storeId: string): Promise<string> {
            const id = await seedGrocerySection(
                getCtx().sql,
                householdId,
                storeId,
                "Other",
            );
            await getCtx()
                .sql`update public.grocery_sections set is_other = true, sort_order = 99 where id = ${id}`;
            return id;
        }

        async function addEggs(amount = "6"): Promise<string> {
            const res = await post(member, "/kitchen/fridge/items", {
                location_id: fridgeId,
                kind: "food",
                food_id: eggs,
                qty_amount: amount,
                qty_unit: "g",
            });
            expect(res.status).toBe(303);
            const [row] = await rows<{ id: string }>(
                "select id::text from public.fridge_items order by display_name",
            );
            return row!.id;
        }

        describe("Kitchen › Fridge", () => {
            test("adding an item puts it in the place through the ledger", async () => {
                await addEggs("6");
                expect(
                    await rows(
                        "select display_name, amount::float8 as amount, unit from public.fridge_items",
                    ),
                ).toEqual([{ display_name: "Eggs", amount: 6, unit: "g" }]);
                expect(
                    await rows(
                        "select reason, delta::float8 as delta from public.stock_movements",
                    ),
                ).toEqual([{ reason: "adjust", delta: 6 }]);
                await ledgerWhole();
            });

            test("a zero amount redraws the page with the sentence and the sheet open", async () => {
                const res = await post(member, "/kitchen/fridge/items", {
                    location_id: fridgeId,
                    kind: "food",
                    food_id: eggs,
                    qty_amount: "0",
                    qty_unit: "g",
                });
                expect(res.status).toBe(400);
                expect(res.html).toContain(
                    "Enter an amount greater than zero.",
                );
                // The Add sheet is drawn open.
                expect(res.html).toMatch(
                    /id="fd-fridge-add"[^>]*data-sheet-open-on-load/,
                );
                expect(
                    await rows("select id from public.fridge_items"),
                ).toEqual([]);
            });

            test("a name like a catalog food asks first, and the pick keeps the typed name", async () => {
                const asked = await post(member, "/kitchen/fridge/items", {
                    location_id: fridgeId,
                    kind: "food",
                    food_name: "egg",
                    qty_amount: "2",
                    qty_unit: "g",
                });
                expect(asked.status).toBe(409);
                expect(asked.html).toContain("Did you mean <em>Eggs</em>?");
                expect(
                    await rows("select id from public.fridge_items"),
                ).toEqual([]);
                const picked = await post(member, "/kitchen/fridge/items", {
                    location_id: fridgeId,
                    kind: "food",
                    food_id: eggs,
                    qty_amount: "2",
                    qty_unit: "g",
                    remember_alias: "1",
                    alias_name: "Hen fruit",
                });
                expect(picked.status).toBe(303);
                expect(
                    await rows(
                        "select alias, food_id::text as food_id from public.food_aliases",
                    ),
                ).toEqual([{ alias: "hen fruit", food_id: eggs }]);
                await ledgerWhole();
            });

            test("a supply named like one already there is added without asking, as c3cb1483 did", async () => {
                const supply = (name: string) =>
                    post(member, "/kitchen/fridge/items", {
                        location_id: fridgeId,
                        kind: "supply",
                        name,
                        qty_amount: "1",
                        qty_unit: "each",
                    });
                // c3cb1483's prepareAddSupply passed no onSimilar: it made the
                // supply (or reused the one by that name), never asked.
                for (const name of [
                    "Foil",
                    "Foil wrap",
                    "Foils",
                    "2% milk",
                    "Milk 2%",
                    "Ricee",
                    "Ricé",
                ]) {
                    const res = await supply(name);
                    expect([name, res.status, res.location]).toEqual([
                        name,
                        303,
                        "/kitchen/fridge",
                    ]);
                }
                const names = (
                    await rows<{ name: string }>(
                        "select f.name from public.fridge_items i join public.foods f on f.id = i.food_id where i.kind = 'supply'",
                    )
                ).map((r) => r.name);
                for (const name of ["Foil wrap", "Milk 2%", "Ricé"]) {
                    expect(names).toContain(name);
                }
                await ledgerWhole();
            });

            test("the edit sheet sets the amount and leaves an expiry it did not send", async () => {
                const id = await addEggs("6");
                await getCtx()
                    .sql`update public.fridge_items set expires_on = '2027-01-05' where id = ${id}`;
                const res = await post(member, `/kitchen/fridge/items/${id}`, {
                    qty_amount: "4",
                    qty_unit: "g",
                    return_to: "/kitchen/fridge?item=" + id,
                });
                expect(res.status).toBe(303);
                expect(res.location).toBe(`/kitchen/fridge?item=${id}`);
                expect(
                    await rows(
                        "select amount::float8 as amount, expires_on::text as expires_on from public.fridge_items",
                    ),
                ).toEqual([{ amount: 4, expires_on: "2027-01-05" }]);
                const cleared = await post(
                    member,
                    `/kitchen/fridge/items/${id}`,
                    { qty_amount: "4", qty_unit: "g", expires_on: "" },
                );
                expect(cleared.status).toBe(303);
                expect(
                    await rows("select expires_on from public.fridge_items"),
                ).toEqual([{ expires_on: null }]);
                await ledgerWhole();
            });

            test("an edit with a bad amount keeps the sheet open with the sentence", async () => {
                const id = await addEggs("6");
                const res = await post(member, `/kitchen/fridge/items/${id}`, {
                    qty_amount: "abc",
                    qty_unit: "g",
                });
                expect(res.status).toBe(400);
                expect(res.html).toContain(
                    "Enter an amount greater than zero.",
                );
                expect(
                    await rows(
                        "select amount::float8 as amount from public.fridge_items",
                    ),
                ).toEqual([{ amount: 6 }]);
            });

            test("deleting takes the item out; a second delete says it is gone", async () => {
                const id = await addEggs("6");
                const gone = await post(
                    member,
                    `/kitchen/fridge/items/${id}/delete`,
                );
                expect(gone.status).toBe(303);
                expect(gone.location).toBe("/kitchen/fridge");
                expect(
                    await rows("select id from public.fridge_items"),
                ).toEqual([]);
                await ledgerWhole();
                const again = await post(
                    member,
                    `/kitchen/fridge/items/${id}/delete`,
                );
                expect(again.status).toBe(400);
                expect(again.html).toContain(
                    "That item is no longer in the fridge.",
                );
            });

            test("eating some logs the member's meal through the ledger", async () => {
                const id = await addEggs("6");
                const res = await post(
                    member,
                    `/kitchen/fridge/items/${id}/eat`,
                    { qty_amount: "2" },
                );
                expect(res.status).toBe(303);
                expect(
                    await rows(
                        "select user_id::text as user_id, meal_type from public.meals",
                    ),
                ).toEqual([{ user_id: member, meal_type: "snack" }]);
                expect(
                    await rows(
                        "select amount::float8 as amount from public.fridge_items",
                    ),
                ).toEqual([{ amount: 4 }]);
                await ledgerWhole();
            });

            test("eating an item that is gone names it unknown", async () => {
                const res = await post(
                    member,
                    `/kitchen/fridge/items/${crypto.randomUUID()}/eat`,
                    { qty_amount: "2" },
                );
                expect(res.status).toBe(400);
                expect(res.html).toContain("Unknown fridge item.");
                expect(await rows("select id from public.meals")).toEqual([]);
            });

            test("tossing takes all of it out through the ledger", async () => {
                const id = await addEggs("6");
                const res = await post(
                    member,
                    `/kitchen/fridge/items/${id}/discard`,
                    { return_to: "/kitchen/fridge" },
                );
                expect(res.status).toBe(303);
                expect(
                    await rows("select id from public.fridge_items"),
                ).toEqual([]);
                expect(
                    await rows(
                        "select reason from public.stock_movements order by created_at",
                    ),
                ).toEqual([{ reason: "adjust" }, { reason: "discard" }]);
                await ledgerWhole();
            });

            test("freezing needs a freezer, then moves the item with its date", async () => {
                const id = await addEggs("6");
                const refused = await post(
                    member,
                    `/kitchen/fridge/items/${id}/freeze`,
                    { expires_on: "2027-03-01" },
                );
                expect(refused.status).toBe(400);
                expect(refused.html).toContain("Add a Freezer location first.");
                const freezer = await seedFridgeLocation(
                    getCtx().sql,
                    householdId,
                    "Freezer",
                );
                const res = await post(
                    member,
                    `/kitchen/fridge/items/${id}/freeze`,
                    { expires_on: "2027-03-01" },
                );
                expect(res.status).toBe(303);
                expect(
                    await rows(
                        "select location_id::text as location_id, expires_on::text as expires_on from public.fridge_items",
                    ),
                ).toEqual([{ location_id: freezer, expires_on: "2027-03-01" }]);
                await ledgerWhole();
            });

            test("an item goes on the list once, then says it is there", async () => {
                const store = await seedGroceryStore(
                    getCtx().sql,
                    householdId,
                    "Main",
                );
                await otherSection(store);
                const id = await addEggs("6");
                const first = await post(
                    member,
                    `/kitchen/fridge/items/${id}/add-to-grocery`,
                    { from: "/kitchen/fridge" },
                );
                expect(first.status).toBe(303);
                expect(toasted(first)).toBe(false);
                expect(
                    await rows(
                        "select display_name, source from public.grocery_lines",
                    ),
                ).toEqual([{ display_name: "Eggs", source: "notice" }]);
                const again = await post(
                    member,
                    `/kitchen/fridge/items/${id}/add-to-grocery`,
                    { from: "/kitchen/fridge" },
                );
                expect(again.status).toBe(303);
                expect(toasted(again)).toBe(true);
                expect(
                    await rows("select id from public.grocery_lines"),
                ).toHaveLength(1);
            });

            test("a supply cannot go on the list from here", async () => {
                const roll = await seedFood(getCtx().sql, householdId, {
                    name: "Kitchen roll",
                    kind: "supply",
                });
                const id = await seedFridgeItem(
                    getCtx().sql,
                    householdId,
                    fridgeId,
                    roll,
                    { displayName: "Kitchen roll" },
                );
                await getCtx()
                    .sql`update public.fridge_items set kind = 'supply' where id = ${id}`;
                const res = await post(
                    member,
                    `/kitchen/fridge/items/${id}/add-to-grocery`,
                );
                expect(res.status).toBe(400);
                expect(res.html).toContain(
                    "Only food can be added to the grocery list from here.",
                );
            });

            test("signed out, a fridge form answers the sign-in page", async () => {
                const res = await post(null, "/kitchen/fridge/items", {
                    location_id: fridgeId,
                    food_id: eggs,
                    qty_amount: "1",
                });
                expect(res.status).toBe(401);
            });
        });

        describe("Kitchen › Groceries", () => {
            let store: string;

            beforeEach(async () => {
                store = await seedGroceryStore(
                    getCtx().sql,
                    householdId,
                    "Main",
                );
                await otherSection(store);
            });

            async function addLine(form: Record<string, string> = {}) {
                return post(member, "/kitchen/groceries/lines", {
                    kind: "food",
                    food_id: eggs,
                    store_id: store,
                    qty_amount: "6",
                    qty_unit: "g",
                    return_to: "/kitchen/groceries",
                    ...form,
                });
            }

            async function lineId(): Promise<string> {
                const [row] = await rows<{ id: string }>(
                    "select id::text from public.grocery_lines",
                );
                return row!.id;
            }

            test("adding a food puts it on the list at its store", async () => {
                const res = await addLine();
                expect(res.status).toBe(303);
                expect(res.location).toBe("/kitchen/groceries");
                expect(
                    await rows(
                        "select display_name, amount::float8 as amount, unit, store_id::text as store_id from public.grocery_lines",
                    ),
                ).toEqual([
                    {
                        display_name: "Eggs",
                        amount: 6,
                        unit: "g",
                        store_id: store,
                    },
                ]);
            });

            test("a zero amount keeps the add sheet open with the sentence", async () => {
                const res = await addLine({ qty_amount: "0" });
                expect(res.status).toBe(400);
                expect(res.html).toContain(
                    "Enter an amount greater than zero.",
                );
                expect(
                    await rows("select id from public.grocery_lines"),
                ).toEqual([]);
            });

            test("a food that may hold a member's allergen asks first, then adds anyway", async () => {
                await getCtx().sql`
                    insert into public.member_allergens (household_id, user_id, allergen)
                    values (${householdId}, ${member}, 'milk')
                `;
                const asked = await addLine({
                    food_id: "",
                    food_name: "Milk chocolate",
                    new_food: "1",
                });
                expect(asked.status).toBe(400);
                expect(asked.html).toContain("Milk chocolate contains milk");
                expect(asked.html).toContain("Add anyway");
                expect(
                    await rows("select id from public.grocery_lines"),
                ).toEqual([]);
                const anyway = await addLine({
                    food_id: "",
                    food_name: "Milk chocolate",
                    new_food: "1",
                    confirm_allergen: "1",
                });
                expect(anyway.status).toBe(303);
                expect(
                    await rows("select display_name from public.grocery_lines"),
                ).toEqual([{ display_name: "Milk chocolate" }]);
            });

            test("a name like a catalog food asks which one", async () => {
                const asked = await addLine({ food_id: "", food_name: "egg" });
                expect(asked.status).toBe(409);
                expect(asked.html).toContain("Did you mean <em>Eggs</em>?");
            });

            test("a supply named like one on the list is added without asking, as c3cb1483 did", async () => {
                for (const name of ["Foil", "Foil wrap", "Foils"]) {
                    const res = await addLine({
                        kind: "supply",
                        food_id: "",
                        name,
                        qty_amount: "1",
                        qty_unit: "each",
                    });
                    expect([name, res.status, res.location]).toEqual([
                        name,
                        303,
                        "/kitchen/groceries",
                    ]);
                }
                expect(
                    (
                        await rows<{ name: string }>(
                            "select f.name from public.grocery_lines l join public.foods f on f.id = l.food_id where l.kind = 'supply'",
                        )
                    ).map((r) => r.name),
                ).toContain("Foil wrap");
            });

            test("ticking a line, then clearing the ticked ones", async () => {
                await addLine();
                const id = await lineId();
                const ticked = await post(
                    member,
                    `/kitchen/groceries/lines/${id}/check`,
                    { checked: "1", return_to: "/kitchen/groceries" },
                );
                expect(ticked.status).toBe(303);
                expect(
                    await rows("select checked from public.grocery_lines"),
                ).toEqual([{ checked: true }]);
                const cleared = await post(
                    member,
                    "/kitchen/groceries/clear-checked",
                    { return_to: "/kitchen/groceries" },
                );
                expect(cleared.status).toBe(303);
                expect(
                    await rows("select id from public.grocery_lines"),
                ).toEqual([]);
                // A line already gone: the same answer, nothing written.
                const again = await post(
                    member,
                    `/kitchen/groceries/lines/${id}/check`,
                    { checked: "1" },
                );
                expect(again.status).toBe(303);
            });

            test("putting lines away fills the fridge through the ledger", async () => {
                await addLine();
                const id = await lineId();
                const res = await post(member, "/kitchen/groceries/put-away", {
                    line_ids: id,
                    [`location_id_${id}`]: fridgeId,
                    [`expires_on_${id}`]: "2027-01-10",
                    return_to: "/kitchen/groceries",
                });
                expect(res.status).toBe(303);
                expect(
                    await rows(
                        "select display_name, amount::float8 as amount, expires_on::text as expires_on from public.fridge_items",
                    ),
                ).toEqual([
                    {
                        display_name: "Eggs",
                        amount: 6,
                        expires_on: "2027-01-10",
                    },
                ]);
                expect(
                    await rows("select id from public.grocery_lines"),
                ).toEqual([]);
                await ledgerWhole();
            });

            test("a 'to taste' line put away with no amount asks for it, sheet open", async () => {
                await addLine();
                const id = await lineId();
                // Ticked, so the put-away sheet lists it.
                await getCtx()
                    .sql`update public.grocery_lines set note = 'to taste', checked = true where id = ${id}`;
                const res = await post(member, "/kitchen/groceries/put-away", {
                    line_ids: id,
                    [`location_id_${id}`]: fridgeId,
                });
                expect(res.status).toBe(400);
                expect(res.html).toContain("Enter the amount you bought.");
                expect(
                    await rows("select id from public.fridge_items"),
                ).toEqual([]);
            });

            test("one line put away with the amount bought", async () => {
                await addLine();
                const id = await lineId();
                const res = await post(
                    member,
                    `/kitchen/groceries/lines/${id}/put-away`,
                    { location_id: fridgeId, put_away_amount: "4" },
                );
                expect(res.status).toBe(303);
                expect(res.location).toBe("/kitchen/groceries");
                expect(
                    await rows(
                        "select amount::float8 as amount from public.fridge_items",
                    ),
                ).toEqual([{ amount: 4 }]);
                await ledgerWhole();
            });

            test("a line that is gone cannot be put away", async () => {
                const res = await post(
                    member,
                    `/kitchen/groceries/lines/${crypto.randomUUID()}/put-away`,
                    { location_id: fridgeId },
                );
                expect(res.status).toBe(400);
                expect(res.html).toContain("Unknown grocery line.");
            });

            test("the line sheet changes only what it posts", async () => {
                await addLine();
                const id = await lineId();
                const noted = await post(
                    member,
                    `/kitchen/groceries/lines/${id}/edit`,
                    { note: "free range", return_to: "/kitchen/groceries" },
                );
                expect(noted.status).toBe(303);
                expect(
                    await rows(
                        "select amount::float8 as amount, unit, note from public.grocery_lines",
                    ),
                ).toEqual([{ amount: 6, unit: "g", note: "free range" }]);
                const amount = await post(
                    member,
                    `/kitchen/groceries/lines/${id}/edit`,
                    { qty_amount: "12" },
                );
                expect(amount.status).toBe(303);
                expect(
                    await rows(
                        "select amount::float8 as amount, note from public.grocery_lines",
                    ),
                ).toEqual([{ amount: 12, note: "free range" }]);
            });

            test("a note posted blank is removed, not kept", async () => {
                await addLine();
                const id = await lineId();
                const noted = await post(
                    member,
                    `/kitchen/groceries/lines/${id}/edit`,
                    { note: "free range" },
                );
                expect(noted.status).toBe(303);
                const blank = await post(
                    member,
                    `/kitchen/groceries/lines/${id}/edit`,
                    { note: "" },
                );
                expect(blank.status).toBe(303);
                expect(
                    await rows(
                        "select amount::float8 as amount, note from public.grocery_lines",
                    ),
                ).toEqual([{ amount: 6, note: null }]);
            });

            test("the line sheet refuses a long unit, and an empty save", async () => {
                await addLine();
                const id = await lineId();
                const long = await post(
                    member,
                    `/kitchen/groceries/lines/${id}/edit`,
                    { qty_unit: "x".repeat(41) },
                );
                expect(long.status).toBe(400);
                expect(long.html).toContain(
                    "Use 40 characters or fewer for the unit.",
                );
                const empty = await post(
                    member,
                    `/kitchen/groceries/lines/${id}/edit`,
                );
                expect(empty.status).toBe(400);
                expect(empty.html).toContain("Nothing to change");
                expect(
                    await rows("select unit, note from public.grocery_lines"),
                ).toEqual([{ unit: "g", note: null }]);
            });

            test("deleting a line, twice, answers the same", async () => {
                await addLine();
                const id = await lineId();
                for (let i = 0; i < 2; i++) {
                    const res = await post(
                        member,
                        `/kitchen/groceries/lines/${id}/delete`,
                        { return_to: "/kitchen/groceries" },
                    );
                    expect(res.status).toBe(303);
                    expect(res.location).toBe("/kitchen/groceries");
                }
                expect(
                    await rows("select id from public.grocery_lines"),
                ).toEqual([]);
            });
        });

        describe("Settings › Fridge places", () => {
            test("a manager adds a place; the same name again is refused", async () => {
                const res = await post(
                    owner,
                    "/settings/household/places/add",
                    {
                        name: "Garage freezer",
                    },
                );
                expect(res.status).toBe(303);
                expect(res.location).toBe("/settings/household/places");
                expect(
                    await rows(
                        "select name from public.fridge_locations order by sort_order",
                    ),
                ).toEqual([{ name: "Fridge" }, { name: "Garage freezer" }]);
                const again = await post(
                    owner,
                    "/settings/household/places/add",
                    { name: "garage freezer" },
                );
                expect(again.status).toBe(400);
                expect(again.html).toContain("That location already exists.");
                expect(
                    await rows("select id from public.fridge_locations"),
                ).toHaveLength(2);
            });

            test("removing a place takes its items out through the ledger", async () => {
                await addEggs("6");
                const res = await post(
                    owner,
                    `/settings/household/places/${fridgeId}/remove`,
                );
                expect(res.status).toBe(303);
                expect(
                    await rows("select id from public.fridge_locations"),
                ).toEqual([]);
                expect(
                    await rows("select id from public.fridge_items"),
                ).toEqual([]);
                await ledgerWhole();
                const again = await post(
                    owner,
                    `/settings/household/places/${fridgeId}/remove`,
                );
                expect(again.status).toBe(400);
                expect(again.html).toContain("That place is already gone.");
            });

            test("a member can neither add nor remove", async () => {
                const add = await post(
                    member,
                    "/settings/household/places/add",
                    {
                        name: "Garage",
                    },
                );
                expect(add.status).toBe(403);
                const remove = await post(
                    member,
                    `/settings/household/places/${fridgeId}/remove`,
                );
                expect(remove.status).toBe(403);
                expect(
                    await rows("select id from public.fridge_locations"),
                ).toHaveLength(1);
            });
        });

        describe("Settings › Stores", () => {
            const STORES = "/settings/household/stores";
            let corner: string;
            let market: string;

            async function storeId(name: string): Promise<string> {
                const [row] = await rows<{ id: string }>(
                    `select id::text from public.grocery_stores where name = '${name}'`,
                );
                return row!.id;
            }

            async function storeNames() {
                return (
                    await rows<{ name: string }>(
                        "select name from public.grocery_stores order by sort_order, name",
                    )
                ).map((r) => r.name);
            }

            async function sectionsOf(store: string) {
                return rows<{ id: string; name: string; hidden: boolean }>(
                    `select id::text, name, hidden from public.grocery_sections where store_id = '${store}' order by sort_order`,
                );
            }

            async function postAll(
                userId: string,
                path: string,
                pairs: [string, string][],
            ) {
                return answer(
                    await app.request(`http://x${path}`, {
                        method: "POST",
                        headers: { ...FORM, cookie: await cookieOf(userId) },
                        body: new URLSearchParams(pairs).toString(),
                    }),
                );
            }

            beforeEach(async () => {
                for (const name of ["Corner shop", "Market"]) {
                    const made = await post(owner, `${STORES}/add`, { name });
                    expect(made.status).toBe(303);
                    expect(made.location).toBe(STORES);
                }
                corner = await storeId("Corner shop");
                market = await storeId("Market");
            });

            test("a store is added with the default sections; the same name again is refused", async () => {
                expect(await storeNames()).toEqual(["Corner shop", "Market"]);
                const sections = await sectionsOf(corner);
                expect(sections.length).toBeGreaterThan(1);
                expect(sections.at(-1)!.name).toBe("Other");
                const again = await post(owner, `${STORES}/add`, {
                    name: "market",
                });
                expect(again.status).toBe(400);
                expect(again.html).toContain("That store already exists.");
                expect(await storeNames()).toHaveLength(2);
            });

            test("renaming a store; a blank or taken name keeps the form", async () => {
                const res = await post(owner, `${STORES}/${corner}/rename`, {
                    name: " Corner deli ",
                });
                expect(res.status).toBe(303);
                expect(res.location).toBe(`${STORES}/${corner}`);
                const taken = await post(owner, `${STORES}/${corner}/rename`, {
                    name: "MARKET",
                });
                expect(taken.status).toBe(400);
                expect(taken.html).toContain("That store already exists.");
                const blank = await post(owner, `${STORES}/${corner}/rename`);
                expect(blank.status).toBe(400);
                expect(blank.html).toContain("Enter a store name.");
                expect(await storeNames()).toEqual(["Corner deli", "Market"]);
            });

            test("the preferences change only the field the form sends", async () => {
                const made = await post(owner, `${STORES}/preferences`, {
                    default_store_id: market,
                });
                expect(made.status).toBe(303);
                expect(made.location).toBe(STORES);
                const usual = await post(owner, `${STORES}/preferences`, {
                    use_usual_store: "0",
                });
                expect(usual.status).toBe(303);
                const none = await post(owner, `${STORES}/preferences`);
                expect(none.status).toBe(303);
                const [row] = await rows<{ prefs: unknown }>(
                    "select household_preferences as prefs from public.households",
                );
                expect(row!.prefs).toMatchObject({
                    "grocery.default_store_id": market,
                    "grocery.use_usual_store": false,
                });
                const foreign = await post(owner, `${STORES}/preferences`, {
                    default_store_id: crypto.randomUUID(),
                });
                expect(foreign.status).toBe(400);
                expect(foreign.html).toContain("Unknown store.");
            });

            test("a default store posted blank is cleared, and the switch posted 0 is off", async () => {
                const made = await post(owner, `${STORES}/preferences`, {
                    default_store_id: market,
                    use_usual_store: "1",
                });
                expect(made.status).toBe(303);
                const blank = await post(owner, `${STORES}/preferences`, {
                    default_store_id: "",
                    use_usual_store: "0",
                });
                expect(blank.status).toBe(303);
                const [row] = await rows<{ prefs: Record<string, unknown> }>(
                    "select household_preferences as prefs from public.households",
                );
                expect(
                    row!.prefs["grocery.default_store_id"] ?? null,
                ).toBeNull();
                expect(row!.prefs["grocery.use_usual_store"]).toBe(false);
            });

            test("an arrow moves a store a step; a stale order is refused", async () => {
                const res = await postAll(owner, `${STORES}/order`, [
                    ["order", corner],
                    ["order", market],
                    ["move", `${market}:up`],
                ]);
                expect(res.status).toBe(303);
                expect(res.location).toBe(
                    `${STORES}?reorder=1&focus=${encodeURIComponent(`${market}:up`)}`,
                );
                expect(await storeNames()).toEqual(["Market", "Corner shop"]);
                const stale = await post(owner, `${STORES}/order`, {
                    order: corner,
                });
                expect(stale.status).toBe(400);
                expect(stale.html).toContain("List every store once.");
                expect(await storeNames()).toEqual(["Market", "Corner shop"]);
            });

            test("deleting a store with lines asks, then moves them", async () => {
                const added = await post(member, "/kitchen/groceries/lines", {
                    kind: "food",
                    food_id: eggs,
                    store_id: corner,
                    qty_amount: "6",
                    qty_unit: "g",
                    return_to: "/kitchen/groceries",
                });
                expect(added.status).toBe(303);
                const ask = await post(owner, `${STORES}/${corner}/delete`, {
                    lines: "1",
                });
                expect(ask.status).toBe(400);
                expect(ask.html).toContain(
                    "This store has 1 line on the list. Choose what to do with it.",
                );
                const stale = await post(owner, `${STORES}/${corner}/delete`, {
                    lines: "0",
                    mode: "delete",
                });
                expect(stale.status).toBe(400);
                expect(stale.html).toContain(
                    "The store changed: it now has 1 line on the list, not 0. Check the choices and try again.",
                );
                const pick = await post(owner, `${STORES}/${corner}/delete`, {
                    lines: "1",
                    mode: "move",
                });
                expect(pick.status).toBe(400);
                expect(pick.html).toContain(
                    "Pick a store to move the lines to.",
                );
                const done = await post(owner, `${STORES}/${corner}/delete`, {
                    lines: "1",
                    mode: "move",
                    move_to: market,
                });
                expect(done.status).toBe(303);
                expect(done.location).toBe(STORES);
                expect(
                    await rows(
                        "select store_id::text as store_id from public.grocery_lines",
                    ),
                ).toEqual([{ store_id: market }]);
                expect(await storeNames()).toEqual(["Market"]);
                const again = await post(owner, `${STORES}/${corner}/delete`, {
                    mode: "delete",
                });
                expect(again.status).toBe(400);
                expect(again.html).toContain("Unknown store.");
            });

            test("sections: added, renamed, hidden and moved; Other stays shown", async () => {
                const base = `${STORES}/${corner}/sections`;
                const add = await post(owner, base, { name: "Deli" });
                expect(add.status).toBe(303);
                expect(add.location).toBe(`${STORES}/${corner}`);
                const dup = await post(owner, base, { name: "deli" });
                expect(dup.status).toBe(400);
                expect(dup.html).toContain("That section already exists.");
                const deli = (await sectionsOf(corner)).find(
                    (s) => s.name === "Deli",
                )!.id;
                const renamed = await post(owner, `${base}/${deli}/rename`, {
                    name: "Cheese counter",
                });
                expect(renamed.status).toBe(303);
                const hidden = await post(owner, `${base}/${deli}/visibility`, {
                    hidden: "1",
                });
                expect(hidden.status).toBe(303);
                const other = (await sectionsOf(corner)).at(-1)!.id;
                const otherHidden = await post(
                    owner,
                    `${base}/${other}/visibility`,
                    { hidden: "1" },
                );
                expect(otherHidden.status).toBe(400);
                expect(otherHidden.html).toContain(
                    "The Other section cannot be hidden.",
                );
                const elsewhere = await post(
                    owner,
                    `${STORES}/${market}/sections/${deli}/rename`,
                    { name: "Fish" },
                );
                expect(elsewhere.status).toBe(400);
                expect(elsewhere.html).toContain("Unknown section.");
                const shown = (await sectionsOf(corner)).filter(
                    (s) => !s.hidden,
                );
                const second = shown[1]!;
                const step = await post(owner, `${base}/order`, {
                    move: `${second.id}:up`,
                });
                expect(step.status).toBe(303);
                expect(step.location).toBe(
                    `${STORES}/${corner}?focus=${encodeURIComponent(second.id)}`,
                );
                const after = await sectionsOf(corner);
                expect(after.filter((s) => !s.hidden)[0]!.id).toBe(second.id);
                expect(after.find((s) => s.id === deli)).toMatchObject({
                    name: "Cheese counter",
                    hidden: true,
                });
                const stale = await post(owner, `${base}/order`, {
                    order: crypto.randomUUID(),
                });
                expect(stale.status).toBe(400);
                expect(stale.html).toContain("Unknown section.");
            });

            test("a store rule is added; a blank one is refused", async () => {
                const res = await post(owner, `${STORES}/${corner}/rules/add`, {
                    body: "Bring bags",
                });
                expect(res.status).toBe(303);
                expect(res.location).toBe(`${STORES}/${corner}`);
                const blank = await post(
                    owner,
                    `${STORES}/${corner}/rules/add`,
                    { body: " " },
                );
                expect(blank.status).toBe(400);
                expect(blank.html).toContain("Enter a store rule.");
                expect(
                    await rows("select body from public.store_rules"),
                ).toEqual([{ body: "Bring bags" }]);
            });

            test("the Household page's old Add store form adds one too", async () => {
                const res = await post(owner, "/settings/household/stores", {
                    name: "Deli",
                });
                expect(res.status).toBe(303);
                expect(res.location).toBe("/settings/household");
                const again = await post(owner, "/settings/household/stores", {
                    name: "deli",
                });
                expect(again.status).toBe(400);
                expect(again.html).toContain("That store already exists.");
                const denied = await post(
                    member,
                    "/settings/household/stores",
                    {
                        name: "Bakery",
                    },
                );
                expect(denied.status).toBe(403);
                expect(await storeNames()).toEqual([
                    "Corner shop",
                    "Market",
                    "Deli",
                ]);
            });

            test("a member reads the stores but changes nothing", async () => {
                const page = await app.request(`http://x${STORES}/${corner}`, {
                    headers: { cookie: await cookieOf(member) },
                });
                expect(page.status).toBe(200);
                const list = await app.request(`http://x${STORES}`, {
                    headers: { cookie: await cookieOf(member) },
                });
                expect(list.status).toBe(200);
                for (const [path, form] of [
                    [`${STORES}/add`, { name: "Deli" }],
                    [`${STORES}/${corner}/rename`, { name: "Mine" }],
                    [`${STORES}/${corner}/delete`, { mode: "delete" }],
                    [`${STORES}/preferences`, { use_usual_store: "0" }],
                    [`${STORES}/${corner}/sections`, { name: "Deli" }],
                ] as const) {
                    expect((await post(member, path, form)).status).toBe(403);
                }
                expect(await storeNames()).toEqual(["Corner shop", "Market"]);
            });
        });

        describe("Settings › Restock", () => {
            const RESTOCK = "/settings/household/restock";

            async function restock() {
                const [row] = await rows<{ restock: unknown }>(
                    "select household_preferences->'restock' as restock from public.households",
                );
                return row!.restock;
            }

            test("the switch, the day and the time save apart; a field left out stays", async () => {
                const on = await post(owner, RESTOCK, { restock_enabled: "1" });
                expect(on.status).toBe(303);
                expect(on.location).toBe(RESTOCK);
                const day = await post(owner, RESTOCK, {
                    restock_weekday: "3",
                });
                expect(day.status).toBe(303);
                const time = await post(owner, RESTOCK, {
                    restock_time: "07:30",
                });
                expect(time.status).toBe(303);
                const none = await post(owner, RESTOCK);
                expect(none.status).toBe(303);
                expect(await restock()).toMatchObject({
                    enabled: true,
                    weekday: 3,
                    time: "07:30",
                });
            });

            test("a time that is not HH:MM is refused on the page", async () => {
                const res = await post(owner, RESTOCK, {
                    restock_time: "25:00",
                });
                expect(res.status).toBe(400);
                expect(res.html).toContain("Enter a time as HH:MM, 24-hour.");
                const day = await post(owner, RESTOCK, {
                    restock_weekday: "9",
                });
                expect(day.status).toBe(400);
                expect(await restock()).toBeNull();
            });

            test("the page says when the last run was and what it added", async () => {
                await getCtx().sql.unsafe(
                    `update public.households set household_preferences = jsonb_set(coalesce(household_preferences, '{}'::jsonb), '{restock}', '{"enabled": true, "weekday": 2, "time": "08:00", "lastRunOn": "2026-11-30", "lastRunAdded": 3}'::jsonb)`,
                );
                const page = await app.request(`http://x${RESTOCK}`, {
                    headers: { cookie: await cookieOf(member) },
                });
                expect(page.status).toBe(200);
                expect(await page.text()).toContain(
                    "Last ran Nov 30 · added 3 usuals",
                );
            });

            test("a member reads it but cannot change it", async () => {
                const res = await post(member, RESTOCK, {
                    restock_enabled: "1",
                });
                expect(res.status).toBe(403);
                expect(await restock()).toBeNull();
            });
        });

        describe("Kitchen › Usuals", () => {
            const USUALS = "/kitchen/usuals";
            let kirkland: string;
            let store: string;

            beforeEach(async () => {
                kirkland = await seedFood(getCtx().sql, householdId, {
                    name: "Kirkland Eggs",
                });
                await getCtx()
                    .sql`update public.foods set generic_food_id = ${eggs} where id = ${kirkland}`;
                store = await seedGroceryStore(
                    getCtx().sql,
                    householdId,
                    "Main",
                );
            });

            async function food(id: string) {
                const [row] = await rows<Record<string, unknown>>(
                    `select name, generic_food_id::text as generic, usual_product_id::text as usual, usual_store_id::text as store, usual_amount::float8 as amount, usual_unit as unit, grams_per_ml::float8 as gpm, grams_per_each::float8 as gpe, restock_when_low as low, usual_added_at is not null as stamped, created_by::text as created_by from public.foods where id = '${id}'`,
                );
                return row!;
            }

            test("the sheet saves the product, store, amount, weights and when-low together", async () => {
                const res = await post(member, `${USUALS}/${eggs}`, {
                    product_food_id: kirkland,
                    usual_store_id: store,
                    usual_amount: "12",
                    usual_unit: "each",
                    restock_when_low_present: "1",
                    restock_when_low: "1",
                    weights_present: "1",
                    grams_per_ml: "",
                    grams_per_each: "55",
                    return_to: `${USUALS}?store=${store}`,
                });
                expect(res.status).toBe(303);
                expect(res.location).toBe(`${USUALS}?store=${store}`);
                // The store and amount go on the product that is the usual.
                expect(await food(kirkland)).toMatchObject({
                    store,
                    amount: 12,
                    unit: "each",
                });
                expect(await food(eggs)).toMatchObject({
                    usual: kirkland,
                    gpm: null,
                    gpe: 55,
                    low: true,
                });
                // A post without the markers leaves the weights and the switch.
                const plain = await post(member, `${USUALS}/${eggs}`, {
                    product_food_id: kirkland,
                    usual_store_id: store,
                    usual_amount: "12",
                    usual_unit: "each",
                });
                expect(plain.status).toBe(303);
                expect(plain.location).toBe(USUALS);
                expect(await food(eggs)).toMatchObject({ gpe: 55, low: true });
            });

            test("a sheet posted blank clears the store, amount, weights and when-low", async () => {
                const set = await post(member, `${USUALS}/${eggs}`, {
                    usual_store_id: store,
                    usual_amount: "12",
                    usual_unit: "each",
                    restock_when_low_present: "1",
                    restock_when_low: "1",
                    weights_present: "1",
                    grams_per_ml: "1.03",
                    grams_per_each: "55",
                });
                expect(set.status).toBe(303);
                expect(await food(eggs)).toMatchObject({
                    store,
                    amount: 12,
                    gpm: 1.03,
                    gpe: 55,
                    low: true,
                });
                // An unticked box posts nothing; its marker says it was there.
                const blank = await post(member, `${USUALS}/${eggs}`, {
                    usual_store_id: "",
                    usual_amount: "",
                    usual_unit: "",
                    restock_when_low_present: "1",
                    weights_present: "1",
                    grams_per_ml: "",
                    grams_per_each: "",
                });
                expect(blank.status).toBe(303);
                expect(await food(eggs)).toMatchObject({
                    store: null,
                    amount: null,
                    unit: null,
                    gpm: null,
                    gpe: null,
                    low: false,
                });
                // A low level of 0 is a level, not a blank.
                const zero = await post(
                    member,
                    `/kitchen/usuals/${eggs}/schedule`,
                    { restock_schedule: "weekly", restock_low_level: "0" },
                );
                expect(zero.status).toBe(303);
                expect(
                    await rows(
                        `select restock_schedule as schedule, restock_low_level::float8 as low from public.foods where id = '${eggs}'`,
                    ),
                ).toEqual([{ schedule: "weekly", low: 0 }]);
            });

            test("an amount without its unit keeps the sheet open", async () => {
                const res = await post(member, `${USUALS}/${eggs}`, {
                    product_food_id: kirkland,
                    usual_amount: "12",
                });
                expect(res.status).toBe(400);
                expect(res.html).toContain(
                    "Enter a usual amount with its unit.",
                );
                expect(await food(eggs)).toMatchObject({ usual: null });
            });

            test("a product is picked, typed by hand and taken off the list", async () => {
                const large = await seedFood(getCtx().sql, householdId, {
                    name: "Large Eggs",
                });
                const picked = await post(member, `${USUALS}/${eggs}/pick`, {
                    food_id: large,
                });
                expect(picked.status).toBe(303);
                expect(picked.location).toBe(`${USUALS}/${eggs}`);
                // The first product filed becomes the usual.
                expect(await food(eggs)).toMatchObject({ usual: large });
                expect(await food(large)).toMatchObject({ generic: eggs });
                const none = await post(member, `${USUALS}/${eggs}/pick`);
                expect(none.status).toBe(400);
                expect(none.html).toContain("Pick a food or scan a barcode.");
                const typed = await post(member, `${USUALS}/${eggs}/products`, {
                    name: "Farm eggs",
                    brand: "Hill",
                    calories: "140",
                    allergens: "eggs",
                });
                expect(typed.status).toBe(303);
                const [farm] = await rows<{ id: string }>(
                    "select id::text from public.foods where name = 'Farm eggs'",
                );
                expect(await food(farm!.id)).toMatchObject({
                    generic: eggs,
                    created_by: null,
                });
                expect(await food(eggs)).toMatchObject({ usual: large });
                const blank = await post(member, `${USUALS}/${eggs}/products`, {
                    name: " ",
                });
                expect(blank.status).toBe(400);
                expect(blank.html).toContain("Enter a food name.");
                const wrong = await post(
                    member,
                    `${USUALS}/${kirkland}/products/${large}/remove`,
                );
                expect(wrong.status).toBe(400);
                expect(wrong.html).toContain(
                    "That product is not on this food's list.",
                );
                const off = await post(
                    member,
                    `${USUALS}/${eggs}/products/${large}/remove`,
                );
                expect(off.status).toBe(303);
                expect(off.location).toBe(`${USUALS}/${eggs}`);
                expect(await food(large)).toMatchObject({ generic: null });
                expect(await food(eggs)).toMatchObject({ usual: null });
            });

            test("Type it adds a usual from its macros; a missing macro is refused", async () => {
                const form = {
                    name: "Oat  milk",
                    basis: "per_serving",
                    serving_amount: "250",
                    serving_unit: "ml",
                    calories: "120",
                    protein_g: "3",
                    carbs_g: "16",
                    fat_g: "5",
                    usual_store_id: store,
                    return_to: USUALS,
                };
                const missing = await post(member, `${USUALS}/add/manual`, {
                    ...form,
                    fat_g: "",
                });
                expect(missing.status).toBe(400);
                expect(missing.html).toContain("Enter the fat.");
                const res = await post(member, `${USUALS}/add/manual`, form);
                expect(res.status).toBe(303);
                expect(res.location).toBe(USUALS);
                const [oat] = await rows<{ id: string }>(
                    "select id::text from public.foods where name = 'Oat milk'",
                );
                expect(await food(oat!.id)).toMatchObject({
                    store,
                    stamped: true,
                    created_by: member,
                });
            });

            test("Search adds a plain food as it is; a usual is removed", async () => {
                const milk = await seedFood(getCtx().sql, householdId, {
                    name: "Milk",
                });
                const res = await post(member, `${USUALS}/add/product`, {
                    product_id: milk,
                    via: "search",
                    q: "milk",
                    return_to: USUALS,
                });
                expect(res.status).toBe(303);
                expect(await food(milk)).toMatchObject({ stamped: true });
                const gone = await post(member, `${USUALS}/${milk}/remove`, {
                    return_to: USUALS,
                });
                expect(gone.status).toBe(303);
                expect(await food(milk)).toMatchObject({ stamped: false });
                const branded = await post(member, `${USUALS}/add/product`, {
                    product_id: kirkland,
                    food_choice: "new",
                    new_food_name: " ",
                    scan_code: "96385074",
                    return_to: USUALS,
                });
                expect(branded.status).toBe(400);
                expect(branded.html).toContain("Name the new food.");
            });

            test("a scan that is not a barcode is refused in the sheet", async () => {
                const res = await app.request(
                    `http://x${USUALS}/add/barcode/12`,
                    { headers: { cookie: await cookieOf(member) } },
                );
                expect(res.status).toBe(400);
            });
        });

        describe("Kitchen › Restock schedule, search and the product page", () => {
            test("the Restock sheet saves the schedule; weeks without a count are refused", async () => {
                const store = await seedGroceryStore(
                    getCtx().sql,
                    householdId,
                    "Main",
                );
                const back = `/kitchen/usuals?store=${store}`;
                const res = await post(
                    member,
                    `/kitchen/usuals/${eggs}/schedule`,
                    {
                        restock_schedule: "every_n_weeks",
                        restock_every_weeks: "2",
                        restock_paused: "1",
                        restock_low_level: "3",
                        return_to: back,
                    },
                );
                expect(res.status).toBe(303);
                expect(res.location).toBe(`${back}&food=${eggs}`);
                const schedule = async () =>
                    (
                        await rows(
                            `select restock_schedule as schedule, restock_every_weeks as weeks, restock_paused as paused, restock_low_level::float8 as low from public.foods where id = '${eggs}'`,
                        )
                    )[0];
                expect(await schedule()).toEqual({
                    schedule: "every_n_weeks",
                    weeks: 2,
                    paused: true,
                    low: 3,
                });
                const refused = await post(
                    member,
                    `/kitchen/usuals/${eggs}/schedule`,
                    { restock_schedule: "every_n_weeks", return_to: back },
                );
                expect(refused.status).toBe(400);
                expect(refused.html).toContain(
                    "Enter how many weeks between restocks.",
                );
                // Unchecked and blank mean off and the default.
                const off = await post(
                    member,
                    `/kitchen/usuals/${eggs}/schedule`,
                    {
                        restock_schedule: "",
                    },
                );
                expect(off.status).toBe(303);
                expect(await schedule()).toEqual({
                    schedule: null,
                    weeks: null,
                    paused: false,
                    low: null,
                });
            });

            // oxlint-disable-next-line foodable/no-per-test-timeout -- the search also asks Open Food Facts, whose 8 s deadline (food_source.py) is past the suite's 5 s
            test("the food search answers the household's foods first", async () => {
                const res = await app.request(
                    "http://x/api/foods/search?q=eggs",
                    { headers: { cookie: await cookieOf(member) } },
                );
                expect(res.status).toBe(200);
                const { foods } = (await res.json()) as {
                    foods: { food_id?: string; name: string; source: string }[];
                };
                expect(foods[0]).toMatchObject({
                    food_id: eggs,
                    name: "Eggs",
                    source: "household",
                });
                const empty = await app.request(
                    "http://x/api/foods/search?q=",
                    {
                        headers: { cookie: await cookieOf(member) },
                    },
                );
                expect(await empty.json()).toEqual({ foods: [] });
                // The search also asks Open Food Facts, whose deadline is 8 s
                // (food_source.py), so the test waits past it.
            }, 15_000);

            test("Add to grocery list puts the food on the list; no store yet is refused", async () => {
                const none = await post(
                    member,
                    `/foods/${eggs}/add-to-grocery`,
                );
                expect(none.status).toBe(400);
                expect(none.html).toContain("Add a store");
                // A store made by the app, with its sections.
                await post(owner, "/settings/household/stores/add", {
                    name: "Main",
                });
                const [made] = await rows<{ id: string }>(
                    "select id::text from public.grocery_stores",
                );
                const store = made!.id;
                const res = await post(member, `/foods/${eggs}/add-to-grocery`);
                expect(res.status).toBe(303);
                expect(res.location).toBe(`/foods/${eggs}`);
                expect(
                    await rows(
                        "select food_id::text as food_id, store_id::text as store_id from public.grocery_lines",
                    ),
                ).toEqual([{ food_id: eggs, store_id: store }]);
                const gone = await post(
                    member,
                    `/foods/${crypto.randomUUID()}/add-to-grocery`,
                );
                expect(gone.status).toBe(404);
            });
        });

        describe("Settings › Saved", () => {
            const ITEMS = "/settings/household/items";
            let milk: string;
            let large: string;

            beforeEach(async () => {
                milk = await seedFood(getCtx().sql, householdId, {
                    name: "Milk",
                });
                large = await seedFood(getCtx().sql, householdId, {
                    name: "Large Eggs",
                });
            });

            async function food(id: string) {
                const [row] = await rows<Record<string, unknown>>(
                    `select name, brand, calories::float8 as calories, archived_at is not null as archived, generic_food_id::text as generic from public.foods where id = '${id}'`,
                );
                return row!;
            }

            const form = {
                name: "Big eggs",
                brand: "Hill",
                default_unit: "g",
                calories: "150",
                alias_lines: "jumbo eggs",
            };

            test("the edit sheet saves the food; a taken name or no name keeps it open", async () => {
                const res = await post(member, `${ITEMS}/${large}`, {
                    ...form,
                    generic_food_id: eggs,
                });
                expect(res.status).toBe(303);
                expect(res.location).toBe("/settings/saved");
                expect(await food(large)).toEqual({
                    name: "Big eggs",
                    brand: "Hill",
                    calories: 150,
                    archived: false,
                    generic: eggs,
                });
                expect(
                    await rows(
                        `select alias from public.food_aliases where food_id = '${large}'`,
                    ),
                ).toEqual([{ alias: "jumbo eggs" }]);
                const taken = await post(member, `${ITEMS}/${large}`, {
                    ...form,
                    name: "Milk",
                    brand: "",
                });
                expect(taken.status).toBe(400);
                expect(taken.html).toContain("That food already exists.");
                // A post without the form's fields is refused, not a blank save.
                const empty = await post(member, `${ITEMS}/${large}`);
                expect(empty.status).toBe(400);
                expect(empty.html).toContain("Enter a food name.");
                const junk = await post(member, `${ITEMS}/${large}`, {
                    ...form,
                    calories: "lots",
                });
                expect(junk.status).toBe(400);
                expect(junk.html).toContain(
                    "Nutrition values cannot be negative.",
                );
                expect(await food(large)).toMatchObject({
                    name: "Big eggs",
                    calories: 150,
                });
            });

            test("an edit linking a food that is not a uuid says Unknown food. in place", async () => {
                for (const key of ["generic_food_id", "usual_product_id"]) {
                    const res = await post(member, `${ITEMS}/${large}`, {
                        ...form,
                        [key]: "abc",
                    });
                    expect(res.status).toBe(400);
                    expect(res.html).toContain("Unknown food.");
                    expect(res.html).not.toContain("Something went wrong");
                }
                expect(await food(large)).toMatchObject({
                    name: "Large Eggs",
                    generic: null,
                });
            });

            test("an edit that unticks every allergen, empties the aliases and blanks a nutrient clears them", async () => {
                const set = await post(member, `${ITEMS}/${large}`, {
                    ...form,
                    protein_g: "13",
                    allergens: "milk",
                });
                expect(set.status).toBe(303);
                const before = await rows(
                    `select allergens, protein_g::float8 as protein_g from public.foods where id = '${large}'`,
                );
                expect(before).toEqual([
                    { allergens: ["milk"], protein_g: 13 },
                ]);
                // The sheet posts no `allergens` when none is ticked, an empty
                // alias box, and an empty field for a nutrient cleared.
                const cleared = await post(member, `${ITEMS}/${large}`, {
                    ...form,
                    alias_lines: "",
                    protein_g: "",
                    calories: "0",
                });
                expect(cleared.status).toBe(303);
                expect(cleared.location).toBe("/settings/saved");
                expect(
                    await rows(
                        `select allergens, protein_g::float8 as protein_g, calories::float8 as calories from public.foods where id = '${large}'`,
                    ),
                ).toEqual([{ allergens: [], protein_g: null, calories: 0 }]);
                expect(
                    await rows(
                        `select alias from public.food_aliases where food_id = '${large}'`,
                    ),
                ).toEqual([]);
            });

            test("archive and merge; a merge without Keep is refused", async () => {
                const archived = await post(member, `${ITEMS}/${milk}/archive`);
                expect(archived.status).toBe(303);
                expect(archived.location).toBe("/settings/saved");
                expect(await food(milk)).toMatchObject({ archived: true });
                const noKeep = await post(member, `${ITEMS}/merge`, {
                    keep_id: "",
                    drop_id: large,
                });
                expect(noKeep.status).toBe(400);
                expect(noKeep.html).toContain("Choose the food to keep.");
                const same = await post(member, `${ITEMS}/merge`, {
                    keep_id: eggs,
                    drop_id: eggs,
                });
                expect(same.status).toBe(400);
                expect(same.html).toContain(
                    "Pick two different foods to merge.",
                );
                const merged = await post(member, `${ITEMS}/merge`, {
                    keep_id: eggs,
                    drop_id: large,
                });
                expect(merged.status).toBe(303);
                expect(merged.location).toBe("/settings/saved");
                expect(await food(large)).toMatchObject({ archived: true });
                expect(
                    await rows(
                        `select alias from public.food_aliases where food_id = '${eggs}'`,
                    ),
                ).toEqual([{ alias: "large eggs" }]);
            });

            test("the list shows the live foods and finds by words", async () => {
                const page = await app.request(
                    "http://x/settings/saved?q=milk",
                    {
                        headers: { cookie: await cookieOf(member) },
                    },
                );
                expect(page.status).toBe(200);
                const html = await page.text();
                expect(html).toContain("Milk");
                expect(html).not.toContain("Large Eggs");
            });
        });

        describe("The product page, barcodes, Possible duplicates and Saved bulk delete", () => {
            const DUPES = "/settings/saved/duplicates";

            async function get(userId: string, path: string) {
                return answer(
                    await app.request(`http://x${path}`, {
                        headers: { cookie: await cookieOf(userId) },
                    }),
                );
            }

            /** Open Food Facts off for this household: no test reaches it. */
            async function offlineLookups(): Promise<void> {
                await getCtx()
                    .sql`insert into public.feature_flag_values (household_id, name, value) values (${householdId}, 'off-lookups', 'false'::jsonb)`;
            }

            test("the product page shows the stock and the score, and 404s what it cannot open", async () => {
                await getCtx()
                    .sql`update public.foods set nutriscore_grade = 'a', nova_group = 1, ecoscore_grade = 'b', traces_tags = array['en:peanuts'], off_quality_fetched_at = now() where id = ${eggs}`;
                await getCtx()
                    .sql`insert into public.member_allergens (household_id, user_id, allergen) values (${householdId}, ${member}, 'peanut')`;
                await addEggs("6");
                const page = await get(owner, `/foods/${eggs}`);
                expect(page.status).toBe(200);
                expect(page.html).toContain("In the fridge");
                expect(page.html).toContain("fd-score-card__num");
                expect(page.html).toContain("May contain peanut");
                for (const id of [crypto.randomUUID(), "not-an-id"]) {
                    expect((await get(owner, `/foods/${id}`)).status).toBe(404);
                }
            });

            test("a code nobody knows offers to name it; a code that is not one is refused", async () => {
                await offlineLookups();
                const before = await rows("select id from public.foods");
                const unknown = await get(
                    member,
                    "/foods/by-barcode/0000-0000-00000",
                );
                expect(unknown.status).toBe(200);
                expect(unknown.html).toContain("Not in Open Food Facts yet");
                expect(unknown.html).toContain(
                    'action="/foods/by-barcode/0000000000000"',
                );
                const bad = await get(member, "/foods/by-barcode/12");
                expect(bad.status).toBe(400);
                expect(bad.html).toContain("Enter 8–14 digits");
                expect(await rows("select id from public.foods")).toEqual(
                    before,
                );
            });

            test("naming an unknown code files it under the food; a blank name is refused", async () => {
                const blank = await post(member, "/foods/by-barcode/00000012", {
                    name: " ",
                });
                expect(blank.status).toBe(400);
                expect(blank.html).toContain("Enter a food name.");
                expect(blank.html).toContain("Not in Open Food Facts yet");
                const named = await post(member, "/foods/by-barcode/00000012", {
                    name: "eggs",
                });
                expect(named.status).toBe(303);
                expect(named.location).toBe(`/foods/${eggs}`);
                // The code names Eggs now, whatever name comes with it.
                const again = await post(member, "/foods/by-barcode/00000012", {
                    name: "Tea",
                });
                expect(again.location).toBe(`/foods/${eggs}`);
                expect(
                    await rows(
                        "select barcode, food_id::text as food_id from public.food_barcodes",
                    ),
                ).toEqual([{ barcode: "00000012", food_id: eggs }]);
                expect(
                    await rows("select name from public.foods order by name"),
                ).toEqual([{ name: "Eggs" }]);
            });

            test("any member keeps a pair separate; a pair that is not suggested is refused", async () => {
                const large = await seedFood(getCtx().sql, householdId, {
                    name: "Large Eggs",
                });
                const milk = await seedFood(getCtx().sql, householdId, {
                    name: "Milk",
                });
                const list = await get(member, DUPES);
                expect(list.status).toBe(200);
                expect(list.html).toContain("Large Eggs");
                const [subject, related] = [eggs, large].sort();
                const stray = await post(
                    member,
                    "/settings/household/possible-duplicates/keep-separate",
                    { subject_id: milk, related_id: eggs, back: DUPES },
                );
                expect(stray.status).toBe(400);
                expect(stray.html).toContain(
                    "That notice is not open for this household.",
                );
                const kept = await post(
                    member,
                    "/settings/household/possible-duplicates/keep-separate",
                    { subject_id: subject!, related_id: related!, back: DUPES },
                );
                expect(kept.status).toBe(303);
                expect(kept.location).toBe(DUPES);
                expect(
                    await rows(
                        "select code, subject_id::text as subject_id, dismissed_by::text as dismissed_by from public.notice_dismissals",
                    ),
                ).toEqual([
                    {
                        code: "food.possible_duplicate",
                        subject_id: subject,
                        dismissed_by: member,
                    },
                ]);
                const compare = await get(member, `${DUPES}/${eggs}/${large}`);
                expect(compare.status).toBe(404);
            });

            test("merging a pair moves its stock and ledger onto the kept food; a keep outside the pair is refused", async () => {
                const large = await seedFood(getCtx().sql, householdId, {
                    name: "Large Eggs",
                });
                const added = await post(member, "/kitchen/fridge/items", {
                    location_id: fridgeId,
                    kind: "food",
                    food_id: large,
                    qty_amount: "4",
                    qty_unit: "g",
                });
                expect(added.status).toBe(303);
                const compare = `${DUPES}/${eggs}/${large}`;
                const outside = await post(
                    member,
                    "/settings/household/possible-duplicates/merge",
                    {
                        food_a: eggs,
                        food_b: large,
                        keep_id: crypto.randomUUID(),
                        back: compare,
                    },
                );
                expect(outside.status).toBe(400);
                expect(outside.html).toContain(
                    "Keep must be one of the two foods in this pair.",
                );
                const merged = await post(
                    member,
                    "/settings/household/possible-duplicates/merge",
                    {
                        food_a: eggs,
                        food_b: large,
                        keep_id: eggs,
                        back: compare,
                    },
                );
                expect(merged.status).toBe(303);
                expect(merged.location).toBe(DUPES);
                expect(
                    await rows(
                        "select name, archived_at is not null as archived from public.foods order by name",
                    ),
                ).toEqual([
                    { name: "Eggs", archived: false },
                    { name: "Large Eggs", archived: true },
                ]);
                expect(
                    await rows(
                        "select distinct food_id::text as food_id from public.fridge_items",
                    ),
                ).toEqual([{ food_id: eggs }]);
                expect(
                    await rows(
                        "select distinct food_id::text as food_id from public.stock_movements",
                    ),
                ).toEqual([{ food_id: eggs }]);
                await ledgerWhole();
                // A second tab's merge finds the dropped food gone.
                const again = await post(
                    member,
                    "/settings/household/possible-duplicates/merge",
                    { food_a: eggs, food_b: large, keep_id: eggs, back: DUPES },
                );
                expect(again.status).toBe(400);
                expect(again.html).toContain("Unknown food.");
            });

            test("a pair merge posted empty asks for two different foods", async () => {
                const res = await post(
                    member,
                    "/settings/household/possible-duplicates/merge",
                );
                expect(res.status).toBe(400);
                expect(res.html).toContain(
                    "Pick two different foods to merge.",
                );
            });

            test("Saved deletes the ticked foods at once; a bad selection writes nothing", async () => {
                const milk = await seedFood(getCtx().sql, householdId, {
                    name: "Milk",
                });
                const send = async (form: [string, string][]) =>
                    answer(
                        await app.request(
                            "http://x/settings/saved/bulk/delete",
                            {
                                method: "POST",
                                headers: {
                                    ...FORM,
                                    cookie: await cookieOf(member),
                                },
                                body: new URLSearchParams(form).toString(),
                            },
                        ),
                    );
                const bad = await send([
                    ["food_ids[]", milk],
                    ["food_ids[]", "nope"],
                ]);
                expect(bad.status).toBe(400);
                expect(bad.html).toContain("That selection is not valid.");
                const none = await send([["return_to", "/settings/saved"]]);
                expect(none.status).toBe(400);
                expect(none.html).toContain("Select at least one item.");
                expect(
                    await rows(
                        "select count(*)::int as n from public.foods where archived_at is not null",
                    ),
                ).toEqual([{ n: 0 }]);
                const done = await send([
                    ["food_ids[]", milk],
                    ["food_ids[]", eggs],
                    ["return_to", "/settings/saved?q=milk"],
                ]);
                expect(done.status).toBe(303);
                expect(done.location).toBe("/settings/saved?q=milk");
                expect(
                    await rows(
                        "select name from public.foods where archived_at is not null order by name",
                    ),
                ).toEqual([{ name: "Eggs" }, { name: "Milk" }]);
                // A double submit finds nothing left to do: the same 303.
                const repeat = await send([
                    ["food_ids[]", milk],
                    ["food_ids[]", eggs],
                ]);
                expect(repeat.status).toBe(303);
            });

            test("a Saved bulk delete that loses a lock race says try again in place", async () => {
                // Another session holds one of the two foods, the delete locks the
                // other and waits for it, then that session wants the first: a
                // deadlock the delete loses (it waited first), which the api
                // answers 409 and the form shows in place, never a gate page.
                const { sql, pg } = getCtx();
                const milk = await seedFood(sql, householdId, { name: "Milk" });
                const [low, high] = [eggs, milk].sort();
                const cookie = await cookieOf(member);
                let res: Answer | undefined;
                // Its own connection: the test's pool is the web's too.
                const other = new SQL(pg.url);
                await other.begin(async (tx) => {
                    await tx`select 1 from public.foods where id = ${high} for update`;
                    const sent = Promise.resolve(
                        app.request("http://x/settings/saved/bulk/delete", {
                            method: "POST",
                            headers: { ...FORM, cookie },
                            body: new URLSearchParams([
                                ["food_ids[]", eggs],
                                ["food_ids[]", milk],
                                ["return_to", "/settings/saved"],
                            ]).toString(),
                        }),
                    ).then(answer);
                    // Until the delete waits for the food this session holds.
                    let waiting = 0;
                    while (waiting === 0) {
                        const [row] = await sql`
                            select count(*)::int as n from pg_stat_activity
                            where datname = current_database()
                            and wait_event_type = 'Lock'`;
                        waiting = row.n;
                    }
                    await tx`select 1 from public.foods where id = ${low} for update`;
                    res = await sent;
                });
                await other.close();
                expect(res?.status).toBe(400);
                expect(res?.html).toContain(
                    "Someone else changed this at the same time. Try again.",
                );
                expect(
                    await rows(
                        "select count(*)::int as n from public.foods where archived_at is not null",
                    ),
                ).toEqual([{ n: 0 }]);
            });
        });

        describe("ids that are not uuids", () => {
            /** The status, the redirect and the words, with no schema text. */
            async function said(
                path: string,
                form: Record<string, string> = {},
                words?: string,
            ) {
                const res = await post(owner, path, form);
                expect(res.html).not.toContain("Input should");
                expect(res.html).not.toContain("Too small");
                if (words) expect(res.html).toContain(words);
                return [res.status, res.location];
            }

            test("each Kitchen form answers as for a row that is gone, as c3cb1483 did", async () => {
                const store = await seedGroceryStore(
                    getCtx().sql,
                    householdId,
                    "Main",
                );
                await otherSection(store);
                const item = await addEggs("6");
                const line = await post(owner, "/kitchen/groceries/lines", {
                    kind: "food",
                    food_id: eggs,
                    store_id: store,
                    qty_amount: "6",
                    qty_unit: "g",
                });
                expect(line.status).toBe(303);
                const [made] = await rows<{ id: string }>(
                    "select id::text from public.grocery_lines",
                );
                const lineId = made!.id;
                const S = "/settings/household/stores";
                const P = "/settings/household/places";
                const FRIDGE = "/kitchen/fridge/items";
                const LINES = "/kitchen/groceries/lines";
                const add = { kind: "food", qty_amount: "1", qty_unit: "g" };
                // QA's four.
                expect(
                    await said(`${FRIDGE}/zzz/eat`, {}, "Unknown fridge item."),
                ).toEqual([400, null]);
                expect(await said(`${LINES}/abc/check`)).toEqual([
                    303,
                    "/kitchen/groceries",
                ]);
                expect(
                    await said(
                        `${S}/abc/rename`,
                        { name: "X" },
                        "Unknown store.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        `${P}/add`,
                        { name: "" },
                        "Enter a location name.",
                    ),
                ).toEqual([400, null]);
                // The fridge.
                const gone = "That item is no longer in the fridge.";
                expect(
                    await said(
                        `${FRIDGE}/zzz`,
                        { qty_amount: "4", qty_unit: "g" },
                        gone,
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        `${FRIDGE}/${item}`,
                        { qty_amount: "4", qty_unit: "g", location_id: "abc" },
                        "Unknown location.",
                    ),
                ).toEqual([400, null]);
                expect(await said(`${FRIDGE}/zzz/delete`, {}, gone)).toEqual([
                    400,
                    null,
                ]);
                expect(
                    await said(
                        `${FRIDGE}/zzz/discard`,
                        {},
                        "Unknown fridge item.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        `${FRIDGE}/zzz/freeze`,
                        {},
                        "Unknown fridge item.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(`${FRIDGE}/zzz/add-to-grocery`, {}, gone),
                ).toEqual([400, null]);
                expect(
                    await said(
                        FRIDGE,
                        { ...add, location_id: "abc", food_id: eggs },
                        "Unknown location.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        FRIDGE,
                        { ...add, location_id: fridgeId, food_id: "abc" },
                        "Unknown food.",
                    ),
                ).toEqual([400, null]);
                // The groceries.
                expect(
                    await said(
                        `${LINES}/abc/put-away`,
                        {},
                        "Unknown grocery line.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        `${LINES}/${lineId}/put-away`,
                        { location_id: "abc" },
                        "Unknown location.",
                    ),
                ).toEqual([400, null]);
                expect(await said(`${LINES}/abc/edit`, { note: "x" })).toEqual([
                    303,
                    "/kitchen/groceries",
                ]);
                expect(
                    await said(
                        `${LINES}/${lineId}/edit`,
                        { store_id: "abc" },
                        "Unknown store.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        LINES,
                        { ...add, store_id: "abc", food_id: eggs },
                        "Unknown store.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        LINES,
                        { ...add, store_id: store, food_id: "abc" },
                        "Unknown food.",
                    ),
                ).toEqual([400, null]);
                // c3cb1483 ignored a section it could not read.
                expect(
                    await said(LINES, {
                        ...add,
                        store_id: store,
                        section_id: "abc",
                        food_id: eggs,
                    }),
                ).toEqual([303, "/kitchen/groceries"]);
                // c3cb1483 answered 500 here: now the plain 404.
                expect(await said(`${LINES}/abc/delete`)).toEqual([404, null]);
                // The stores and places.
                expect(
                    await said(`${S}/abc/delete`, {}, "Unknown store."),
                ).toEqual([400, null]);
                expect(
                    await said(
                        `${S}/abc/sections`,
                        { name: "X" },
                        "Unknown store.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        `${S}/abc/sections/order`,
                        { move: "abc:up" },
                        "Unknown store.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        `${S}/abc/rules/add`,
                        { body: "X" },
                        "Unknown store.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        `${S}/${store}/sections/abc/rename`,
                        { name: "X" },
                        "Unknown section.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        `${S}/${store}/sections/abc/visibility`,
                        { hidden: "1" },
                        "Unknown section.",
                    ),
                ).toEqual([400, null]);
                expect(
                    await said(
                        `${P}/abc/remove`,
                        {},
                        "That place is already gone.",
                    ),
                ).toEqual([400, null]);
                // Nothing was written but the section-less line.
                expect(
                    await rows(
                        "select count(*)::int as n from public.grocery_lines",
                    ),
                ).toEqual([{ n: 2 }]);
                await ledgerWhole();
            });
        });
    },
);
