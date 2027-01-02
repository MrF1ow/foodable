// Kitchen › Usuals' Add sheet through the web in front of the real api, on a
// test database: Scan (from a canned Open Food Facts, never the network) and
// its "What is it?" step, Search, Type it, and Remove; and the product page
// (`/foods/:id`, `/foods/by-barcode/:code`), a usual's product list, and the
// fridge's add-by-barcode and Add to grocery list beside it.
import { afterAll, beforeEach, describe, expect, test } from "bun:test";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { SQL } from "bun";
import { describeDb, realApiAvailable } from "../support/db.js";
import {
    seedFridgeItem,
    seedFridgeLocation,
    seedGroceryLine,
    seedGroceryStore,
    seedHousehold,
} from "../support/fixtures.js";
import { useRealApi } from "../support/web-db.js";
import type { WebDb } from "../support/web-db.js";
import {
    decodeToastFlash,
    readToastCookie,
    TOAST_COOKIE,
} from "../../src/web/components/toast.js";
import { PRODUCT_DEFAULT_BACK } from "../../src/web/pages/v2/product.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../src/index.js");

const FORM = "application/x-www-form-urlencoded";
const HALF_CODE = "0193968379117";
const SECOND_PACK = "0193968379124";
const UNBRANDED = "0000000012345";
const BROKEN = "0000000077777";
const FILED = "0123456789012";

// The copy is loaded once, when the api starts, from this folder. A test that
// needs a product upserts it after truncateAll, which empties the copy.
const offDir = mkdtempSync(join(tmpdir(), "foodable-off-usuals-"));
writeFileSync(
    join(offDir, "search.json"),
    JSON.stringify({ count: 0, products: [] }),
);
let copySql: SQL | null = null;

/** The copy's key for a barcode, the same rule as ``food_source.off_key``. */
function offKey(barcode: string): string {
    const digits = barcode.replace(/^0+/, "") || "0";
    const padded = digits.padStart(13, "0");
    if (padded.startsWith("00000")) return padded.slice(-8);
    return padded;
}

async function cannedProduct(code: string, name: string, brand: string | null) {
    const product = {
        code,
        product_name: name,
        ...(brand ? { brands: brand } : {}),
        serving_size: "170 g",
        serving_quantity: 170,
        nutriments: {
            "energy-kcal_100g": 59,
            proteins_100g: 10,
            carbohydrates_100g: 4,
            fat_100g: 0.4,
        },
    };
    if (!copySql) throw new Error("the copy has no database");
    await copySql`
        insert into public.off_products (code, product, last_modified_t)
        values (${offKey(code)}, ${JSON.stringify(product)}::jsonb, 0)
        on conflict (code) do update set product = excluded.product
    `;
    await copySql`
        insert into public.off_sync_state (id, region, ready)
        values (1, 'us', true)
        on conflict (id) do update set ready = true, region = excluded.region
    `;
}
afterAll(() => rmSync(offDir, { recursive: true, force: true }));

function toastOf(res: Response) {
    const cookie = res.headers
        .getSetCookie()
        .map((h) => h.split(";")[0] ?? "")
        .find((h) => h.startsWith(`${TOAST_COOKIE}=`));
    return cookie ? decodeToastFlash(readToastCookie(cookie) ?? "") : null;
}

type FoodRow = {
    id: string;
    name: string;
    brand: string | null;
    generic_food_id: string | null;
    usual_product_id: string | null;
    usual_added_at: Date | null;
    usual_store_id: string | null;
    usual_amount: number | null;
    usual_unit: string | null;
    calories: number | null;
    protein_g: number | null;
    carbs_g: number | null;
    fat_g: number | null;
    nutrition_basis: string | null;
    archived_at: Date | null;
};

function kitchen(
    getCtx: () => { sql: SQL; truncateAll: () => Promise<void> },
    web: WebDb,
) {
    const k = { owner: "", householdId: "" };
    const sql = () => getCtx().sql;

    beforeEach(async () => {
        await getCtx().truncateAll();
        const seeded = await seedHousehold(sql());
        k.owner = seeded.userId;
        k.householdId = seeded.householdId;
    });

    async function get(path: string) {
        return app.request(`http://x${path}`, {
            headers: { cookie: await web.cookieOf(k.owner) },
        });
    }
    async function post(path: string, params: Record<string, string>) {
        return app.request(`http://x${path}`, {
            method: "POST",
            headers: {
                cookie: await web.cookieOf(k.owner),
                "content-type": FORM,
            },
            body: new URLSearchParams(params).toString(),
        });
    }
    async function food(
        name: string,
        opts: {
            brand?: string;
            genericFoodId?: string;
            calories?: number;
            basis?: string;
        } = {},
    ): Promise<string> {
        const id = crypto.randomUUID();
        await sql()`
            insert into public.foods (
                id, household_id, kind, name, normalized_name, brand,
                generic_food_id, calories, protein_g, carbs_g, fat_g,
                nutrition_basis, default_unit, allergens
            ) values (
                ${id}, ${k.householdId}, 'food', ${name}, ${name.toLowerCase()},
                ${opts.brand ?? null}, ${opts.genericFoodId ?? null},
                ${opts.calories ?? null},
                ${opts.calories == null ? null : 3},
                ${opts.calories == null ? null : 12},
                ${opts.calories == null ? null : 4},
                ${opts.basis ?? null}, 'g', ${sql().array([], "text")}
            )
        `;
        return id;
    }
    async function barcode(code: string, foodId: string) {
        await sql()`
            insert into public.food_barcodes (household_id, barcode, food_id)
            values (${k.householdId}, ${code}, ${foodId})
        `;
    }
    async function barcodeFood(code: string): Promise<string | null> {
        const rows = await sql()`
            select food_id::text as id from public.food_barcodes
            where household_id = ${k.householdId} and barcode = ${code}
        `;
        return rows[0]?.id ?? null;
    }
    async function foods(): Promise<FoodRow[]> {
        const rows = await sql()`
            select id::text as id, name, brand,
                generic_food_id::text as generic_food_id,
                usual_product_id::text as usual_product_id, usual_added_at,
                usual_store_id::text as usual_store_id,
                usual_amount::float8 as usual_amount, usual_unit,
                calories::float8 as calories, protein_g::float8 as protein_g,
                carbs_g::float8 as carbs_g, fat_g::float8 as fat_g,
                nutrition_basis, archived_at
            from public.foods where household_id = ${k.householdId}
            order by name
        `;
        return [...rows];
    }
    async function row(id: string): Promise<FoodRow> {
        return (await foods()).find((f) => f.id === id)!;
    }
    return { k, get, post, food, barcode, barcodeFood, foods, row };
}

const HAND_FIELDS = {
    name: "Oat milk",
    basis: "per_100ml",
    calories: "45",
    protein_g: "1",
    carbs_g: "6.5",
    fat_g: "1.5",
    return_to: "/kitchen/usuals",
};

describeDb(
    realApiAvailable,
    "Kitchen › Usuals › Add, with online lookups on",
    (getCtx) => {
        const web = useRealApi(getCtx, {
            env: {
                FOODABLE_PARITY_RUN: "1",
                FOODABLE_PARITY_OFF_DIR: offDir,
                OFF_USER_AGENT: "Foodable (test@example.invalid)",
            },
        });
        const t = kitchen(getCtx, web);
        beforeEach(async () => {
            copySql = getCtx().sql;
            await copySql`
                insert into public.off_sync_state (id, region, ready)
                values (1, 'us', true)
                on conflict (id) do update set ready = true, region = excluded.region
            `;
        });

        async function eggsCatalog() {
            const eggs = await t.food("Eggs");
            const kirkland = await t.food("Kirkland Large Eggs", {
                brand: "Kirkland",
                genericFoodId: eggs,
                calories: 140,
            });
            return { eggs, kirkland };
        }
        /**
         * Scans HALF_CODE (a Kirkland "Heavy Cream"), which writes nothing, and
         * returns the fields What is it? posts for it.
         */
        async function scannedCream() {
            await cannedProduct(HALF_CODE, "Heavy Cream", "Kirkland");
            const res = await t.get(`/kitchen/usuals/add/barcode/${HALF_CODE}`);
            expect(res.status).toBe(200);
            const html = await res.text();
            expect(html).toContain('name="product_id" value=""');
            expect(html).toContain(`name="scan_code" value="${HALF_CODE}"`);
            expect(await kirkland()).toBeUndefined();
            return { product_id: "", scan_code: HALF_CODE };
        }
        /** The Kirkland product row, once confirming made it. */
        async function kirkland(): Promise<string | undefined> {
            return (await t.foods()).find((f) => f.brand === "Kirkland")?.id;
        }

        describe("Scan", () => {
            test("a product the household already filed shows What is it? with its food preselected", async () => {
                const { eggs, kirkland } = await eggsCatalog();
                await t.barcode(FILED, kirkland);
                const res = await t.get(`/kitchen/usuals/add/barcode/${FILED}`);
                expect(res.status).toBe(200);
                const html = await res.text();
                expect(html).toContain("What is it?");
                expect(html).toContain("Kirkland Large Eggs");
                expect(html).toContain(`name="product_id" value="${kirkland}"`);
                expect(html).toMatch(
                    new RegExp(`name="food_choice" value="${eggs}" checked`),
                );
                expect(html).toContain("data-sheet-open-on-load");
            });

            test("an Open Food Facts product offers the matching food and writes nothing", async () => {
                const cream = await t.food("Cream");
                const flour = await t.food("Flour");
                await cannedProduct(HALF_CODE, "Heavy Cream", "Kirkland");
                const res = await t.get(
                    `/kitchen/usuals/add/barcode/${HALF_CODE}`,
                );
                expect(res.status).toBe(200);
                const html = await res.text();
                expect(html).toContain("What is it?");
                expect(html).toMatch(
                    new RegExp(`name="food_choice" value="${cream}" checked`),
                );
                const scan = html.slice(
                    html.indexOf('data-fd-usual-add-panel="scan"'),
                    html.indexOf('data-fd-usual-add-panel="search"'),
                );
                expect(scan).not.toContain(
                    `name="food_choice" value="${flour}"`,
                );
                expect(scan).toContain('name="product_id" value=""');
                const rows = await t.foods();
                expect(rows.map((f) => f.id).sort()).toEqual(
                    [cream, flour].sort(),
                );
                expect(rows.every((f) => f.usual_added_at == null)).toBe(true);
                expect(await t.barcodeFood(HALF_CODE)).toBeNull();
            });

            test("with no matching food it pre-fills a new name without the brand", async () => {
                await cannedProduct(
                    HALF_CODE,
                    "Kirkland Heavy Cream",
                    "Kirkland",
                );
                const html = await (
                    await t.get(`/kitchen/usuals/add/barcode/${HALF_CODE}`)
                ).text();
                expect(html).toMatch(/name="food_choice" value="new" checked/);
                expect(html).toMatch(
                    /name="new_food_name"[^>]*value="Heavy Cream"/,
                );
            });

            test("a product named like a food you have is a product row, offered under that food", async () => {
                const half = await t.food("Half & half");
                await cannedProduct(HALF_CODE, "Half & Half", "Member's Mark");
                const res = await t.get(
                    `/kitchen/usuals/add/barcode/${HALF_CODE}`,
                );
                expect(res.status).toBe(200);
                const html = await res.text();
                expect(html).toContain('name="product_id" value=""');
                expect(html).toMatch(
                    new RegExp(`name="food_choice" value="${half}" checked`),
                );
                expect(await t.barcodeFood(HALF_CODE)).toBeNull();
                const confirmed = await t.post("/kitchen/usuals/add/product", {
                    product_id: "",
                    scan_code: HALF_CODE,
                    food_choice: half,
                    return_to: "/kitchen/usuals",
                });
                expect(confirmed.status).toBe(303);
                const product = (await t.foods()).find(
                    (f) => f.brand === "Member's Mark",
                )!;
                expect(product.name).toBe("Half & Half");
                expect(product.id).not.toBe(half);
                expect(await t.barcodeFood(HALF_CODE)).toBe(product.id);
                const [plain] = await getCtx().sql`
                select off_source_id, nutrition_source from public.foods where id = ${half}
            `;
                expect(plain.off_source_id).toBeNull();
                expect(plain.nutrition_source).not.toBe("openfoodfacts");
                expect((await t.row(product.id)).generic_food_id).toBe(half);
                const plainNow = await t.row(half);
                expect(plainNow.usual_product_id).toBe(product.id);
                expect(plainNow.usual_added_at).toBeNull();
            });

            test("What is it? never offers another brand's product", async () => {
                const cream = await t.food("Cream");
                const other = await t.food("Heavy Cream", {
                    brand: "Organic Valley",
                });
                await getCtx().sql`
                update public.foods set off_source_id = '0093966000016' where id = ${other}
            `;
                await cannedProduct(HALF_CODE, "Heavy Cream", "Kirkland");
                const html = await (
                    await t.get(`/kitchen/usuals/add/barcode/${HALF_CODE}`)
                ).text();
                expect(html).toMatch(
                    new RegExp(`name="food_choice" value="${cream}" checked`),
                );
                expect(html).not.toContain(
                    `name="food_choice" value="${other}"`,
                );
            });

            test("the Find box searches plain foods for the scanned product", async () => {
                await cannedProduct(HALF_CODE, "Heavy Cream", "Kirkland");
                const cream = await t.food("Whipping cream");
                const html = await (
                    await t.get(
                        `/kitchen/usuals/add/barcode/${HALF_CODE}?fq=whipping`,
                    )
                ).text();
                expect(html).toContain('value="whipping"');
                expect(html).toContain(`value="${cream}"`);
            });

            test("a plain food typed in earlier is added as it is", async () => {
                const typed = await t.food("Oat milk");
                await t.barcode(FILED, typed);
                const html = await (
                    await t.get(`/kitchen/usuals/add/barcode/${FILED}`)
                ).text();
                expect(html).toContain("added as it is");
                const res = await t.post("/kitchen/usuals/add/product", {
                    product_id: typed,
                    return_to: "/kitchen/usuals",
                });
                expect(res.status).toBe(303);
                expect((await t.row(typed)).usual_added_at).not.toBeNull();
            });

            test("a miss lands on Type it with the barcode carried", async () => {
                const res = await t.get(`/kitchen/usuals/add/barcode/${FILED}`);
                expect(res.status).toBe(200);
                const html = await res.text();
                expect(html).toContain("No product found for this barcode.");
                expect(html).toContain(`name="barcode" value="${FILED}"`);
                expect(html).not.toMatch(
                    /data-fd-usual-add-panel="type"[^>]*hidden/,
                );
                expect(html).toMatch(
                    /data-fd-usual-add-panel="search"[^>]*hidden/,
                );
            });

            test("a code the copy does not have lands on Type it", async () => {
                const html = await (
                    await t.get(`/kitchen/usuals/add/barcode/${BROKEN}`)
                ).text();
                expect(html).toContain("No product found for this barcode.");
                expect(html).toContain(`name="barcode" value="${BROKEN}"`);
            });

            test("an invalid code answers 400 in the Scan tab", async () => {
                const res = await t.get("/kitchen/usuals/add/barcode/123");
                expect(res.status).toBe(400);
                const html = await res.text();
                expect(html).toContain("isn't a barcode");
                expect(html).toContain("data-sheet-open-on-load");
            });

            test("a second pack size of a branded product opens What is it? on the same row", async () => {
                await cannedProduct(HALF_CODE, "Half & Half", "Member's Mark");
                await cannedProduct(
                    SECOND_PACK,
                    "Half & Half",
                    "Member's Mark",
                );
                const first = await t.post("/kitchen/usuals/add/product", {
                    product_id: "",
                    scan_code: HALF_CODE,
                    food_choice: "new",
                    new_food_name: "Half and half",
                    return_to: "/kitchen/usuals",
                });
                expect(first.status).toBe(303);
                const plain = (await t.foods()).find(
                    (f) => f.name === "Half and half",
                )!;
                const second = await t.get(
                    `/kitchen/usuals/add/barcode/${SECOND_PACK}`,
                );
                expect(second.status).toBe(200);
                const html = await second.text();
                expect(html).toContain("What is it?");
                expect(html).toContain('name="product_id" value=""');
                // The pack already filed is offered under the food it has.
                expect(html).toContain("Filed under this");
                expect(html).toMatch(
                    new RegExp(
                        `name="food_choice" value="${plain.id}" checked`,
                    ),
                );
                expect(await t.barcodeFood(SECOND_PACK)).toBeNull();
                const confirmed = await t.post("/kitchen/usuals/add/product", {
                    product_id: "",
                    scan_code: SECOND_PACK,
                    food_choice: plain.id,
                    return_to: "/kitchen/usuals",
                });
                expect(confirmed.status).toBe(303);
                const rows = (await t.foods()).filter(
                    (f) => f.brand === "Member's Mark",
                );
                expect(rows).toHaveLength(1);
                expect(await t.barcodeFood(SECOND_PACK)).toBe(rows[0]!.id);
            });

            test("an unbranded product named like a food you have opens What is it? on that food", async () => {
                const cream = await t.food("Cream");
                await cannedProduct(UNBRANDED, "Cream", null);
                const res = await t.get(
                    `/kitchen/usuals/add/barcode/${UNBRANDED}`,
                );
                expect(res.status).toBe(200);
                const html = await res.text();
                expect(html).toContain("What is it?");
                expect(await t.barcodeFood(UNBRANDED)).toBeNull();
                const confirmed = await t.post("/kitchen/usuals/add/product", {
                    product_id: "",
                    scan_code: UNBRANDED,
                    return_to: "/kitchen/usuals",
                });
                expect(confirmed.status).toBe(303);
                expect(await t.barcodeFood(UNBRANDED)).toBe(cream);
                expect(
                    (await t.foods()).filter((f) => f.name === "Cream"),
                ).toHaveLength(1);
            });
        });

        describe("What is it?", () => {
            test("confirming with a food links the product, makes it the usual and lists the usual", async () => {
                const cream = await t.food("Cream");
                const scanned = await scannedCream();
                const res = await t.post("/kitchen/usuals/add/product", {
                    ...scanned,
                    food_choice: cream,
                    return_to: "/kitchen/usuals",
                });
                expect(res.status).toBe(303);
                const product = (await kirkland())!;
                expect(res.headers.get("location")).toBe("/kitchen/usuals");
                expect(toastOf(res)).toBeNull();
                expect((await t.row(product)).generic_food_id).toBe(cream);
                const plain = await t.row(cream);
                expect(plain.usual_product_id).toBe(product);
                expect(plain.usual_added_at).toBeNull();
                const html = await (await t.get("/kitchen/usuals")).text();
                expect(html).toContain(`id="fd-usual-row-${cream}"`);
            });

            test("confirming with a new name creates the plain food and keeps the page's query", async () => {
                const scanned = await scannedCream();
                const res = await t.post("/kitchen/usuals/add/product", {
                    ...scanned,
                    food_choice: "new",
                    new_food_name: "Half and half",
                    return_to: "/kitchen/usuals?store=st-1",
                });
                expect(res.status).toBe(303);
                const product = (await kirkland())!;
                expect(res.headers.get("location")).toBe(
                    "/kitchen/usuals?store=st-1",
                );
                const created = (await t.foods()).find(
                    (f) => f.name === "Half and half",
                );
                expect(created?.usual_product_id).toBe(product);
            });

            test("a new food with no name answers 400 under the food input and files nothing", async () => {
                const milk = await t.food("Milk");
                const scanned = await t.food("Horizon Milk", {
                    brand: "Horizon",
                    genericFoodId: milk,
                });
                for (const name of ["", "   "]) {
                    const res = await t.post("/kitchen/usuals/add/product", {
                        product_id: scanned,
                        scan_code: HALF_CODE,
                        food_choice: "new",
                        new_food_name: name,
                        return_to: "/kitchen/usuals",
                    });
                    expect(res.status).toBe(400);
                    const html = await res.text();
                    expect(html).toContain("Name the new food.");
                    expect(html).toContain('id="fd-usual-add-food-error"');
                    expect(html).toContain("data-sheet-open-on-load");
                    expect(toastOf(res)).toBeNull();
                }
                expect((await t.row(milk)).usual_product_id).toBeNull();
                expect(
                    (await t.foods()).filter((f) => !f.archived_at),
                ).toHaveLength(2);
            });

            test("confirming keeps the store chip the person was on", async () => {
                const costco = await seedGroceryStore(
                    getCtx().sql,
                    t.k.householdId,
                    "Costco",
                );
                const cream = await t.food("Cream");
                const scanned = await scannedCream();
                const res = await t.post("/kitchen/usuals/add/product", {
                    ...scanned,
                    food_choice: cream,
                    usual_store_id: costco,
                    usual_amount: "2",
                    usual_unit: "each",
                    return_to: `/kitchen/usuals?store=${costco}`,
                });
                expect(res.status).toBe(303);
                expect(res.headers.get("location")).toBe(
                    `/kitchen/usuals?store=${costco}`,
                );
                expect((await t.row((await kirkland())!)).usual_store_id).toBe(
                    costco,
                );
            });

            test("confirming without naming a food answers 400 with the step still open and nothing written", async () => {
                const scanned = await scannedCream();
                const res = await t.post("/kitchen/usuals/add/product", {
                    ...scanned,
                    return_to: "/kitchen/usuals",
                });
                expect(res.status).toBe(400);
                const html = await res.text();
                expect(html).toContain("What is it?");
                expect(html).toContain('id="fd-usual-add-food-error"');
                expect(html).toContain("data-sheet-open-on-load");
                expect(toastOf(res)).toBeNull();
                expect(html).toContain('name="product_id" value=""');
                expect(await kirkland()).toBeUndefined();
            });

            test("an error keeps the store and amount that were picked", async () => {
                const costco = await seedGroceryStore(
                    getCtx().sql,
                    t.k.householdId,
                    "Costco",
                );
                const scanned = await scannedCream();
                const res = await t.post("/kitchen/usuals/add/product", {
                    ...scanned,
                    usual_store_id: costco,
                    usual_amount: "12",
                    usual_unit: "each",
                    return_to: "/kitchen/usuals",
                });
                expect(res.status).toBe(400);
                const html = await res.text();
                expect(html).toContain(
                    `<input type="hidden" name="usual_store_id" value="${costco}" data-fd-menu-field>`,
                );
                expect(html).toMatch(/name="usual_amount" value="12"/);
                expect(html).toContain(
                    '<input type="hidden" name="usual_unit" value="each" data-fd-menu-field>',
                );
            });

            test("confirming without a store or amount keeps the usual's; one of them alone keeps the other", async () => {
                const costco = await seedGroceryStore(
                    getCtx().sql,
                    t.k.householdId,
                    "Costco",
                );
                const { eggs, kirkland } = await eggsCatalog();
                const confirm = (fields: Record<string, string>) =>
                    t.post("/kitchen/usuals/add/product", {
                        product_id: kirkland,
                        food_choice: eggs,
                        return_to: "/kitchen/usuals",
                        ...fields,
                    });
                const usual = async () => {
                    const r = await t.row(kirkland);
                    return [r.usual_store_id, r.usual_amount, r.usual_unit];
                };
                expect(
                    (
                        await confirm({
                            usual_store_id: costco,
                            usual_amount: "24",
                            usual_unit: "each",
                        })
                    ).status,
                ).toBe(303);
                expect(
                    (
                        await confirm({
                            usual_store_id: "",
                            usual_amount: "",
                            usual_unit: "",
                        })
                    ).status,
                ).toBe(303);
                expect(await usual()).toEqual([costco, 24, "each"]);
                const search = await t.post("/kitchen/usuals/add/product", {
                    product_id: eggs,
                    food_choice: eggs,
                    via: "search",
                    return_to: "/kitchen/usuals",
                });
                expect(search.status).toBe(303);
                expect(await usual()).toEqual([costco, 24, "each"]);
                expect(
                    (
                        await confirm({
                            usual_store_id: costco,
                            usual_amount: "",
                            usual_unit: "",
                        })
                    ).status,
                ).toBe(303);
                expect(await usual()).toEqual([costco, 24, "each"]);
                expect(
                    (
                        await confirm({
                            usual_store_id: "",
                            usual_amount: "12",
                            usual_unit: "each",
                        })
                    ).status,
                ).toBe(303);
                expect(await usual()).toEqual([costco, 12, "each"]);
            });
        });

        describe("Search", () => {
            test("adding from Search makes a plain food a usual as it is", async () => {
                const flour = await t.food("Flour");
                const listed = await (
                    await t.get("/kitchen/usuals?q=flo")
                ).text();
                expect(listed).toContain(`name="product_id" value="${flour}"`);
                expect(listed).not.toMatch(
                    /data-fd-usual-add-panel="search"[^>]*hidden/,
                );
                const res = await t.post("/kitchen/usuals/add/product", {
                    product_id: flour,
                    via: "search",
                    return_to: "/kitchen/usuals",
                });
                expect(res.status).toBe(303);
                expect(toastOf(res)).toBeNull();
                expect((await t.row(flour)).usual_added_at).not.toBeNull();
            });

            test("a branded plain food from Search is added as it is", async () => {
                const butter = await t.food("Butter", { brand: "Kerrygold" });
                const listed = await (
                    await t.get("/kitchen/usuals?q=butter")
                ).text();
                expect(listed).toContain(
                    `name="food_choice" value="${butter}"`,
                );
                const res = await t.post("/kitchen/usuals/add/product", {
                    product_id: butter,
                    food_choice: butter,
                    via: "search",
                    return_to: "/kitchen/usuals",
                });
                expect(res.status).toBe(303);
                const saved = await t.row(butter);
                expect(saved.usual_added_at).not.toBeNull();
                expect(saved.generic_food_id).toBeNull();
            });
        });

        describe("Type it", () => {
            test("Type it creates the food and the usual shows after the redirect", async () => {
                const res = await t.post(
                    "/kitchen/usuals/add/manual",
                    HAND_FIELDS,
                );
                expect(res.status).toBe(303);
                expect(res.headers.get("location")).toBe("/kitchen/usuals");
                expect(toastOf(res)).toBeNull();
                const oat = (await t.foods()).find(
                    (f) => f.name === "Oat milk",
                )!;
                expect([
                    oat.calories,
                    oat.protein_g,
                    oat.carbs_g,
                    oat.fat_g,
                    oat.nutrition_basis,
                ]).toEqual([45, 1, 6.5, 1.5, "100ml"]);
                const html = await (await t.get("/kitchen/usuals")).text();
                expect(html).toContain(`id="fd-usual-row-${oat.id}"`);
                expect(html).toContain("Oat milk");
            });

            test("per serving converts a serving in grams", async () => {
                const res = await t.post("/kitchen/usuals/add/manual", {
                    ...HAND_FIELDS,
                    name: "Granola",
                    basis: "per_serving",
                    serving_amount: "40",
                    serving_unit: "g",
                    calories: "180",
                });
                expect(res.status).toBe(303);
                expect(
                    (await t.foods()).find((f) => f.name === "Granola")!
                        .calories,
                ).toBe(450);
            });

            test("a barcode carried is attached to the new food", async () => {
                const res = await t.post("/kitchen/usuals/add/manual", {
                    ...HAND_FIELDS,
                    barcode: FILED,
                });
                expect(res.status).toBe(303);
                const id = await t.barcodeFood(FILED);
                expect((await t.row(id!)).name).toBe("Oat milk");
            });

            test("a macro missing answers 400, keeps the sheet open and the values, and says which", async () => {
                const res = await t.post("/kitchen/usuals/add/manual", {
                    ...HAND_FIELDS,
                    calories: "",
                    barcode: FILED,
                });
                expect(res.status).toBe(400);
                const html = await res.text();
                expect(html).toContain('id="fd-usual-add-calories-error"');
                expect(html).toContain("Enter the calories.");
                expect(html).toContain("data-sheet-open-on-load");
                expect(html).toContain('value="Oat milk"');
                expect(html).toContain(`name="barcode" value="${FILED}"`);
                expect(html).toMatch(/name="basis" value="per_100ml" checked/);
                expect(html).not.toMatch(
                    /data-fd-usual-add-panel="type"[^>]*hidden/,
                );
                expect(html).toMatch(
                    /data-fd-usual-add-panel="search"[^>]*hidden/,
                );
                expect(toastOf(res)).toBeNull();
                expect(await t.foods()).toHaveLength(0);
            });

            test("a name that has different macros answers 400 with a sheet-level message", async () => {
                const existing = await t.food("Oat milk", {
                    calories: 90,
                    basis: "100ml",
                });
                const res = await t.post(
                    "/kitchen/usuals/add/manual",
                    HAND_FIELDS,
                );
                expect(res.status).toBe(400);
                const html = await res.text();
                expect(html).toMatch(
                    /<p class="fd-kitchen-sheet-error" role="alert">[^<]*Oat milk/,
                );
                expect(html).toContain("data-sheet-open-on-load");
                expect((await t.row(existing)).calories).toBe(90);
            });

            test("a typed usual's edit sheet saves its store and amount", async () => {
                const costco = await seedGroceryStore(
                    getCtx().sql,
                    t.k.householdId,
                    "Costco",
                );
                await t.post("/kitchen/usuals/add/manual", HAND_FIELDS);
                const oat = (await t.foods()).find(
                    (f) => f.name === "Oat milk",
                )!;
                const res = await t.post(`/kitchen/usuals/${oat.id}`, {
                    product_food_id: "",
                    usual_store_id: costco,
                    usual_amount: "2",
                    usual_unit: "each",
                    return_to: "/kitchen/usuals",
                });
                expect(res.status).toBe(303);
                const saved = await t.row(oat.id);
                expect([
                    saved.usual_store_id,
                    saved.usual_amount,
                    saved.usual_unit,
                ]).toEqual([costco, 2, "each"]);
                expect(await (await t.get("/kitchen/usuals")).text()).toContain(
                    "Costco",
                );
            });
        });

        describe("Remove", () => {
            test("Remove takes a typed usual off the list and clears it", async () => {
                await t.post("/kitchen/usuals/add/manual", HAND_FIELDS);
                const oat = (await t.foods()).find(
                    (f) => f.name === "Oat milk",
                )!;
                const res = await t.post(`/kitchen/usuals/${oat.id}/remove`, {
                    return_to: "/kitchen/usuals",
                });
                expect(res.status).toBe(303);
                expect(res.headers.get("location")).toBe("/kitchen/usuals");
                expect(toastOf(res)).toBeNull();
                expect((await t.row(oat.id)).usual_added_at).toBeNull();
                const html = await (await t.get("/kitchen/usuals")).text();
                expect(html).not.toContain(`id="fd-usual-row-${oat.id}"`);
            });

            test("Remove of an unknown food answers 400", async () => {
                const res = await t.post("/kitchen/usuals/nope/remove", {
                    return_to: "/kitchen/usuals",
                });
                expect(res.status).toBe(400);
            });
        });
        describe("a usual's products", () => {
            test("pick and add-by-hand keep the current usual, and the old /grocery return path maps to Groceries", async () => {
                const { eggs, kirkland } = await eggsCatalog();
                await t.post(`/kitchen/usuals/${eggs}`, {
                    product_food_id: kirkland,
                });
                expect((await t.row(eggs)).usual_product_id).toBe(kirkland);
                const farm = await t.food("Farm eggs");
                const picked = await t.post(`/kitchen/usuals/${eggs}/pick`, {
                    food_id: farm,
                    from: "/grocery",
                });
                expect(picked.status).toBe(303);
                expect(picked.headers.get("location")).toBe(
                    `/kitchen/usuals/${eggs}?from=%2Fkitchen%2Fgroceries`,
                );
                expect((await t.row(farm)).generic_food_id).toBe(eggs);
                expect((await t.row(eggs)).usual_product_id).toBe(kirkland);
                const removed = await t.post(
                    `/kitchen/usuals/${eggs}/products/${kirkland}/remove`,
                    {
                        from: "/grocery",
                    },
                );
                expect(removed.status).toBe(303);
                expect(removed.headers.get("location")).toBe(
                    `/kitchen/usuals/${eggs}?from=%2Fkitchen%2Fgroceries`,
                );
                const product = await t.row(kirkland);
                expect([product.generic_food_id, product.archived_at]).toEqual([
                    null,
                    null,
                ]);
                expect((await t.row(eggs)).usual_product_id).toBeNull();
            });

            test("a product of another food cannot be removed from this one", async () => {
                const { eggs, kirkland } = await eggsCatalog();
                const flour = await t.food("Flour");
                const before = await t.foods();
                const r = await t.post(
                    `/kitchen/usuals/${flour}/products/${kirkland}/remove`,
                    {},
                );
                expect(r.status).toBe(400);
                expect(await r.text()).toContain(
                    "That product is not on this food's list.",
                );
                expect(await t.foods()).toEqual(before);
                expect((await t.row(kirkland)).generic_food_id).toBe(eggs);
            });

            test("pick with a barcode files the Open Food Facts product and makes it the usual", async () => {
                const { eggs } = await eggsCatalog();
                await cannedProduct(SECOND_PACK, "Scanned Eggs", "Brand");
                const r = await t.post(`/kitchen/usuals/${eggs}/pick`, {
                    barcode: SECOND_PACK,
                });
                expect(r.status).toBe(303);
                const usual = (await t.row(eggs)).usual_product_id;
                expect(usual).toBeTruthy();
                expect((await t.row(usual!)).name).toBe("Scanned Eggs");
            });

            test("a zero usual amount is refused and writes nothing", async () => {
                const { eggs, kirkland } = await eggsCatalog();
                await t.post(`/kitchen/usuals/${eggs}`, {
                    product_food_id: kirkland,
                });
                const before = await t.foods();
                const r = await t.post(`/kitchen/usuals/${eggs}`, {
                    product_food_id: kirkland,
                    usual_amount: "0",
                    usual_unit: "g",
                });
                expect(r.status).toBe(400);
                expect(await r.text()).toContain(
                    "The usual amount must be greater than zero.",
                );
                expect(await t.foods()).toEqual(before);
            });

            test("put-away with a product records that product on the fridge item", async () => {
                const { eggs, kirkland } = await eggsCatalog();
                await t.post(`/kitchen/usuals/${eggs}`, {
                    product_food_id: kirkland,
                });
                const store = await web.as(
                    t.k.owner,
                    "POST",
                    "/api/v1/kitchen/stores",
                    { name: "Shop" },
                );
                const other = store.sections.find(
                    (x: { is_other: boolean }) => x.is_other,
                );
                const place = await seedFridgeLocation(
                    getCtx().sql,
                    t.k.householdId,
                    "Fridge",
                );
                const line = await seedGroceryLine(getCtx().sql, {
                    householdId: t.k.householdId,
                    storeId: store.id,
                    sectionId: other.id,
                    foodId: eggs,
                    displayName: "Eggs",
                    amount: 1,
                    unit: "each",
                });
                const r = await t.post(
                    `/kitchen/groceries/lines/${line}/put-away`,
                    {
                        location_id: place,
                        product_food_id: kirkland,
                    },
                );
                expect(r.status).toBe(303);
                const items = await getCtx().sql`
                select food_id::text as food_id from public.fridge_items
                where household_id = ${t.k.householdId}
            `;
                expect(
                    items.map((i: { food_id: string }) => i.food_id),
                ).toEqual([kirkland]);
            });
        });

        describe("Settings › Saved's item form and a usual purchase", () => {
            const itemFields = (extra: string[]) =>
                Object.fromEntries(
                    [
                        "brand=",
                        "aliases=",
                        "grams_per_ml=",
                        "calories=",
                        ...extra,
                    ].map((pair) => pair.split("=") as [string, string]),
                );

            test("the item form saves a usual store and amount, on a plain food and a standalone one", async () => {
                const costco = await seedGroceryStore(
                    getCtx().sql,
                    t.k.householdId,
                    "Costco",
                );
                const { eggs } = await eggsCatalog();
                const milk = await t.food("Oat milk");
                const eggsSaved = await t.post(
                    `/settings/household/items/${eggs}`,
                    itemFields([
                        "name=Eggs",
                        "default_unit=each",
                        "grams_per_each=50",
                        "usual_amount=6",
                        "usual_unit=each",
                        `usual_store_id=${costco}`,
                    ]),
                );
                expect(eggsSaved.status).toBe(303);
                const e = await t.row(eggs);
                expect([
                    e.usual_store_id,
                    e.usual_amount,
                    e.usual_unit,
                ]).toEqual([costco, 6, "each"]);
                const milkSaved = await t.post(
                    `/settings/household/items/${milk}`,
                    itemFields([
                        "name=Oat milk",
                        "default_unit=ml",
                        "grams_per_each=",
                        "usual_amount=1000",
                        "usual_unit=ml",
                        `usual_store_id=${costco}`,
                    ]),
                );
                expect(milkSaved.status).toBe(303);
                const m = await t.row(milk);
                expect([
                    m.generic_food_id,
                    m.usual_store_id,
                    m.usual_amount,
                    m.usual_unit,
                ]).toEqual([null, costco, 1000, "ml"]);
            });

            test("an amount without its unit, or a unit that is not one, is refused and writes nothing", async () => {
                const { eggs } = await eggsCatalog();
                const before = await t.foods();
                const noUnit = await t.post(
                    `/settings/household/items/${eggs}`,
                    itemFields([
                        "name=Eggs",
                        "default_unit=each",
                        "grams_per_each=50",
                        "usual_amount=3",
                        "usual_unit=",
                    ]),
                );
                expect(noUnit.status).toBe(400);
                expect(await noUnit.text()).toContain(
                    "Enter a usual amount with its unit.",
                );
                const badUnit = await t.post(
                    `/settings/household/items/${eggs}`,
                    itemFields([
                        "name=Eggs",
                        "default_unit=each",
                        "grams_per_each=50",
                        "usual_amount=1",
                        "usual_unit=nope",
                    ]),
                );
                expect(badUnit.status).toBe(400);
                expect(await t.foods()).toEqual(before);
            });

            test("archiving keeps the food's nutrition", async () => {
                const eggs = await t.food("Eggs", { calories: 155 });
                const r = await t.post(
                    `/settings/household/items/${eggs}/archive`,
                    {},
                );
                expect(r.status).toBe(303);
                expect(r.headers.get("location")).toBe("/settings/saved");
                const row = await t.row(eggs);
                expect(row.archived_at).not.toBeNull();
                expect([row.calories, row.protein_g]).toEqual([155, 3]);
            });
        });

        describe("the fridge's add by barcode", () => {
            test("a scanned product goes back to the fridge, matched to a plain food or not, known or new", async () => {
                const place = await seedFridgeLocation(
                    getCtx().sql,
                    t.k.householdId,
                    "Fridge",
                );
                await t.food("Eggs");
                const known = await t.food("Known");
                await t.barcode(FILED, known);
                await cannedProduct(
                    SECOND_PACK,
                    "Kirkland Large Eggs",
                    "Kirkland",
                );
                await cannedProduct(
                    UNBRANDED,
                    "Obscure imported cheese",
                    "Import",
                );
                for (const [code, amount, unit] of [
                    [SECOND_PACK, "6", "each"],
                    [UNBRANDED, "100", "g"],
                    [FILED, "1", "each"],
                ] as const) {
                    const r = await t.post("/kitchen/fridge/items", {
                        kind: "food",
                        location_id: place,
                        barcode: code,
                        qty_amount: amount,
                        qty_unit: unit,
                    });
                    expect([code, r.status, r.headers.get("location")]).toEqual(
                        [code, 303, "/kitchen/fridge"],
                    );
                }
                const [n] = await getCtx().sql`
                select count(*)::int as n from public.fridge_items
                where household_id = ${t.k.householdId}
            `;
                expect(Number(n.n)).toBe(3);
            });
        });

        describe("the fridge's Add to grocery list", () => {
            async function expiredEggs(): Promise<string> {
                const place = await seedFridgeLocation(
                    getCtx().sql,
                    t.k.householdId,
                    "Fridge",
                );
                const eggs = await t.food("Eggs");
                const id = await seedFridgeItem(
                    getCtx().sql,
                    t.k.householdId,
                    place,
                    eggs,
                    {
                        displayName: "Eggs",
                        amount: 2,
                        unit: "each",
                    },
                );
                await getCtx().sql`
                update public.fridge_items set expires_on = current_date - 2 where id = ${id}
            `;
                await web.as(t.k.owner, "POST", "/api/v1/kitchen/stores", {
                    name: "Main",
                });
                return id;
            }
            const add = (id: string, from: string) =>
                t.post(`/kitchen/fridge/items/${id}/add-to-grocery`, { from });

            test("the fridge page offers it on an expired item", async () => {
                const id = await expiredEggs();
                const html = await (await t.get("/kitchen/fridge")).text();
                expect(html).toContain(
                    `action="/kitchen/fridge/items/${id}/add-to-grocery"`,
                );
            });

            test("it goes back only to a page of this site", async () => {
                const id = await expiredEggs();
                expect(
                    (await add(id, "/kitchen/groceries")).headers.get(
                        "location",
                    ),
                ).toMatch(/^\/kitchen\/groceries/);
                expect(
                    (await add(id, "https://evil.example/")).headers.get(
                        "location",
                    ),
                ).toMatch(/^\/kitchen\/fridge/);
                expect(
                    (await add(id, "//evil")).headers.get("location"),
                ).toMatch(/^\/kitchen\/fridge/);
            });

            test("an unknown item or another household's is refused and adds nothing", async () => {
                expect((await add("missing-id", "/fridge")).status).toBe(400);
                const other = await seedHousehold(getCtx().sql);
                const place = await seedFridgeLocation(
                    getCtx().sql,
                    other.householdId,
                    "Fridge",
                );
                const food = await seedFridgeItem(
                    getCtx().sql,
                    other.householdId,
                    place,
                    await (async () => {
                        const id = crypto.randomUUID();
                        await getCtx().sql`
                        insert into public.foods (id, household_id, kind, name, normalized_name, default_unit, allergens)
                        values (${id}, ${other.householdId}, 'food', 'Other', 'other', 'g', ${getCtx().sql.array([], "text")})
                    `;
                        return id;
                    })(),
                );
                await web.as(t.k.owner, "POST", "/api/v1/kitchen/stores", {
                    name: "Main",
                });
                const r = await add(food, "/fridge");
                expect(r.status).toBeGreaterThanOrEqual(400);
                expect(r.status).toBeLessThan(500);
                const [n] = await getCtx()
                    .sql`select count(*)::int as n from public.grocery_lines`;
                expect(Number(n.n)).toBe(0);
            });
        });

        describe("the Usuals page", () => {
            async function usual() {
                const { eggs, kirkland } = await eggsCatalog();
                await t.post(`/kitchen/usuals/${eggs}`, {
                    product_food_id: kirkland,
                    usual_amount: "24",
                    usual_unit: "each",
                });
                return { eggs, kirkland };
            }

            test("a food's own address opens the list with its sheet; an unknown one says so with no sheet", async () => {
                const { eggs } = await usual();
                const res = await t.get(`/kitchen/usuals/${eggs}`);
                expect(res.status).toBe(302);
                expect(res.headers.get("location")).toBe(
                    `/kitchen/usuals?food=${eggs}`,
                );
                const unknown = await t.get(
                    "/kitchen/usuals?food=does-not-exist",
                );
                expect(unknown.status).toBe(200);
                const html = await unknown.text();
                expect(html).toContain("Unknown food.");
                expect(html).not.toContain("data-sheet-open-on-load");
            });

            test("a refused save re-renders the page with that sheet open and the store filter kept", async () => {
                const { eggs, kirkland } = await usual();
                const costco = await seedGroceryStore(
                    getCtx().sql,
                    t.k.householdId,
                    "Costco",
                );
                const back = `/kitchen/usuals?store=${costco}`;
                const r = await t.post(`/kitchen/usuals/${eggs}`, {
                    product_food_id: kirkland,
                    usual_amount: "0",
                    usual_unit: "g",
                    return_to: back,
                });
                expect(r.status).toBe(400);
                const html = await r.text();
                expect(html).toContain("fd-kitchen-usuals-page");
                expect(html).toContain(`id="fd-usual-${eggs}"`);
                expect(html).toContain("data-sheet-open-on-load");
                expect(html).toContain("greater than zero");
                expect(html).toContain(`name="return_to" value="${back}"`);
            });

            test("the row shows the schedule, or Paused, and goes back to the food's sheet without a toast", async () => {
                const { eggs } = await usual();
                const r = await t.post(`/kitchen/usuals/${eggs}/schedule`, {
                    scope: "schedule",
                    restock_schedule: "every_n_weeks",
                    restock_every_weeks: "3",
                    restock_low_level: "5",
                    return_to: "/kitchen/usuals",
                });
                expect(r.status).toBe(303);
                expect(r.headers.get("location")).toBe(
                    `/kitchen/usuals?food=${eggs}`,
                );
                expect(toastOf(r)).toBeNull();
                expect(await (await t.get("/kitchen/usuals")).text()).toContain(
                    "Every 3 weeks",
                );
                await t.post(`/kitchen/usuals/${eggs}/schedule`, {
                    scope: "schedule",
                    restock_schedule: "weekly",
                    restock_paused: "1",
                    restock_low_level: "",
                });
                expect(await (await t.get("/kitchen/usuals")).text()).toContain(
                    "Paused",
                );
            });

            test("a product cannot have its own schedule", async () => {
                const { kirkland } = await usual();
                const r = await t.post(`/kitchen/usuals/${kirkland}/schedule`, {
                    scope: "schedule",
                    restock_schedule: "weekly",
                });
                expect(r.status).toBe(400);
                expect(await r.text()).toContain("product of another food");
                const [row] = await getCtx().sql`
                select restock_schedule from public.foods where id = ${kirkland}
            `;
                expect(row.restock_schedule).toBeNull();
            });

            test("the header names the household's restock day only when restocking is on", async () => {
                await usual();
                expect(
                    await (await t.get("/kitchen/usuals")).text(),
                ).not.toContain("restock on");
                await t.post("/settings/household/restock", {
                    restock_enabled: "on",
                    restock_weekday: "0",
                    restock_time: "08:00",
                });
                expect(await (await t.get("/kitchen/usuals")).text()).toContain(
                    "1 usual · restock on Sundays",
                );
            });
        });

        describe("the product page", () => {
            async function page(id: string, referer?: string) {
                const res = await app.request(`http://x/foods/${id}`, {
                    headers: {
                        cookie: await web.cookieOf(t.k.owner),
                        ...(referer ? { referer } : {}),
                    },
                });
                return { status: res.status, html: await res.text() };
            }
            async function addToGrocery(id: string) {
                return app.request(`http://x/foods/${id}/add-to-grocery`, {
                    method: "POST",
                    headers: { cookie: await web.cookieOf(t.k.owner) },
                });
            }

            test("an archived food is a 404", async () => {
                const gone = await t.food("Archived");
                await getCtx()
                    .sql`update public.foods set archived_at = now() where id = ${gone}`;
                expect((await page(gone)).status).toBe(404);
            });

            test("the back link uses only a same-origin page, never a script", async () => {
                const yogurt = await t.food("Yogurt");
                const backFor = async (referer: string) => {
                    const res = await page(yogurt, referer);
                    expect(res.status).toBe(200);
                    return /aria-label="Back"[^>]*href="([^"]*)"/.exec(
                        res.html,
                    )?.[1];
                };
                expect(await backFor("http://x/sw.js")).toBe(
                    PRODUCT_DEFAULT_BACK,
                );
                expect(await backFor("http://x/app-v2.js?v=1")).toBe(
                    PRODUCT_DEFAULT_BACK,
                );
                expect(await backFor("http://x/api/log/search?q=a")).toBe(
                    PRODUCT_DEFAULT_BACK,
                );
                expect(await backFor("https://evil.example/recipes")).toBe(
                    PRODUCT_DEFAULT_BACK,
                );
                expect(await backFor("http://x/recipes")).toBe("/recipes");
            });

            test("after Add to groceries the page reads On your list; a ticked line does not count", async () => {
                await web.as(t.k.owner, "POST", "/api/v1/kitchen/stores", {
                    name: "Safeway",
                });
                const milk = await t.food("Milk");
                const before = (await page(milk)).html;
                expect(before).toContain(
                    `action="/foods/${milk}/add-to-grocery"`,
                );
                expect(before).not.toContain("On your list");
                const res = await addToGrocery(milk);
                expect(res.status).toBe(303);
                expect(res.headers.get("location")).toBe(`/foods/${milk}`);
                const after = (await page(milk)).html;
                expect(after).toContain("On your list");
                expect(after).not.toContain("/add-to-grocery");
                await getCtx()
                    .sql`update public.grocery_lines set checked = true`;
                const ticked = (await page(milk)).html;
                expect(ticked).toContain(
                    `action="/foods/${milk}/add-to-grocery"`,
                );
                expect(ticked).not.toContain("On your list");
            });

            test("a sibling product on the list leaves this product addable", async () => {
                await web.as(t.k.owner, "POST", "/api/v1/kitchen/stores", {
                    name: "Safeway",
                });
                const eggs = await t.food("Eggs");
                const egglands = await t.food("Eggland's Eggs", {
                    genericFoodId: eggs,
                });
                const kirkland = await t.food("Kirkland Eggs", {
                    genericFoodId: eggs,
                });
                expect((await addToGrocery(egglands)).status).toBe(303);
                const sibling = (await page(kirkland)).html;
                expect(sibling).toContain(`/foods/${kirkland}/add-to-grocery`);
                expect(sibling).not.toContain("On your list");
                expect((await page(egglands)).html).toContain("On your list");
            });

            test("Add to groceries with no store is a 400", async () => {
                const milk = await t.food("Milk");
                const res = await addToGrocery(milk);
                expect(res.status).toBe(400);
                expect(await res.text()).toContain("Add a store first");
            });

            test("a code the copy does not have offers to name it", async () => {
                const res = await t.get(`/foods/by-barcode/${BROKEN}`);
                expect(res.status).toBe(200);
                const html = await res.text();
                expect(html).toContain("Not in the product database");
                expect(html).not.toContain("Could not look up this barcode");
            });

            test("naming a code twice files one food", async () => {
                const code = "8880001112222";
                const first = await t.post(`/foods/by-barcode/${code}`, {
                    name: "Trail mix",
                });
                const second = await t.post(`/foods/by-barcode/${code}`, {
                    name: "Trail mix",
                });
                expect(first.status).toBe(303);
                expect(second.status).toBe(303);
                expect(first.headers.get("location")).toBe(
                    second.headers.get("location"),
                );
                expect(await t.foods()).toHaveLength(1);
            });

            test("a code the household knows goes to its food and files nothing new", async () => {
                const existing = await t.food("Household food");
                await cannedProduct(HALF_CODE, "OFF Greek Yogurt", "Fage");
                await t.barcode(HALF_CODE, existing);
                const res = await t.get(`/foods/by-barcode/${HALF_CODE}`);
                expect(res.status).toBe(303);
                expect(res.headers.get("location")).toBe(`/foods/${existing}`);
                expect(await t.foods()).toHaveLength(1);
            });

            test("a product the copy knows is shown, not made, until Add to my foods", async () => {
                await cannedProduct(HALF_CODE, "Greek Yogurt", "Fage");
                const res = await t.get(`/foods/by-barcode/${HALF_CODE}`);
                expect(res.status).toBe(200);
                const html = await res.text();
                expect(html).toContain("Greek Yogurt");
                expect(html).toContain("Add to my foods");
                expect(html).toContain(
                    `method="post" action="/foods/by-barcode/${HALF_CODE}/add"`,
                );
                expect(await t.foods()).toHaveLength(0);
                expect(await t.barcodeFood(HALF_CODE)).toBeNull();
                const added = await t.post(
                    `/foods/by-barcode/${HALF_CODE}/add`,
                    {},
                );
                expect(added.status).toBe(303);
                const [food] = await t.foods();
                expect(food?.brand).toBe("Fage");
                expect(added.headers.get("location")).toBe(
                    `/foods/${food!.id}`,
                );
                expect(await t.barcodeFood(HALF_CODE)).toBe(food!.id);
                const again = await t.get(`/foods/by-barcode/${HALF_CODE}`);
                expect(again.status).toBe(303);
                expect(again.headers.get("location")).toBe(
                    `/foods/${food!.id}`,
                );
            });

            test("Add to my foods for a code the copy does not have makes nothing", async () => {
                const res = await t.post(`/foods/by-barcode/${BROKEN}/add`, {});
                expect(res.status).toBe(400);
                expect(await res.text()).toContain(
                    "Not in the product database",
                );
                expect(await t.foods()).toHaveLength(0);
            });
        });
    },
);

describeDb(
    realApiAvailable,
    "Kitchen › Usuals › Add, while the product copy is not ready",
    (getCtx) => {
        const web = useRealApi(getCtx);
        const t = kitchen(getCtx, web);

        test("a scan says the lookup failed instead of claiming no product", async () => {
            const html = await (
                await t.get(`/kitchen/usuals/add/barcode/${FILED}`)
            ).text();
            expect(html).toContain("Could not look this barcode up.");
            expect(html).not.toContain("No product found for this barcode.");
            expect(html).toContain(`name="barcode" value="${FILED}"`);
        });
    },
);
