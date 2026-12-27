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
    problem,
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

/** The api's Today page, empty: what a refused sheet is drawn over. */
function answerToday() {
    const profile = {
        alcohol_tracking_enabled: false,
        hidden_nutrients: [],
        preferred_drink_unit: null,
        preferred_weight_unit: null,
        theme: null,
        timezone: NY,
        user_id: ALICE,
        widgets_enabled: true,
    };
    fakeApi.on("GET", "/api/v1/views/log-pages/today", async (req) => ({
        json: {
            viewer: await fakeApi.me(req.userId!),
            page: {
                date: "2026-12-12",
                today: "2026-12-12",
                household_today: "2026-12-12",
                goal_days: [],
                goals: null,
                latest_weight: null,
                logged_dates: [],
                meals: [],
                subject_id: ALICE,
                subject_name: null,
                subject_profile: profile,
                viewer_profile: profile,
                week_meals: [],
                week_water: [],
            },
        },
    }));
    fakeApi.on("GET", "/api/v1/views/app-pages/shell", async (req) => ({
        json: { viewer: await fakeApi.me(req.userId!), page: null },
    }));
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

describe("a quick log's Name as the web sends it", () => {
    const quick = {
        calories: "850",
        protein_g: "35",
        carbs_g: "90",
        fat_g: "38",
        meal_type: "dinner",
        return_to: "/",
    };

    /** The Name the web sent the api for a quick log typed under `name`. */
    async function sentFor(name: string): Promise<unknown> {
        installFakeApi();
        const posted = apiForLog();
        const res = await submit("/log/quick", {
            ...quick,
            description: name,
        });
        expect(res.status).toBe(303);
        expect(posted).toHaveLength(1);
        return posted[0]!.description;
    }

    // What counts as blank is JavaScript's trim, as the api's: the no-break
    // space, the line breaks and the other spaces of that set included.
    for (const [label, typed] of [
        ["empty", ""],
        ["spaces only", "   "],
        ["a no-break space", "\u00a0"],
        ["a tab", "\t"],
        ["spaces, a no-break space and a tab", " \u00a0\t "],
        ["a line break and an ideographic space", "\n\u3000"],
    ] as const) {
        test(`a Name that is ${label} is sent as Quick calories`, async () => {
            expect(await sentFor(typed)).toBe("Quick calories");
        });
    }

    test("a Name with text in it is sent exactly as typed, the spaces around it too", async () => {
        expect(await sentFor(" Burrito ")).toBe(" Burrito ");
        expect(await sentFor("\u00a0Burrito")).toBe("\u00a0Burrito");
    });
});

describe("a quick log the api refuses with a 422", () => {
    const NAME_REFUSAL = "Name what you ate, so it can be saved as a food.";

    /** Posts the quick sheet, the api refusing the meal with `extra` on its 422. */
    async function refused(
        extra: Record<string, unknown>,
        detail?: string,
        description = "Quick calories",
    ) {
        installFakeApi();
        apiForLog();
        fakeApi.on("POST", "/api/v1/nutrition/meals", () =>
            problem(422, "invalid_input", detail, extra),
        );
        answerToday();
        const res = await submit("/log/quick", {
            calories: "850",
            protein_g: "35",
            carbs_g: "90",
            fat_g: "38",
            description,
            meal_type: "dinner",
            return_to: "/",
        });
        const html = await res.text();
        const start = html.indexOf('id="fd-log-quick-cal"');
        expect(start).toBeGreaterThan(-1);
        return {
            status: res.status,
            sheet: html.slice(start, html.indexOf("</dialog>", start)),
        };
    }

    const nameInput = (sheet: string) =>
        /<input[^>]*name="description"[^>]*>/.exec(sheet)![0];

    test("one that names the description is shown by the Name field, not as the sheet's top line", async () => {
        const { status, sheet } = await refused(
            { field: "description" },
            NAME_REFUSAL,
        );
        expect(status).toBe(400);
        expect(sheet).toContain(
            `<span class="fd-field__error" id="fd-log-quick-name-error">${NAME_REFUSAL}</span>`,
        );
        expect(nameInput(sheet)).toContain('aria-invalid="true"');
        expect(sheet).not.toContain("fd-log-error");
        expect(nameInput(sheet)).toContain('value="Quick calories"');
    });

    test("one that names the description opens the sheet with the focus asked of the Name field, and no other refusal does", async () => {
        const name = await refused({ field: "description" }, NAME_REFUSAL);
        expect(nameInput(name.sheet)).toContain('data-fd-autofocus=""');
        expect(name.sheet.split("data-fd-autofocus").length - 1).toBe(1);
        const other = await refused(
            { field: "calories" },
            "Calories are more than a day can hold.",
        );
        expect(other.sheet).not.toContain("autofocus");
    });

    // The sheet's own new submit key is the one thing a second drawing changes.
    const drawn = (sheet: string) =>
        sheet.replace(/(name="submit_key" value=")[^"]*/, "$1-");

    test("a Name of spaces only is refused by the Name field, which is drawn as an empty Name is", async () => {
        const empty = await refused({ field: "description" }, NAME_REFUSAL, "");
        for (const typed of ["   ", "\u00a0", "\t"]) {
            const blank = await refused(
                { field: "description" },
                NAME_REFUSAL,
                typed,
            );
            expect(blank.status).toBe(400);
            expect(blank.sheet).toContain(
                `<span class="fd-field__error" id="fd-log-quick-name-error">${NAME_REFUSAL}</span>`,
            );
            expect(nameInput(blank.sheet)).toContain('value="Quick calories"');
            expect(nameInput(blank.sheet)).toContain('data-fd-autofocus=""');
            expect(drawn(blank.sheet)).toBe(drawn(empty.sheet));
        }
    });

    test("one that names another field is the sheet's top line, and the Name field has no error", async () => {
        const detail = "Calories are more than a day can hold.";
        const { status, sheet } = await refused({ field: "calories" }, detail);
        expect(status).toBe(400);
        expect(sheet).toContain(
            `<p class="fd-log-error" role="alert">${detail}</p>`,
        );
        expect(sheet).not.toContain("fd-field__error");
        expect(sheet).not.toContain("fd-log-quick-name-error");
        expect(nameInput(sheet)).not.toContain("aria-invalid");
        expect(nameInput(sheet)).not.toContain("aria-describedby");
    });

    test("one that names no field is the sheet's top line too, and the Name field has no error", async () => {
        const detail = "That meal cannot be saved.";
        const { status, sheet } = await refused({}, detail);
        expect(status).toBe(400);
        expect(sheet).toContain(
            `<p class="fd-log-error" role="alert">${detail}</p>`,
        );
        expect(sheet).not.toContain("fd-field__error");
        expect(nameInput(sheet)).not.toContain("aria-invalid");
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

describe("a quick-logged food in the log search and the log sheet's write", () => {
    const BURRITO = "99999999-9999-4999-8999-999999999901";
    const PLAIN = "99999999-9999-4999-8999-999999999902";
    const NOT_MINE = "99999999-9999-4999-8999-999999999903";
    const MEAL = "88888888-8888-4888-8888-888888888811";
    const OLD_MEAL = "88888888-8888-4888-8888-888888888812";

    function foodRow(patch: Record<string, unknown>) {
        return {
            id: BURRITO,
            household_id: HOUSEHOLD.id,
            kind: "food",
            name: "Burrito",
            normalized_name: "burrito",
            brand: null,
            default_unit: "each",
            grams_per_each: null,
            grams_per_ml: null,
            serving: null,
            nutrition_basis: null,
            calories: 850,
            protein_g: 35,
            carbs_g: 90,
            fat_g: 38,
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
            quick_logged: true,
            per_serving: true,
            ...patch,
        };
    }

    // The numbers in use when a usual product with numbers stands behind it.
    const underUsual = {
        calories: 200,
        protein_g: 8,
        carbs_g: 25,
        fat_g: 7,
        fiber_g: null,
        sugar_g: null,
        saturated_fat_g: null,
        alcohol_g: null,
        caffeine_mg: null,
        nutrition_source: "openfoodfacts",
        nutrition_basis: "100g",
        grams_per_each: 250,
        grams_per_ml: null,
        allergens: [],
        usual_store_id: null,
        usual_amount: null,
        product: { id: "market", name: "Market burrito", brand: "Market" },
    };

    const noRecipes = {
        recipes: [],
        ingredients: [],
        overrides: [],
        portions: [],
        imports: [],
        favourite_ids: [],
    };

    function catalogOf(...foods: Record<string, unknown>[]) {
        return {
            foods,
            aliases: [],
            barcoded_food_ids: [],
            extra: [],
        };
    }

    function meal(
        id: string,
        loggedAt: string,
        typed: boolean,
        quick: string | null,
    ) {
        return {
            id,
            user_id: ALICE,
            logged_at: loggedAt,
            meal_type: "dinner",
            description: "Burrito",
            calories: 850,
            protein_g: 35,
            carbs_g: 90,
            fat_g: 38,
            fiber_g: null,
            sugar_g: null,
            alcohol_g: null,
            caffeine_mg: null,
            servings: null,
            notes: null,
            idempotency_key: null,
            log_batch_id: null,
            later_in_batch: 0,
            locked: false,
            quick_food_id: quick,
            items: [
                {
                    id: `${id.slice(0, -2)}f1`,
                    meal_id: id,
                    user_id: ALICE,
                    household_id: HOUSEHOLD.id,
                    food_id: BURRITO,
                    recipe_id: null,
                    label: "Burrito",
                    amount: 1,
                    unit: "each",
                    grams: null,
                    portions: null,
                    calories: 850,
                    protein_g: 35,
                    carbs_g: 90,
                    fat_g: 38,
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

    function page(foods: unknown, over: Record<string, unknown> = {}) {
        return {
            rate_limit: 30,
            rate_remaining: 29,
            timezone: NY,
            recent: false,
            history: [],
            foods,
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
        quick_food_id?: string;
        per_serving?: boolean;
        unit_hints: string[];
        kcal_per_100g?: number;
        grams_per_each?: number;
    };
    type Body = { groups: { kind: string; items: Row[] }[] };

    async function search(p: unknown, q: string): Promise<Body> {
        installFakeApi();
        apiForLog();
        fakeApi.on("GET", "/api/v1/views/log-pages/search", () => ({
            json: { page: p },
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

    const rowsOf = (body: Body, kind: string) =>
        body.groups.find((g) => g.kind === kind)?.items ?? [];

    test("a food of one serving's numbers is a row of per serving, offered by each alone", async () => {
        const body = await search(
            page(
                catalogOf(
                    // A weight a quick log keeps from an old edit changes nothing.
                    foodRow({
                        grams_per_each: 340,
                        effective: {
                            ...underUsual,
                            calories: 850,
                            grams_per_each: 340,
                            product: null,
                        },
                    }),
                ),
            ),
            "burrito",
        );
        const [row] = rowsOf(body, "food");
        expect(row).toMatchObject({
            food_id: BURRITO,
            per_serving: true,
            unit_hints: ["each"],
            kcal_per_100g: 850,
        });
    });

    test("under a usual product with numbers the row reads the usual's per 100 g and offers grams", async () => {
        const body = await search(
            page(
                catalogOf(
                    foodRow({ per_serving: false, effective: underUsual }),
                ),
            ),
            "burrito",
        );
        const [row] = rowsOf(body, "food");
        expect(row).toMatchObject({
            food_id: BURRITO,
            kcal_per_100g: 200,
            grams_per_each: 250,
            unit_hints: ["g", "each"],
        });
        expect(row).not.toHaveProperty("per_serving");
    });

    test("a food that is not quick-logged reads its own columns, as it always did", async () => {
        const body = await search(
            page(
                catalogOf(
                    foodRow({
                        id: PLAIN,
                        name: "Plain burrito",
                        normalized_name: "plain burrito",
                        quick_logged: false,
                        per_serving: false,
                        grams_per_each: 340,
                        // Even where the api's effective numbers differ.
                        effective: underUsual,
                    }),
                ),
            ),
            "burrito",
        );
        const [row] = rowsOf(body, "food");
        expect(row).toMatchObject({
            food_id: PLAIN,
            kcal_per_100g: 850,
            grams_per_each: 340,
            unit_hints: ["g", "each"],
        });
        expect(row).not.toHaveProperty("per_serving");
    });

    test("its fridge stock reads the same way", async () => {
        const body = await search(
            page(catalogOf(foodRow({ archived_at: "2026-12-01T00:00:00Z" })), {
                fridge: {
                    today: "2026-12-12",
                    locations: [],
                    items: [
                        {
                            id: "55555555-5555-4555-8555-555555555501",
                            household_id: HOUSEHOLD.id,
                            location_id: "66666666-6666-4666-8666-666666666666",
                            kind: "food",
                            display_name: "Burrito",
                            amount: 2,
                            unit: "each",
                            food_id: BURRITO,
                            purchased_on: null,
                            opened_on: null,
                            expires_on: null,
                        },
                    ],
                },
            }),
            "burrito",
        );
        const [row] = rowsOf(body, "stock");
        expect(row).toMatchObject({
            food_id: BURRITO,
            per_serving: true,
            unit_hints: ["each"],
            kcal_per_100g: 850,
        });
    });

    test("the prefill link of an ordinary log of the food reads the numbers in use: under a usual with numbers 200 per 100 g with grams, not 850 with each", async () => {
        async function prefill(row: Record<string, unknown>) {
            installFakeApi();
            apiForLog();
            fakeApi.on("GET", `/api/v1/nutrition/meals/${MEAL}`, () => ({
                json: meal(MEAL, "2026-12-12T12:00:00Z", false, null),
            }));
            fakeApi.on("GET", "/api/v1/foods/food-rows", () => ({
                json: catalogOf(row),
            }));
            fakeApi.on("GET", "/api/v1/recipes/recipe-rows", () => ({
                json: noRecipes,
            }));
            const res = await app.request(`http://test/api/log/meal/${MEAL}`, {
                headers: { cookie: testSessionCookie(ALICE) },
            });
            expect(res.status).toBe(200);
            return (await res.json()) as Row;
        }
        const under = await prefill(
            foodRow({ per_serving: false, effective: underUsual }),
        );
        expect(under).toMatchObject({
            meal_id: MEAL,
            food_id: BURRITO,
            kcal_per_100g: 200,
            grams_per_each: 250,
            unit_hints: ["g", "each"],
        });
        expect(under).not.toHaveProperty("per_serving");
        // The same food with its own numbers in use: per serving, by each alone.
        const own = await prefill(
            foodRow({
                effective: { ...underUsual, calories: 850, product: null },
            }),
        );
        expect(own).toMatchObject({
            meal_id: MEAL,
            food_id: BURRITO,
            kcal_per_100g: 850,
            per_serving: true,
            unit_hints: ["each"],
        });
    });

    test("a past quick log carries the food the api named, and one with no mark carries none", async () => {
        const body = await search(
            page(catalogOf(foodRow({})), {
                history: [
                    meal(MEAL, "2026-12-12T12:00:00Z", true, BURRITO),
                    meal(OLD_MEAL, "2026-12-11T12:00:00Z", true, null),
                ],
            }),
            "burrito",
        );
        const history = rowsOf(body, "history");
        expect(history.find((r) => r.meal_id === MEAL)?.quick_food_id).toBe(
            BURRITO,
        );
        expect(history.find((r) => r.meal_id === OLD_MEAL)).not.toHaveProperty(
            "quick_food_id",
        );
    });

    describe("listed once, as its newest logged row", () => {
        const NEWEST = "88888888-8888-4888-8888-888888888813";
        const logs = () => [
            meal(OLD_MEAL, "2026-12-10T12:00:00Z", true, BURRITO),
            meal(NEWEST, "2026-12-12T12:00:00Z", true, BURRITO),
            meal(MEAL, "2026-12-11T12:00:00Z", true, BURRITO),
        ];
        const fridgeOf = (...ids: string[]) => ({
            today: "2026-12-12",
            locations: [],
            items: ids.map((id, i) => ({
                id: `55555555-5555-4555-8555-55555555550${i}`,
                household_id: HOUSEHOLD.id,
                location_id: "66666666-6666-4666-8666-666666666666",
                kind: "food",
                display_name: "Burrito",
                amount: 2,
                unit: "each",
                food_id: id,
                purchased_on: null,
                opened_on: null,
                expires_on: null,
            })),
        });

        test("three logs of it are one row, the newest, however the api ordered them", async () => {
            const body = await search(
                page(catalogOf(foodRow({})), { history: logs() }),
                "burrito",
            );
            expect(rowsOf(body, "history").map((r) => r.meal_id)).toEqual([
                NEWEST,
            ]);
            expect(rowsOf(body, "history")[0]).toMatchObject({
                quick_food_id: BURRITO,
            });
        });

        test("the food's row and its stock row stay in the answer, for the sheet to hide when the logged row shows", async () => {
            const body = await search(
                page(catalogOf(foodRow({})), {
                    history: logs(),
                    fridge: fridgeOf(BURRITO),
                }),
                "burrito",
            );
            expect(body.groups.map((g) => g.kind)).toEqual(["food", "history"]);
            expect(rowsOf(body, "food")[0]).toMatchObject({ food_id: BURRITO });
        });

        test("where the list's limit cuts off the logged row, the food is there to show", async () => {
            installFakeApi();
            apiForLog();
            fakeApi.on("GET", "/api/v1/views/log-pages/search", () => ({
                json: {
                    page: page(catalogOf(foodRow({})), {
                        history: logs(),
                        fridge: fridgeOf(BURRITO),
                    }),
                },
            }));
            fakeApi.on("GET", "/api/v1/views/log-pages/search/off", () => ({
                json: { hits: [], barcode_food_ids: {} },
            }));
            const res = await app.request(
                "http://test/api/log/search?q=burrito&limit=1",
                { headers: { cookie: testSessionCookie(ALICE) } },
            );
            const body = (await res.json()) as Body;
            expect(body.groups.map((g) => g.kind)).toEqual(["food"]);
            expect(rowsOf(body, "food")[0]).toMatchObject({ food_id: BURRITO });
        });

        test("a query that matches the food but not the meal's words lists the food", async () => {
            const body = await search(
                page(catalogOf(foodRow({})), { history: [] }),
                "burr",
            );
            expect(body.groups.map((g) => g.kind)).toEqual(["food"]);
        });

        test("the empty query lists it once, with its other logs and no stock row", async () => {
            const soup = {
                ...meal(
                    "88888888-8888-4888-8888-888888888820",
                    "2026-12-09T12:00:00Z",
                    false,
                    null,
                ),
                description: "Soup",
            };
            const body = await search(
                page(catalogOf(foodRow({})), {
                    recent: false,
                    history: [...logs(), soup],
                    fridge: fridgeOf(BURRITO),
                }),
                "",
            );
            expect(body.groups.map((g) => g.kind)).toEqual(["history"]);
            expect(rowsOf(body, "history").map((r) => r.meal_id)).toEqual([
                NEWEST,
                soup.id,
            ]);
        });

        test("a food whose mark has gone lists every log as an ordinary meal's", async () => {
            const body = await search(
                page(
                    catalogOf(
                        foodRow({ quick_logged: false, per_serving: false }),
                    ),
                    {
                        history: [
                            meal(OLD_MEAL, "2026-12-10T12:00:00Z", true, null),
                            meal(NEWEST, "2026-12-12T12:00:00Z", true, null),
                        ],
                    },
                ),
                "burrito",
            );
            expect(
                rowsOf(body, "history")
                    .map((r) => r.meal_id)
                    .sort(),
            ).toEqual([NEWEST, OLD_MEAL].sort());
        });
    });

    test("an ordinary meal of the food names no quick food", async () => {
        const body = await search(
            page(catalogOf(foodRow({})), {
                history: [meal(MEAL, "2026-12-12T12:00:00Z", false, null)],
            }),
            // The food's own row would take the same food from the log's.
            "dinner",
        );
        const [row] = rowsOf(body, "history");
        expect(row).not.toHaveProperty("quick_food_id");
        // It names its food, as an ordinary log does, with the one-serving mark.
        expect(row).toMatchObject({ food_id: BURRITO, per_serving: true });
        expect(row!.unit_hints).toEqual(["each"]);
    });

    describe("the log sheet's write", () => {
        async function log(foods: unknown, fields: Record<string, string>) {
            const posted = apiForLog();
            fakeApi.on("GET", "/api/v1/foods/food-rows", () => ({
                json: foods,
            }));
            fakeApi.on("GET", "/api/v1/recipes/recipe-rows", () => ({
                json: noRecipes,
            }));
            const res = await submit("/log", {
                food_id: BURRITO,
                display_name: "Burrito",
                meal_type: "dinner",
                return_to: "/",
                ...fields,
            });
            return { res, posted };
        }

        test("2 each of a food of one serving's numbers is written, not refused", async () => {
            installFakeApi();
            const { res, posted } = await log(catalogOf(foodRow({})), {
                amount: "2",
                unit: "each",
            });
            expect(res.status).toBe(303);
            expect(posted).toHaveLength(1);
            expect(posted[0]!.items).toEqual([
                { food_id: BURRITO, amount: 2, unit: "each" },
            ]);
        });

        test("under a usual product with numbers 300 g is written", async () => {
            installFakeApi();
            const { res, posted } = await log(
                catalogOf(
                    foodRow({ per_serving: false, effective: underUsual }),
                ),
                { amount: "300", unit: "g" },
            );
            expect(res.status).toBe(303);
            expect(posted[0]!.items).toEqual([
                { food_id: BURRITO, amount: 300, unit: "g" },
            ]);
        });

        // The units the write accepts are those of the numbers in use. The
        // food's own columns here are a serving's (no weight, no volume); the
        // usual product's numbers are what the log is made from.
        test("under a usual product with numbers per 100 ml, 300 ml is written and 300 g is refused", async () => {
            installFakeApi();
            const foods = catalogOf(
                foodRow({
                    per_serving: false,
                    effective: {
                        ...underUsual,
                        nutrition_basis: "100ml",
                        grams_per_each: null,
                    },
                }),
            );
            const ok = await log(foods, { amount: "300", unit: "ml" });
            expect(ok.res.status).toBe(303);
            expect(ok.posted[0]!.items).toEqual([
                { food_id: BURRITO, amount: 300, unit: "ml" },
            ]);
            answerToday();
            const refused = await log(foods, { amount: "300", unit: "g" });
            expect(refused.res.status).toBe(400);
            expect(await refused.res.text()).toContain(
                "Unit “g” is not available for this food.",
            );
            expect(refused.posted).toHaveLength(0);
        });

        test("under a usual product that has a weight per piece, 2 each is written", async () => {
            installFakeApi();
            const foods = catalogOf(
                foodRow({ per_serving: false, effective: underUsual }),
            );
            const { res, posted } = await log(foods, {
                amount: "2",
                unit: "each",
            });
            expect(res.status).toBe(303);
            expect(posted[0]!.items).toEqual([
                { food_id: BURRITO, amount: 2, unit: "each" },
            ]);
        });
    });

    test("the other food's row is not changed by the mark of this one", async () => {
        const body = await search(
            page(
                catalogOf(
                    foodRow({}),
                    foodRow({
                        id: NOT_MINE,
                        name: "Burrito bowl",
                        normalized_name: "burrito bowl",
                        quick_logged: false,
                        per_serving: false,
                        grams_per_each: 300,
                    }),
                ),
            ),
            "burrito",
        );
        const rows = rowsOf(body, "food");
        const bowl = rows.find((r) => r.food_id === NOT_MINE)!;
        expect(bowl.unit_hints).toEqual(["g", "each"]);
        expect(bowl).not.toHaveProperty("per_serving");
    });
});
