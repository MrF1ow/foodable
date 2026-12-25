// The log sheet's When rows (Day, Through, Time) as the routes pass them to the
// api: the web composes the sheet's fields into `logged_at` and `through`, the
// api owns what they mean (the range, the limits, the batch). The real api
// answers the same posts in tests/db/log-sheet.db.test.ts.
import {
    afterEach,
    beforeEach,
    describe,
    expect,
    setSystemTime,
    test,
} from "bun:test";
import {
    fakeApi,
    installFakeApi,
    testSessionCookie,
} from "../../test-support/fake-api.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../../index.js");
const { logWhen } = await import("./log.js");

const ALICE = "11111111-1111-4111-8111-111111111111";
const HOUSEHOLD = { id: "33333333-3333-4333-8333-333333333333", name: "Home" };
const NY = "America/New_York";

// 2026-12-12 15:00 UTC is 10:00 in New York.
const NOW = new Date("2026-12-12T15:00:00.000Z");

beforeEach(() => {
    setSystemTime(NOW);
});

afterEach(() => {
    setSystemTime();
    fakeApi.reset();
});

describe("logWhen", () => {
    test("no Day and no Time is now: nothing is sent", () => {
        expect(logWhen({ day: "", through: "", time: "" }, NY, NOW)).toEqual(
            {},
        );
    });

    test("today's Day with no Time is now too, so the api's own clock stamps it", () => {
        expect(
            logWhen({ day: "2026-12-12", through: "", time: "" }, NY, NOW),
        ).toEqual({});
    });

    test("another Day with no Time keeps the current clock time on that day", () => {
        expect(
            logWhen({ day: "2027-01-05", through: "", time: "" }, NY, NOW),
        ).toEqual({ logged_at: "2027-01-05T10:00" });
    });

    test("Day, Time and Through are sent as the local date-time and the last day", () => {
        expect(
            logWhen(
                { day: "2027-01-05", through: "2027-01-09", time: "18:30" },
                NY,
                NOW,
            ),
        ).toEqual({ logged_at: "2027-01-05T18:30", through: "2027-01-09" });
    });

    test("a Time alone is that time today", () => {
        expect(
            logWhen({ day: "", through: "", time: "08:15" }, NY, NOW),
        ).toEqual({ logged_at: "2026-12-12T08:15" });
    });

    test("Through is passed on as typed, even when it is the Day: the api reads it", () => {
        expect(
            logWhen(
                { day: "2027-01-05", through: "2027-01-05", time: "18:30" },
                NY,
                NOW,
            ),
        ).toEqual({ logged_at: "2027-01-05T18:30", through: "2027-01-05" });
    });

    test("a sheet drawn yesterday, posted after midnight with its Day as drawn and no Time, is now", () => {
        expect(
            logWhen(
                {
                    day: "2026-12-11",
                    through: "",
                    time: "",
                    opened_today: "2026-12-11",
                },
                NY,
                NOW,
            ),
        ).toEqual({});
    });

    test("a Day chosen on the sheet, or a Time with it, stays on that Day after midnight", () => {
        expect(
            logWhen(
                {
                    day: "2026-12-10",
                    through: "",
                    time: "",
                    opened_today: "2026-12-11",
                },
                NY,
                NOW,
            ),
        ).toEqual({ logged_at: "2026-12-10T10:00" });
        expect(
            logWhen(
                {
                    day: "2026-12-11",
                    through: "",
                    time: "23:30",
                    opened_today: "2026-12-11",
                },
                NY,
                NOW,
            ),
        ).toEqual({ logged_at: "2026-12-11T23:30" });
    });

    test("a Day the api cannot read is passed on for the api to refuse by name", () => {
        expect(
            logWhen({ day: "soon", through: "", time: "18:30" }, NY, NOW),
        ).toEqual({ logged_at: "soonT18:30" });
    });
});

type Posted = {
    description?: string;
    meal_type?: string;
    calories?: number;
    items?: unknown[];
    logged_at?: string;
    through?: string;
    idempotency_key?: string;
    recipe_version?: string;
};

/** The api standing by for a log: the person, their zone and the one write. */
function apiForLog(): Posted[] {
    fakeApi.person(ALICE, {
        displayName: "Alice",
        household: HOUSEHOLD,
        role: "owner",
    });
    fakeApi.on("GET", "/api/v1/profile/profiles/me", () => ({
        json: { timezone: NY },
    }));
    const posted: Posted[] = [];
    fakeApi.on("POST", "/api/v1/nutrition/meals", (req) => {
        posted.push(req.body as Posted);
        return { status: 201, json: { id: "m1" } };
    });
    return posted;
}

async function submit(path: string, fields: Record<string, string>) {
    return app.request(`http://test${path}`, {
        method: "POST",
        headers: {
            cookie: testSessionCookie(ALICE),
            "content-type": "application/x-www-form-urlencoded",
            origin: "http://localhost",
        },
        body: new URLSearchParams(fields).toString(),
    });
}

describe("quick calories When rows", () => {
    const quick = {
        calories: "300",
        meal_type: "dinner",
        description: "Soup",
        return_to: "/",
    };

    test("Day, Through and Time write the range with the sheet's submit key", async () => {
        const posted = apiForLog();
        const res = await submit("/log/quick", {
            ...quick,
            day: "2027-01-05",
            through: "2027-01-09",
            time: "18:30",
            submit_key: "key-1",
        });
        expect(res.status).toBe(303);
        expect(posted).toEqual([
            {
                description: "Soup",
                meal_type: "dinner",
                calories: 300,
                recipe_version: "base",
                logged_at: "2027-01-05T18:30",
                through: "2027-01-09",
                idempotency_key: "key-1",
            },
        ]);
    });

    test("one day, now: no time, no range and no key", async () => {
        const posted = apiForLog();
        const res = await submit("/log/quick", {
            ...quick,
            day: "2026-12-12",
            through: "",
            time: "",
            submit_key: "key-2",
        });
        expect(res.status).toBe(303);
        expect(posted).toEqual([
            {
                description: "Soup",
                meal_type: "dinner",
                calories: 300,
                recipe_version: "base",
            },
        ]);
    });

    test("one day ahead is logged at that day and the current clock time, with no range", async () => {
        const posted = apiForLog();
        await submit("/log/quick", {
            ...quick,
            day: "2027-01-05",
            through: "",
            time: "",
        });
        expect(posted[0]!.logged_at).toBe("2027-01-05T10:00");
        expect(posted[0]!.through).toBeUndefined();
        expect(posted[0]!.idempotency_key).toBeUndefined();
    });
});

describe("log sheet When rows", () => {
    test("a recipe portion over a range posts its items, the range and the submit key", async () => {
        const posted = apiForLog();
        const res = await submit("/log", {
            recipe_id: "r-stew",
            display_name: "Stew",
            amount: "1",
            unit: "portion",
            meal_type: "dinner",
            return_to: "/",
            day: "2027-01-05",
            through: "2027-01-07",
            time: "19:00",
            submit_key: "key-3",
        });
        expect(res.status).toBe(303);
        expect(posted).toEqual([
            {
                meal_type: "dinner",
                items: [{ recipe_id: "r-stew", portions: 1 }],
                recipe_version: "base",
                logged_at: "2027-01-05T19:00",
                through: "2027-01-07",
                idempotency_key: "key-3",
            },
        ]);
    });
});

describe("where a logged meal lands", () => {
    const quick = {
        calories: "300",
        meal_type: "dinner",
        description: "Soup",
        return_to: "/",
    };

    test("quick calories for a day 30 days ahead lands on that day's Today", async () => {
        apiForLog();
        const res = await submit("/log/quick", {
            ...quick,
            day: "2027-01-11",
            through: "2027-01-13",
        });
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/?date=2027-01-11");
    });

    test("the log sheet for a day 30 days ahead lands on that day's Today", async () => {
        apiForLog();
        const res = await submit("/log", {
            recipe_id: "r-stew",
            display_name: "Stew",
            amount: "1",
            unit: "portion",
            meal_type: "dinner",
            day: "2027-01-11",
            return_to: "/",
        });
        expect(res.status).toBe(303);
        expect(res.headers.get("location")).toBe("/?date=2027-01-11");
    });

    test("a sheet drawn yesterday and posted after midnight lands on Today", async () => {
        const posted = apiForLog();
        const res = await submit("/log/quick", {
            ...quick,
            day: "2026-12-11",
            opened_today: "2026-12-11",
        });
        expect(res.headers.get("location")).toBe("/");
        expect(posted[0]?.logged_at).toBeUndefined();
    });

    test("today, or no day, lands on Today", async () => {
        apiForLog();
        for (const day of ["2026-12-12", ""]) {
            const res = await submit("/log/quick", { ...quick, day });
            expect(res.headers.get("location")).toBe("/");
        }
    });

    test("another page the form named stays", async () => {
        apiForLog();
        const res = await submit("/log/quick", {
            ...quick,
            day: "2027-01-11",
            return_to: "/kitchen/fridge",
        });
        expect(res.headers.get("location")).toBe("/kitchen/fridge");
    });
});

describe("the log search draws the api's badge", () => {
    const emptyPage = {
        rate_limit: 30,
        rate_remaining: 29,
        timezone: NY,
        recent: false,
        history: [],
        foods: {
            foods: [],
            aliases: [],
            barcoded_food_ids: [],
            extra: [],
        },
        recipes: {
            recipes: [],
            ingredients: [],
            overrides: [],
            portions: [],
            imports: [],
            favourite_ids: [],
        },
        fridge: { today: "2026-12-12", locations: [], items: [] },
        // The viewer's weights stay in the answer; the web draws none of them.
        score: {
            member: null,
            household_default: null,
            weights: { nutrition: 40, processing: 30, additives: 20, eco: 10 },
            preset: "balanced",
            warn_traces: true,
            compare_goals: false,
        },
    };

    function hit(name: string, barcode: string, score: number | null) {
        return {
            name,
            brand: "Brand",
            barcode,
            source: "openfoodfacts",
            serving: null,
            calories: 100,
            protein_g: 1,
            carbs_g: 10,
            fat_g: 2,
            fiber_g: null,
            sugar_g: null,
            alcohol_g: null,
            // The best grades there are: whatever the web worked out from these
            // would be far above the api's number.
            nutriscore_grade: "a",
            nova_group: 1,
            ...(score == null ? {} : { score, score_label: "poor" }),
        };
    }

    test("a hit is badged with the score the api sent, not one worked out from its grades", async () => {
        // The fake is installed here too, so the test also answers when it runs on its own.
        installFakeApi();
        apiForLog();
        fakeApi.on("GET", "/api/v1/views/log-pages/search", () => ({
            json: { page: emptyPage },
        }));
        fakeApi.on("GET", "/api/v1/views/log-pages/search/off", () => ({
            json: {
                hits: [
                    hit("Scored cookie", "111", 37),
                    hit("Unscored cookie", "222", null),
                ],
                barcode_food_ids: {},
            },
        }));
        const res = await app.request("http://test/api/log/search?q=cookie", {
            headers: { cookie: testSessionCookie(ALICE) },
        });
        expect(res.status).toBe(200);
        const body = (await res.json()) as {
            groups: {
                kind: string;
                items: { name: string; product_score?: number }[];
            }[];
        };
        const items = body.groups.find((g) => g.kind === "off")?.items ?? [];
        expect(
            items.find((i) => i.name === "Scored cookie")?.product_score,
        ).toBe(37);
        expect(
            items.find((i) => i.name === "Unscored cookie"),
        ).not.toHaveProperty("product_score");
    });
    test("a stock row is badged with the score the api sent for its food", async () => {
        installFakeApi();
        apiForLog();
        const yogurt = "44444444-4444-4444-8444-444444444444";
        // An archived food is skipped by the food group, so the fridge item that
        // names it is what the search offers: as a stock row.
        const food = {
            id: yogurt,
            household_id: HOUSEHOLD.id,
            kind: "food",
            name: "Greek yogurt",
            normalized_name: "greek yogurt",
            brand: null,
            default_unit: "g",
            grams_per_each: null,
            grams_per_ml: null,
            serving: null,
            nutrition_basis: null,
            calories: 59,
            protein_g: 10,
            carbs_g: null,
            fat_g: null,
            fiber_g: null,
            sugar_g: null,
            saturated_fat_g: null,
            alcohol_g: null,
            caffeine_mg: null,
            nutrition_source: null,
            off_nutrient_levels: null,
            allergens: [],
            off_source_id: null,
            generic_food_id: null,
            usual_product_id: null,
            usual_store_id: null,
            usual_amount: null,
            restock_schedule: null,
            restock_every_weeks: null,
            restock_paused: false,
            restock_when_low: false,
            restock_low_level: null,
            last_restocked_on: null,
            usual_added_at: null,
            off_quality: null,
            score: 0,
            score_label: "poor",
            created_by: null,
            archived_at: "2026-12-01T00:00:00Z",
            created_at: "2026-11-01T00:00:00Z",
            updated_at: "2026-11-01T00:00:00Z",
        };
        const page = {
            ...emptyPage,
            foods: { ...emptyPage.foods, foods: [food] },
            fridge: {
                today: "2026-12-12",
                locations: [],
                items: [
                    {
                        id: "55555555-5555-4555-8555-555555555555",
                        household_id: HOUSEHOLD.id,
                        location_id: "66666666-6666-4666-8666-666666666666",
                        kind: "food",
                        display_name: "Greek yogurt",
                        amount: 2,
                        unit: "each",
                        food_id: yogurt,
                        purchased_on: null,
                        opened_on: null,
                        expires_on: null,
                    },
                ],
            },
        };
        fakeApi.on("GET", "/api/v1/views/log-pages/search", () => ({
            json: { page },
        }));
        fakeApi.on("GET", "/api/v1/views/log-pages/search/off", () => ({
            json: { hits: [], barcode_food_ids: {} },
        }));
        const res = await app.request("http://test/api/log/search?q=greek", {
            headers: { cookie: testSessionCookie(ALICE) },
        });
        expect(res.status).toBe(200);
        const body = (await res.json()) as {
            groups: {
                kind: string;
                items: { food_id?: string; product_score?: number }[];
            }[];
        };
        expect(body.groups.map((g) => g.kind)).toEqual(["stock"]);
        const row = body.groups[0]!.items.find((i) => i.food_id === yogurt);
        // 0 is a score: the badge is drawn, not left off as no score.
        expect(row?.product_score).toBe(0);
    });
});

describe("a quick log's meal in the log search", () => {
    const QUICK_FOOD = "77777777-7777-4777-8777-777777777777";
    const OLDER = "88888888-8888-4888-8888-888888888801";
    const LATEST = "88888888-8888-4888-8888-888888888802";
    const ORDINARY = "88888888-8888-4888-8888-888888888803";

    const catalog = {
        foods: [
            {
                id: QUICK_FOOD,
                household_id: HOUSEHOLD.id,
                kind: "food",
                name: "Quick calories",
                normalized_name: "quick calories",
                brand: null,
                default_unit: "each",
                grams_per_each: 100,
                grams_per_ml: null,
                serving: null,
                nutrition_basis: null,
                calories: 300,
                protein_g: 20,
                carbs_g: 25,
                fat_g: 10,
                fiber_g: null,
                sugar_g: null,
                saturated_fat_g: null,
                alcohol_g: null,
                caffeine_mg: null,
                nutrition_source: "manual",
                off_nutrient_levels: null,
                allergens: [],
                off_source_id: null,
                generic_food_id: null,
                usual_product_id: null,
                usual_store_id: null,
                usual_amount: null,
                restock_schedule: null,
                restock_every_weeks: null,
                restock_paused: false,
                restock_when_low: false,
                restock_low_level: null,
                last_restocked_on: null,
                usual_added_at: null,
                off_quality: null,
                score: null,
                score_label: "not_enough_data",
                created_by: null,
                archived_at: null,
                created_at: "2026-12-12T11:00:00Z",
                updated_at: "2026-12-12T11:00:00Z",
            },
        ],
        aliases: [],
        barcoded_food_ids: [],
        extra: [],
    };
    const noRecipes = {
        recipes: [],
        ingredients: [],
        overrides: [],
        portions: [],
        imports: [],
        favourite_ids: [],
    };

    /** A meal of one "each" of the shared food, its numbers typed or the food's. */
    function mealOfFood(
        id: string,
        description: string,
        calories: number,
        loggedAt: string,
        typed: boolean,
    ) {
        return {
            id,
            user_id: ALICE,
            logged_at: loggedAt,
            meal_type: "snack",
            description,
            calories,
            protein_g: 20,
            carbs_g: 25,
            fat_g: 10,
            fiber_g: null,
            sugar_g: null,
            alcohol_g: null,
            caffeine_mg: null,
            servings: null,
            notes: null,
            idempotency_key: null,
            log_batch_id: null,
            later_in_batch: 0,
            items: [
                {
                    id: `${id.slice(0, -2)}f1`,
                    meal_id: id,
                    user_id: ALICE,
                    household_id: HOUSEHOLD.id,
                    food_id: QUICK_FOOD,
                    recipe_id: null,
                    label: "Quick calories",
                    amount: 1,
                    unit: "each",
                    grams: null,
                    portions: null,
                    calories,
                    protein_g: 20,
                    carbs_g: 25,
                    fat_g: 10,
                    fiber_g: null,
                    sugar_g: null,
                    alcohol_g: null,
                    caffeine_mg: null,
                    sort_order: 0,
                    created_at: loggedAt,
                    typed_totals: typed,
                },
            ],
        };
    }

    // Two quick logs of the same words (300 then 200 kcal), and an ordinary log
    // of the same food ("1 each Quick calories": its own meal text).
    const older = mealOfFood(
        OLDER,
        "Quick calories",
        300,
        "2026-12-12T11:30:00Z",
        true,
    );
    const latest = mealOfFood(
        LATEST,
        "Quick calories",
        200,
        "2026-12-12T12:00:00Z",
        true,
    );
    const ordinary = mealOfFood(
        ORDINARY,
        "1 each Quick calories",
        300,
        "2026-12-12T09:00:00Z",
        false,
    );

    function searchPage(over: Record<string, unknown>) {
        return {
            rate_limit: 30,
            rate_remaining: 29,
            timezone: NY,
            recent: false,
            history: [],
            foods: catalog,
            recipes: noRecipes,
            fridge: { today: "2026-12-12", locations: [], items: [] },
            score: {
                member: null,
                household_default: null,
                weights: {
                    nutrition: 40,
                    processing: 30,
                    additives: 20,
                    eco: 10,
                },
                preset: "balanced",
                warn_traces: true,
                compare_goals: false,
            },
            ...over,
        };
    }

    type Row = {
        id: string;
        name: string;
        food_id?: string;
        meal_id?: string;
        meal_kcal?: number | null;
    };
    type Body = { groups: { kind: string; items: Row[] }[] };

    async function search(page: unknown, q: string): Promise<Body> {
        installFakeApi();
        apiForLog();
        fakeApi.on("GET", "/api/v1/views/log-pages/search", () => ({
            json: { page },
        }));
        fakeApi.on("GET", "/api/v1/views/log-pages/search/off", () => ({
            json: { hits: [], barcode_food_ids: {} },
        }));
        const res = await app.request(
            `http://test/api/log/search?q=${encodeURIComponent(q)}`,
            { headers: { cookie: testSessionCookie(ALICE) } },
        );
        expect(res.status).toBe(200);
        return (await res.json()) as Body;
    }

    test("Recent offers the last quick log as the meal it was, and an ordinary log of the food as the food", async () => {
        const body = await search(
            searchPage({
                recent: true,
                history: [older, latest, ordinary],
            }),
            "",
        );

        expect(body.groups.map((g) => g.kind)).toEqual(["history"]);
        const [quick, plain] = body.groups[0]!.items;
        // The latest of the two quick logs, 200 kcal, as a meal to log again:
        // no food on it, so the sheet repeats the meal's own totals.
        expect(quick).toMatchObject({
            meal_id: LATEST,
            name: "Quick calories",
            meal_kcal: 200,
        });
        expect(quick).not.toHaveProperty("food_id");
        // The ordinary log of the same food is not hidden by it, and still
        // names its food.
        expect(plain).toMatchObject({
            meal_id: ORDINARY,
            name: "1 each Quick calories",
            food_id: QUICK_FOOD,
        });
        expect(body.groups[0]!.items.map((i) => i.meal_id)).toEqual([
            LATEST,
            ORDINARY,
        ]);
    });

    test("a search lists the shared food and each past quick log as its own row", async () => {
        const body = await search(
            searchPage({ history: [latest, older] }),
            "quick",
        );

        const food = body.groups.find((g) => g.kind === "food")?.items ?? [];
        expect(food.map((i) => i.food_id)).toEqual([QUICK_FOOD]);
        const history =
            body.groups.find((g) => g.kind === "history")?.items ?? [];
        expect(history.map((i) => [i.meal_id, i.meal_kcal])).toEqual([
            [LATEST, 200],
            [OLDER, 300],
        ]);
        for (const row of history) expect(row).not.toHaveProperty("food_id");
    });

    test("the prefill link of a quick log's meal opens it as that meal", async () => {
        installFakeApi();
        apiForLog();
        fakeApi.on("GET", `/api/v1/nutrition/meals/${LATEST}`, () => ({
            json: latest,
        }));
        fakeApi.on("GET", "/api/v1/foods/food-rows", () => ({
            json: catalog,
        }));
        fakeApi.on("GET", "/api/v1/recipes/recipe-rows", () => ({
            json: noRecipes,
        }));
        const res = await app.request(`http://test/api/log/meal/${LATEST}`, {
            headers: { cookie: testSessionCookie(ALICE) },
        });

        expect(res.status).toBe(200);
        const row = (await res.json()) as Row;
        expect(row).toMatchObject({
            source: "meal",
            meal_id: LATEST,
            meal_kcal: 200,
        });
        expect(row).not.toHaveProperty("food_id");
    });
});
