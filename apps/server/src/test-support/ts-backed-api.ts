// The api's Settings and Household answers over the TS stores, for the web's
// tests while those stores still exist (P15-P18).
//
// A route test mocks the TS db (a memory test) or runs on the test database (a
// db test); either way the data it set up lives behind the TS functions. These
// handlers answer the api paths the rewired pages call from those same
// functions, in the api's wire shape, so the web's adapter (the call it makes,
// the status it maps, the page it renders) is what those tests exercise. The
// real api is held to the same contract by its own suite and the page goldens.
// Every import is dynamic, so a test's `mock.module` applies.
import { problem, type FakeApi, type FakeRequest } from "./fake-api.js";
import type { HouseholdMember } from "../household.js";
import { installTsBackedRecipes } from "./ts-backed-recipes.js";
import {
    installTsBackedGrocery,
    installTsBackedKitchen,
    installTsBackedStores,
    installTsBackedUsuals,
    installTsBackedFoodPages,
} from "./ts-backed-kitchen.js";

type Json = Record<string, unknown>;

export async function caller(req: FakeRequest) {
    const { getHouseholdMembership } = await import("../db/household.js");
    const { runAsSystem } = await import("../db/actor.js");
    if (!req.userId) return null;
    const userId = req.userId;
    return runAsSystem("test api caller", () => getHouseholdMembership(userId));
}

function body(req: FakeRequest): Json {
    return (req.body as Json | undefined) ?? {};
}

function refused(err: unknown, status = 422): Response {
    const message = err instanceof Error ? err.message : String(err);
    return problem(
        status,
        status === 403 ? "forbidden" : "invalid_input",
        message,
    );
}

async function profileOut(userId: string): Promise<Json> {
    const profiles = await import("../db/profiles.js");
    const p = await profiles.getProfile(userId);
    return {
        user_id: userId,
        timezone: p?.timezone ?? null,
        preferred_weight_unit: profiles.preferredWeightUnitFromProfile(p),
        preferred_drink_unit: profiles.preferredDrinkUnitFromProfile(p),
        widgets_enabled: profiles.widgetsEnabledFromProfile(p),
        alcohol_tracking_enabled: profiles.alcoholTrackingEnabledFromProfile(p),
        hidden_nutrients: profiles.hiddenNutrientsFromProfile(p),
        theme: p?.theme === "light" || p?.theme === "dark" ? p.theme : null,
    };
}

const GOAL_FIELDS = [
    "daily_calories",
    "daily_protein_g",
    "daily_carbs_g",
    "daily_fat_g",
    "daily_fiber_g",
    "daily_sugar_g",
    "daily_alcohol_g",
    "daily_caffeine_mg",
    "daily_water_ml",
    "target_weight_g",
    "goal_name",
    "goal_note",
    "goals_set_on",
] as const;

function goalsOut(row: Record<string, unknown> | null): Json | null {
    if (!row) return null;
    return Object.fromEntries(GOAL_FIELDS.map((f) => [f, row[f] ?? null]));
}

async function goalsView(userId: string): Promise<Json> {
    const nutrition = await import("../db/nutrition.js");
    const profiles = await import("../db/profiles.js");
    const { todayInTz } = await import("../domain/tz.js");
    const tz = profiles.timezoneFromProfile(await profiles.getProfile(userId));
    const goals = goalsOut(
        (await nutrition.getNutritionGoals(userId)) as Json | null,
    );
    return { goals, date: todayInTz(tz ?? "UTC"), for_date: goals };
}

async function settingsOut(householdId: string): Promise<Json> {
    const household = await import("../db/household.js");
    const { liveSettingsStore } = await import("../db/settings.js");
    const { householdTimezone } = await import("../household.js");
    const profiles = await import("../db/profiles.js");
    const { validateTz } = await import("../domain/tz.js");
    const [config, plurals, location, members] = await Promise.all([
        household.getHouseholdConfig(householdId),
        household.getPluralsSameFood(householdId),
        liveSettingsStore().getLocation(householdId),
        household.listHouseholdMembers(householdId),
    ]);
    // oxlint-disable-next-line foodable/no-raw-role-check -- finds the owner's row, as the api does
    const ownerId = members.find((m) => m.role === "owner")?.userId;
    const owner = ownerId ? await profiles.getProfile(ownerId) : null;
    const stored = config.preferences.timezone;
    const restock = config.preferences.restock;
    return {
        name: config.name,
        recipe_search_places: config.recipeSearchPlaces,
        preferences: {
            constraints: config.preferences.constraints ?? [],
            budget: config.preferences.budget ?? null,
            shopping_cadence: config.preferences.shoppingCadence ?? null,
            social_readers: config.preferences.socialReaders,
        },
        timezone: stored ?? null,
        effective_timezone: householdTimezone(config.preferences, owner),
        timezone_defaulted:
            !(stored != null && validateTz(stored)) &&
            !(owner?.timezone != null && validateTz(owner.timezone)),
        restock_enabled: restock.enabled,
        restock_weekday: restock.weekday,
        restock_time: restock.time,
        restock_last_run_on: restock.lastRunOn,
        restock_last_run_added: restock.lastRunAdded ?? null,
        plurals_same_food: plurals,
        location,
    };
}

/** Answers the rewired Settings and Household paths from the TS stores. */
/**
 * The api's share view over the TS stores: the per-IP budget, the token's life,
 * and `mcp-share-links` as the TS flags evaluate it for the link's creator, so a
 * db test of `/s/` sets the flag as before.
 */
async function shareAdmission(
    req: FakeRequest,
    token: string,
    document: boolean,
) {
    const { rateLimitKeyForIp } = await import("../client-ip.js");
    const { checkShareRateLimit } = await import("../rate-limit.js");
    const { liveShareLinkStore } = await import("../db/share-links.js");
    const { resolveShareToken } = await import("../domain/sharing.js");
    const { now } = await import("../domain/clock.js");
    const ip = req.raw.headers.get("x-foodable-client-ip") ?? "unknown";
    const budget = await checkShareRateLimit(rateLimitKeyForIp(ip));
    if (!budget.allowed) {
        return problem(
            429,
            "rate_limited",
            undefined,
            {},
            {
                "retry-after": String(budget.retryAfterSeconds ?? 60),
            },
        );
    }
    const link = await resolveShareToken(liveShareLinkStore(), token, now());
    if (!link || !(await tsShareLinksEnabledFor(link))) {
        return problem(404, "not_found");
    }
    // The object, read as the link's household (row level security confines
    // it there, whatever `targetId` names).
    const { withActor } = await import("../db/actor.js");
    const { liveRecipesStore } = await import("../db/recipes.js");
    const { liveGroceryStore } = await import("../db/grocery.js");
    const { liveSettingsStore } = await import("../db/settings.js");
    const { liveFoodsStore } = await import("../db/foods.js");
    const { loadShareDocument, loadShareView } =
        await import("../web/routes/share-links-load.js");
    const shown = await withActor<object | null>(
        { kind: "household", householdId: link.householdId },
        () =>
            document
                ? loadShareDocument(link, {
                      recipes: liveRecipesStore(),
                      foods: liveFoodsStore(),
                  })
                : loadShareView(link, {
                      recipes: liveRecipesStore(),
                      grocery: liveGroceryStore(),
                      settings: liveSettingsStore(),
                  }),
    );
    if (!shown) return problem(404, "not_found");
    return { json: shown as unknown as Json };
}

async function tsShareLinksEnabledFor(
    link: import("../domain/sharing.js").ShareLink,
): Promise<boolean> {
    const { withActor } = await import("../db/actor.js");
    const { getHouseholdMembership } = await import("../db/household.js");
    const { buildFlagContext } = await import("../flags.js");
    const { isViewerFlagOn, loadViewerFlags } =
        await import("../viewer-flags.js");
    const member =
        link.createdBy === null
            ? null
            : await withActor(
                  { kind: "household", householdId: link.householdId },
                  () =>
                      getHouseholdMembership(link.createdBy!, link.householdId),
              );
    const flags = await loadViewerFlags(
        buildFlagContext({
            auth:
                link.createdBy === null
                    ? { kind: "household", householdId: link.householdId }
                    : { kind: "user", userId: link.createdBy },
            member,
            householdId: link.householdId,
        }),
    );
    return isViewerFlagOn(flags, "mcp-share-links");
}

// The composite views (I8), composed as the api composes them: `/me` and each
// part read through the fake itself, so a test's own answer for a part (a
// refusal, a stall) is what the view answers too.
/** Marks the reads a composed view makes, so a test can tell them from the web's. */
export const VIEW_PART_HEADER = "x-fake-view-part";

const VIEWS: Record<string, Record<string, string>> = {
    "/api/v1/views/settings": { profile: "/api/v1/profile/profiles/me" },
    "/api/v1/views/settings/goals": {
        profile: "/api/v1/profile/profiles/me",
        goals: "/api/v1/goals/daily-goals/me",
        days: "/api/v1/goals/daily-goals/me/days",
    },
    "/api/v1/views/settings/ai-connections": {
        profile: "/api/v1/profile/profiles/me",
        connections: "/api/v1/household/ai-connections",
        permissions: "/api/v1/household/agent-permissions",
        actions: "/api/v1/agent/actions",
        members: "/api/v1/household/members",
    },
    "/api/v1/views/settings/household": {
        profile: "/api/v1/profile/profiles/me",
        settings: "/api/v1/household/settings",
        members: "/api/v1/household/members",
        stores: "/api/v1/kitchen/stores?limit=500",
        places: "/api/v1/kitchen/fridge-locations?limit=500",
        links: "/api/v1/recipes/share-links",
    },
    "/api/v1/views/settings/household/invites": {
        profile: "/api/v1/profile/profiles/me",
        settings: "/api/v1/household/settings",
        invites: "/api/v1/household/invites",
    },
    "/api/v1/views/kitchen-pages/fridge": {
        profile: "/api/v1/profile/profiles/me",
        fridge: "/api/v1/kitchen/fridge-rows",
        foods: "/api/v1/foods/food-rows",
        grocery: "/api/v1/kitchen/grocery-rows",
        score: "/api/v1/foods/score-settings/me",
    },
    // `{also}`: the foods the list and the fridge name, read after them.
    "/api/v1/views/kitchen-pages/groceries": {
        profile: "/api/v1/profile/profiles/me",
        grocery: "/api/v1/kitchen/grocery-rows",
        fridge: "/api/v1/kitchen/fridge-rows",
        rules: "/api/v1/rules",
        score: "/api/v1/foods/score-settings/me",
        dismissals: "/api/v1/notices/dismissals",
        foods: "/api/v1/foods/food-rows?{also}",
    },
    "/api/v1/views/kitchen-pages/usuals": {
        profile: "/api/v1/profile/profiles/me",
        foods: "/api/v1/foods/food-rows",
        grocery: "/api/v1/kitchen/grocery-rows",
        settings: "/api/v1/household/settings",
    },
    "/api/v1/views/settings/stores": {
        profile: "/api/v1/profile/profiles/me",
        grocery: "/api/v1/kitchen/grocery-rows",
        rules: "/api/v1/rules",
    },
    "/api/v1/views/settings/places": {
        profile: "/api/v1/profile/profiles/me",
        fridge: "/api/v1/kitchen/fridge-rows",
    },
    "/api/v1/views/settings/saved": {
        profile: "/api/v1/profile/profiles/me",
        foods: "/api/v1/foods/food-rows",
        recipes: "/api/v1/recipes/recipe-rows?ingredients=false",
    },
    // The recipe pages (P17): `{also}` is every food the rows read before it name.
    "/api/v1/views/recipe-pages/list": {
        profile: "/api/v1/profile/profiles/me",
        recipes: "/api/v1/recipes/recipe-rows",
        fridge: "/api/v1/kitchen/fridge-rows",
        week: "/api/v1/recipes/plan-rows",
        foods: "/api/v1/foods/food-rows?{also}",
    },
    "/api/v1/views/recipe-pages/recipes/{recipe_id}": {
        profile: "/api/v1/profile/profiles/me",
        recipes: "/api/v1/recipes/recipe-rows?recipe_id={recipe_id}",
        members: "/api/v1/household/members",
        fridge: "/api/v1/kitchen/fridge-rows",
        foods: "/api/v1/foods/food-rows?{also}",
        grocery: "/api/v1/kitchen/grocery-rows",
        upcoming: "/api/v1/recipes/plan-rows?days=57&versions=false",
    },
    "/api/v1/views/recipe-pages/week": {
        profile: "/api/v1/profile/profiles/me",
        week: "/api/v1/recipes/plan-rows",
        recipes: "/api/v1/recipes/recipe-rows",
        fridge: "/api/v1/kitchen/fridge-rows",
        foods: "/api/v1/foods/food-rows?{also}",
    },
    // `links` is null while `mcp-share-links` is off (the part's 404).
    "/api/v1/views/settings/shared-links": {
        profile: "/api/v1/profile/profiles/me",
        links: "/api/v1/recipes/share-links",
        recipes: "/api/v1/recipes/recipe-rows?ingredients=false",
        members: "/api/v1/household/members",
        timezone: "/api/v1/household/settings",
    },
    "/api/v1/views/settings/possible-duplicates": {
        profile: "/api/v1/profile/profiles/me",
        duplicates: "/api/v1/foods/possible-duplicates",
    },
    // `product` is null when the food is not found (the part's 404).
    "/api/v1/views/kitchen-pages/products/{food_id}": {
        profile: "/api/v1/profile/profiles/me",
        product: "/api/v1/foods/foods/{food_id}/product-page",
        fridge: "/api/v1/kitchen/fridge-rows",
        grocery: "/api/v1/kitchen/grocery-rows",
    },
};

/** Parts a view answers as null when they are not found. */
const NULL_WHEN_NOT_FOUND = new Set(["product", "links"]);

/** `also=<id>` for each food the page's list lines and fridge items name. */
function alsoQuery(page: Json): string {
    const recipes = page.recipes as
        { ingredients?: Json[]; overrides?: Json[] } | undefined;
    const rows = [
        ...(recipes?.ingredients ?? []),
        ...(recipes?.overrides ?? []),
        ...((page.week as { overrides?: Json[] } | undefined)?.overrides ?? []),
        ...((page.grocery as { lines?: Json[] } | undefined)?.lines ?? []),
        ...((page.fridge as { items?: Json[] } | undefined)?.items ?? []),
    ];
    const ids = [
        ...new Set(
            rows.flatMap((row) =>
                typeof row.food_id === "string" ? [row.food_id] : [],
            ),
        ),
    ];
    return ids.map((id) => `also=${encodeURIComponent(id)}`).join("&");
}

async function composedView(
    fake: FakeApi,
    req: FakeRequest,
    parts: Record<string, string>,
    params: Record<string, string> = {},
): Promise<Response> {
    const read = (path: string) =>
        fake.fetch(`http://api.test${path}`, {
            headers: {
                cookie: req.raw.headers.get("cookie") ?? "",
                [VIEW_PART_HEADER]: "1",
            },
        });
    const me = await read("/api/v1/me");
    if (!me.ok) return me;
    const viewer = (await me.json()) as {
        household: { id: string } | null;
        allowed_actions: string[];
    };
    if (!viewer.household) return Response.json({ viewer, page: null });
    // The web reads a view before its guard opens the TS actor scope; the
    // TS-backed parts answer as the caller, as they did after the guard.
    const { actorFromAuthContext, withActor } = await import("../db/actor.js");
    return withActor(
        actorFromAuthContext(
            { kind: "user", userId: req.userId! },
            viewer.household.id,
        ),
        () => composedPage(read, viewer, parts, params),
    );
}

async function composedPage(
    read: (path: string) => Promise<Response>,
    viewer: { allowed_actions: string[] },
    parts: Record<string, string>,
    params: Record<string, string>,
): Promise<Response> {
    const page: Json = {};
    for (const [key, path] of Object.entries(parts)) {
        if (
            key === "invites" &&
            !viewer.allowed_actions.includes("member.manage")
        ) {
            page[key] = null;
            continue;
        }
        const filled = path.replace(/\{(\w+)\}/g, (whole, name: string) =>
            name === "also"
                ? alsoQuery(page)
                : name in params
                  ? encodeURIComponent(params[name]!)
                  : whole,
        );
        const res = await read(filled);
        if (res.status === 404 && NULL_WHEN_NOT_FOUND.has(key)) {
            page[key] = null;
            continue;
        }
        // A part refused: the view answers as that part did.
        if (!res.ok) return res;
        page[key] = await res.json();
    }
    if ("stores" in page) {
        page.store_count = (page.stores as { stores: unknown[] }).stores.length;
        page.place_count = (
            page.places as { locations: unknown[] }
        ).locations.length;
        page.share_link_count =
            (page.links as { links: unknown[] } | null)?.links.length ?? null;
        delete page.stores;
        delete page.places;
        delete page.links;
    }
    if (typeof page.timezone === "object" && page.timezone !== null) {
        page.timezone = (page.timezone as Json).effective_timezone;
    }
    return Response.json({ viewer, page });
}

export function installTsBackedApi(fake: FakeApi): void {
    for (const [path, parts] of Object.entries(VIEWS)) {
        fake.fallback("GET", path, (req, params) =>
            composedView(fake, req, parts, params),
        );
    }
    installTsBackedKitchen(fake);
    installTsBackedGrocery(fake);
    installTsBackedStores(fake);
    installTsBackedUsuals(fake);
    installTsBackedFoodPages(fake);
    installTsBackedRecipes(fake);

    // ---- the public share view (no sign-in)
    fake.fallback("GET", "/api/v1/recipes/share-views/{token}", (req, p) =>
        shareAdmission(req, p.token!, false),
    );
    fake.fallback(
        "GET",
        "/api/v1/recipes/share-views/{token}/document",
        (req, p) => shareAdmission(req, p.token!, true),
    );

    // ---- the person's own settings
    fake.fallback("GET", "/api/v1/profile/profiles/me", async (req) => ({
        json: await profileOut(req.userId!),
    }));
    fake.fallback("PATCH", "/api/v1/profile/profiles/me", async (req) => {
        const { upsertProfile } = await import("../db/profiles.js");
        const patch = { ...body(req) };
        await upsertProfile(req.userId!, patch as never);
        return { json: await profileOut(req.userId!) };
    });

    fake.fallback(
        "PUT",
        "/api/v1/profile/profiles/me/hidden-nutrients/{nutrient}",
        async (req, params) => {
            const { setNutrientHidden } = await import("../db/profiles.js");
            await setNutrientHidden(
                req.userId!,
                params.nutrient as "fiber" | "sugar" | "caffeine",
                body(req).hidden === true,
            );
            return { json: await profileOut(req.userId!) };
        },
    );

    // ---- goals
    fake.fallback("GET", "/api/v1/goals/daily-goals/me", async (req) => ({
        json: await goalsView(req.userId!),
    }));
    fake.fallback("PATCH", "/api/v1/goals/daily-goals/me", async (req) => {
        const nutrition = await import("../db/nutrition.js");
        const profiles = await import("../db/profiles.js");
        const { todayInTz } = await import("../domain/tz.js");
        const userId = req.userId!;
        const patch = body(req);
        const stored = (await nutrition.getNutritionGoals(
            userId,
        )) as Json | null;
        // The api records today as the day the goals were set when a target
        // changed; a name or note alone does not.
        // As the api compares (`changes_targets`): after the store's rounding.
        const asStored = (k: string, v: unknown) =>
            typeof v === "number" &&
            (k === "daily_calories" ||
                k === "daily_water_ml" ||
                k === "target_weight_g")
                ? Math.round(v)
                : v;
        const changes = Object.entries(patch).some(
            ([k, v]) =>
                k !== "goal_name" &&
                k !== "goal_note" &&
                (stored?.[k] ?? null) !== asStored(k, v),
        );
        const input: Json = { ...patch };
        if (changes) {
            const tz = profiles.timezoneFromProfile(
                await profiles.getProfile(userId),
            );
            input.goals_set_on = todayInTz(tz ?? "UTC");
        }
        await nutrition.upsertNutritionGoals(userId, input as never);
        return { json: await goalsView(userId) };
    });
    fake.fallback("GET", "/api/v1/goals/daily-goals/me/days", async (req) => {
        const { getAllGoalDays } = await import("../db/nutrition.js");
        return { json: await getAllGoalDays(req.userId!) };
    });
    fake.fallback(
        "DELETE",
        "/api/v1/goals/daily-goals/me/days/{date}",
        async (req, params) => {
            const { clearGoalDays } = await import("../db/nutrition.js");
            const member = await caller(req);
            if (!member) return problem(403, "no_household");
            await clearGoalDays(req.userId!, member.householdId, [
                params.date!,
            ]);
            return { status: 204 };
        },
    );
    fake.fallback("DELETE", "/api/v1/goals/daily-goals/me", async (req) => {
        const nutrition = await import("../db/nutrition.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const userId = req.userId!;
        const days = await nutrition.getAllGoalDays(userId);
        await nutrition.clearGoalDays(
            userId,
            member.householdId,
            days.map((d) => d.date),
        );
        if ((await nutrition.getNutritionGoals(userId)) != null) {
            await nutrition.upsertNutritionGoals(
                userId,
                Object.fromEntries(GOAL_FIELDS.map((f) => [f, null])) as never,
            );
        }
        return { status: 204 };
    });

    // ---- the household
    fake.fallback("POST", "/api/v1/household", async (req) => {
        const household = await import("../db/household.js");
        const { HouseholdAlreadyExistsError } = await import("../household.js");
        const b = body(req);
        if (await caller(req)) return problem(403, "already_in_household");
        try {
            const created = await household.createHouseholdForCaller(
                req.userId!,
                String(b.household_name ?? ""),
                String(b.display_name ?? ""),
                {
                    allowAdditional:
                        process.env.FOODABLE_SIGNUP_POLICY === "open",
                },
            );
            return {
                status: 201,
                json: { household_id: String(created ?? "") },
            };
        } catch (err) {
            if (err instanceof HouseholdAlreadyExistsError) {
                return problem(403, "household_exists");
            }
            return refused(err);
        }
    });
    // The household page counts the stores and fridge places; one page each.
    fake.fallback("GET", "/api/v1/kitchen/stores", async (req) => {
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const { liveSettingsStore } = await import("../db/settings.js");
        const stores = await liveSettingsStore().listStores(member.householdId);
        return {
            json: {
                stores: stores.map((s) => ({ id: s.id, name: s.name })),
                next_cursor: null,
                default_store_id: null,
                use_usual_store: false,
            },
        };
    });
    fake.fallback("GET", "/api/v1/kitchen/fridge-locations", async (req) => {
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const { liveFridgeStore } = await import("../db/fridge.js");
        const places = await liveFridgeStore().listLocations(
            member.householdId,
        );
        return {
            json: {
                locations: places.map((p) => ({ id: p.id, name: p.name })),
                next_cursor: null,
            },
        };
    });
    fake.fallback("GET", "/api/v1/household/settings", async (req) => {
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        return { json: await settingsOut(member.householdId) };
    });
    fake.fallback("PATCH", "/api/v1/household/settings", async (req) => {
        const household = await import("../db/household.js");
        const { liveSettingsStore } = await import("../db/settings.js");
        const { setHouseholdLocation } = await import("../domain/settings.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const b = body(req);
        try {
            if ("name" in b) {
                await household.updateHouseholdConfigLocked(
                    member.householdId,
                    (config) => ({ ...config, name: String(b.name) }),
                );
            }
            if ("timezone" in b) {
                await household.updateHouseholdConfigLocked(
                    member.householdId,
                    (config) => ({
                        ...config,
                        preferences: {
                            ...config.preferences,
                            timezone: (b.timezone as string | null) ?? null,
                        },
                    }),
                );
            }
            const restock = {
                ...("restock_enabled" in b
                    ? { enabled: b.restock_enabled as boolean }
                    : {}),
                ...("restock_weekday" in b
                    ? {
                          weekday: b.restock_weekday as
                              0 | 1 | 2 | 3 | 4 | 5 | 6,
                      }
                    : {}),
                ...("restock_time" in b
                    ? { time: b.restock_time as string }
                    : {}),
            };
            if (Object.keys(restock).length > 0) {
                await household.updateHouseholdConfigLocked(
                    member.householdId,
                    (config) => ({
                        ...config,
                        preferences: {
                            ...config.preferences,
                            restock: {
                                ...config.preferences.restock,
                                ...restock,
                            },
                        },
                    }),
                );
            }
            if ("plurals_same_food" in b) {
                await household.setPluralsSameFood(
                    member.householdId,
                    b.plurals_same_food === true,
                );
            }
            if ("location" in b) {
                await setHouseholdLocation(
                    liveSettingsStore(),
                    member.householdId,
                    String(b.location ?? ""),
                );
            }
        } catch (err) {
            return refused(err);
        }
        return { json: await settingsOut(member.householdId) };
    });
    fake.fallback(
        "PUT",
        "/api/v1/household/social-readers/{reader}",
        async (req, params) => {
            const household = await import("../db/household.js");
            const member = await caller(req);
            if (!member) return problem(403, "no_household");
            await household.updateSocialReaderEnabled(
                member.householdId,
                params.reader as "tiktok" | "facebook",
                body(req).enabled === true,
            );
            return { json: await settingsOut(member.householdId) };
        },
    );

    // ---- members
    const memberDetail = async (
        householdId: string,
        m: {
            userId: string;
            displayName: string;
            role: string;
        },
    ) => {
        const { listMembersLastSeen } = await import("../db/users.js");
        const seen = await listMembersLastSeen(householdId).catch(
            () => new Map<string, Date | null>(),
        );
        const at = seen.get(m.userId);
        return {
            user_id: m.userId,
            display_name: m.displayName,
            role: m.role,
            last_seen_at: at ? new Date(at).toISOString() : null,
            avatar_updated_at: null,
        };
    };
    fake.fallback("GET", "/api/v1/household/members", async (req) => {
        const { listHouseholdMembers } = await import("../db/household.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const listed = await listHouseholdMembers(member.householdId);
        return {
            json: {
                members: await Promise.all(
                    listed.map((m) => memberDetail(member.householdId, m)),
                ),
            },
        };
    });
    fake.fallback(
        "GET",
        "/api/v1/household/members/{user_id}",
        async (req, params) => {
            const { getHouseholdMembership } =
                await import("../db/household.js");
            const member = await caller(req);
            if (!member) return problem(403, "no_household");
            const target = await getHouseholdMembership(
                params.user_id!,
                member.householdId,
            );
            if (!target || target.householdId !== member.householdId) {
                return problem(404, "not_found");
            }
            return { json: await memberDetail(member.householdId, target) };
        },
    );
    fake.fallback("POST", "/api/v1/household/members", async (req) => {
        const household = await import("../db/household.js");
        const { parseMemberInput } = await import("../household.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const b = body(req);
        const parsed = parseMemberInput({
            display_name: String(b.display_name ?? ""),
            password: String(b.password ?? ""),
            login: String(b.login ?? ""),
        });
        if (!parsed.ok) return refused(new Error(parsed.error));
        const added = await household.addHouseholdMemberForHousehold(
            member.householdId,
            parsed.value,
        );
        if (!added.ok) return refused(new Error(added.error));
        // oxlint-disable-next-line foodable/no-raw-role-check -- reads the role the request body asks for, as the api's route does
        if (b.role === "admin") {
            try {
                await household.setHouseholdMemberRole(
                    member.householdId,
                    added.userId,
                    "admin",
                );
            } catch {
                return problem(
                    409,
                    "conflict",
                    "Could not add the household member.",
                );
            }
        }
        return { status: 201, json: { user_id: added.userId } };
    });
    fake.fallback("PATCH", "/api/v1/household/members/me", async (req) => {
        const { updateMemberDisplayName } = await import("../db/household.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        await updateMemberDisplayName(
            member.householdId,
            req.userId!,
            String(body(req).display_name ?? ""),
        );
        return {
            json: { user_id: req.userId, display_name: body(req).display_name },
        };
    });
    type Managed =
        | { refusal: Response }
        | {
              refusal?: undefined;
              member: HouseholdMember;
              target: HouseholdMember;
          };
    const managed = async (
        req: FakeRequest,
        targetId: string,
        action: "role" | "transfer" | "remove",
    ): Promise<Managed> => {
        const { getHouseholdMembership } = await import("../db/household.js");
        const { checkManagedMember } = await import("../household.js");
        const member = await caller(req);
        if (!member) return { refusal: problem(403, "no_household") };
        const target = await getHouseholdMembership(
            targetId,
            member.householdId,
        );
        const check = checkManagedMember(member, target, action);
        if (!check.ok) return { refusal: refused(new Error(check.error), 403) };
        return { member, target: check.target };
    };
    fake.fallback(
        "PUT",
        "/api/v1/household/members/{user_id}/role",
        async (req, params) => {
            const { setHouseholdMemberRole } =
                await import("../db/household.js");
            const found = await managed(req, params.user_id!, "role");
            if (found.refusal) return found.refusal;
            // The api judges the value after the person (service.chosen_role).
            const role = body(req).role;
            // oxlint-disable-next-line foodable/no-raw-role-check -- validates the requested role value, as the api's chosen_role does
            if (role !== "admin" && role !== "member") {
                return refused(new Error("Choose admin or member."));
            }
            try {
                await setHouseholdMemberRole(
                    found.member.householdId,
                    found.target.userId,
                    role,
                );
            } catch (err) {
                return refused(err, 409);
            }
            return {
                json: await memberDetail(
                    found.member.householdId,
                    found.target,
                ),
            };
        },
    );
    fake.fallback(
        "POST",
        "/api/v1/household/members/{user_id}/make-owner",
        async (req, params) => {
            const { transferHouseholdOwnership } =
                await import("../db/household.js");
            const found = await managed(req, params.user_id!, "transfer");
            if (found.refusal) return found.refusal;
            try {
                await transferHouseholdOwnership(
                    found.member.householdId,
                    found.member.userId,
                    found.target.userId,
                );
            } catch (err) {
                return refused(err, 409);
            }
            return { json: {} };
        },
    );
    fake.fallback(
        "DELETE",
        "/api/v1/household/members/{user_id}",
        async (req, params) => {
            const { removeHouseholdMemberAccount } =
                await import("../db/household.js");
            const found = await managed(req, params.user_id!, "remove");
            if (found.refusal) return found.refusal;
            if (req.query.get("confirm") !== "true") {
                // The api's words (household/routes.py), after its own checks.
                return refused(
                    new Error(
                        `Confirm removing ${found.target.displayName} in the sheet.`,
                    ),
                );
            }
            try {
                await removeHouseholdMemberAccount(
                    found.member.householdId,
                    found.target.userId,
                );
            } catch (err) {
                return refused(err, 409);
            }
            return { status: 204 };
        },
    );
    fake.fallback("POST", "/api/v1/household/tokens", async (req) => {
        const household = await import("../db/household.js");
        const tokens = await import("../household-token.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const token = tokens.generateHouseholdToken();
        await household.rotateHouseholdMcpToken({
            householdId: member.householdId,
            tokenHashHex: tokens.householdTokenHashHex(
                tokens.hashHouseholdToken(token),
            ),
            issuedBy: member.userId,
        });
        return {
            status: 201,
            json: { token, issued_at: new Date().toISOString() },
        };
    });

    // ---- invites
    fake.fallback("GET", "/api/v1/household/invites", async (req) => {
        const { listHouseholdInvites } = await import("../db/invites.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const invites = await listHouseholdInvites(member.householdId);
        return {
            json: {
                invites: invites.map((i) => ({
                    id: i.id,
                    created_by: i.createdBy,
                    created_at: i.createdAt,
                    expires_at: i.expiresAt,
                    used_at: i.usedAt,
                    used_by: i.usedBy,
                })),
            },
        };
    });
    fake.fallback("POST", "/api/v1/household/invites", async (req) => {
        const { createHouseholdInvite } = await import("../db/invites.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        try {
            const { invite, code } = await createHouseholdInvite(
                member.householdId,
                member.userId,
            );
            return { status: 201, json: { code, invite } };
        } catch (err) {
            return refused(err, 409);
        }
    });
    fake.fallback(
        "DELETE",
        "/api/v1/household/invites/{invite_id}",
        async (req, params) => {
            const { revokeHouseholdInvite } = await import("../db/invites.js");
            const member = await caller(req);
            if (!member) return problem(403, "no_household");
            await revokeHouseholdInvite(member.householdId, params.invite_id!);
            return { status: 204 };
        },
    );

    // ---- a person's allergens, dislikes and rules
    const personRule = async (
        req: FakeRequest,
        targetId: string,
        write: (householdId: string) => Promise<unknown>,
    ): Promise<Response | { status: number }> => {
        const { getHouseholdMembership } = await import("../db/household.js");
        const { canEditPersonRules } = await import("../household.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const target = await getHouseholdMembership(
            targetId,
            member.householdId,
        );
        if (!target) return problem(404, "not_found");
        if (!canEditPersonRules(member, target.userId)) {
            return problem(403, "forbidden");
        }
        try {
            await write(member.householdId);
        } catch (err) {
            return refused(err);
        }
        return { status: 201 };
    };
    fake.fallback(
        "POST",
        "/api/v1/rules/members/{user_id}/allergens",
        async (req, params) => {
            const rules = await import("../domain/rules.js");
            const { liveRulesStore } = await import("../db/rules.js");
            const b = body(req);
            return personRule(req, params.user_id!, (householdId) =>
                rules.addAllergen(liveRulesStore(), {
                    householdId,
                    userId: params.user_id!,
                    allergen: String(b.allergen ?? ""),
                    otherLabel: (b.other_label as string | undefined) ?? "",
                }),
            );
        },
    );
    fake.fallback(
        "POST",
        "/api/v1/rules/members/{user_id}/dislikes",
        async (req, params) => {
            const rules = await import("../domain/rules.js");
            const { liveRulesStore } = await import("../db/rules.js");
            return personRule(req, params.user_id!, (householdId) =>
                rules.addDislike(liveRulesStore(), {
                    householdId,
                    userId: params.user_id!,
                    displayName: String(body(req).display_name ?? ""),
                }),
            );
        },
    );
    fake.fallback(
        "POST",
        "/api/v1/rules/members/{user_id}/rules",
        async (req, params) => {
            const rules = await import("../domain/rules.js");
            const { liveRulesStore } = await import("../db/rules.js");
            return personRule(req, params.user_id!, (householdId) =>
                rules.addPersonRule(liveRulesStore(), {
                    householdId,
                    userId: params.user_id!,
                    body: String(body(req).body ?? ""),
                }),
            );
        },
    );
    fake.fallback(
        "DELETE",
        "/api/v1/rules/members/{user_id}/{kind}/{row_id}",
        async (req, params) => {
            const rules = await import("../domain/rules.js");
            const { liveRulesStore } = await import("../db/rules.js");
            const kind = (
                {
                    rules: "rule",
                    allergens: "allergen",
                    dislikes: "dislike",
                } as const
            )[params.kind as "rules" | "allergens" | "dislikes"];
            const answer = await personRule(
                req,
                params.user_id!,
                (householdId) =>
                    rules.removePersonRuleRow(liveRulesStore(), kind, {
                        householdId,
                        userId: params.user_id!,
                        id: params.row_id!,
                    }),
            );
            return answer instanceof Response ? answer : { status: 204 };
        },
    );

    // ---- AI connections and the agents' switches
    fake.fallback("GET", "/api/v1/household/ai-connections", async (req) => {
        const { listConnections } = await import("../db/tokens.js");
        const listed = await listConnections(req.userId!);
        return {
            json: {
                connections: listed.map((c) => ({
                    client_id: c.clientId,
                    client_name: c.clientName,
                    first_connected_at: c.firstConnectedAt.toISOString(),
                    last_used_at: c.lastUsedAt?.toISOString() ?? null,
                })),
            },
        };
    });
    fake.fallback(
        "DELETE",
        "/api/v1/household/ai-connections/{client_id}",
        async (req, params) => {
            const { revokeConnection } = await import("../db/tokens.js");
            await revokeConnection(
                req.userId!,
                params.client_id === "unknown" ? null : params.client_id!,
            );
            return { status: 204 };
        },
    );
    const permissions = async (householdId: string, userId: string) => {
        const { liveSettingsStore } = await import("../db/settings.js");
        return {
            household_allowed:
                await liveSettingsStore().getAgentDestructiveAllowed(
                    householdId,
                ),
            member_allowed: await liveSettingsStore().getMemberAgentsCanDelete(
                householdId,
                userId,
            ),
        };
    };
    fake.fallback("GET", "/api/v1/household/agent-permissions", async (req) => {
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        return { json: await permissions(member.householdId, member.userId) };
    });
    fake.fallback("PUT", "/api/v1/household/agent-permissions", async (req) => {
        const { liveSettingsStore } = await import("../db/settings.js");
        const { can } = await import("../domain/permissions.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const b = body(req);
        const store = liveSettingsStore();
        if (typeof b.household_allowed === "boolean") {
            if (!can(member, "agents.household_switch").ok) {
                return problem(403, "forbidden");
            }
            await store.setAgentDestructiveAllowed(
                member.householdId,
                b.household_allowed,
            );
        }
        if (typeof b.member_allowed === "boolean") {
            if (
                b.member_allowed &&
                !can(member, "agents.household_switch").ok &&
                !(await store.getAgentDestructiveAllowed(member.householdId))
            ) {
                return problem(409, "conflict");
            }
            await store.setMemberAgentsCanDelete(
                member.householdId,
                member.userId,
                b.member_allowed,
            );
        }
        return { json: await permissions(member.householdId, member.userId) };
    });
    fake.fallback("GET", "/api/v1/agent/actions", async (req) => {
        const { listAgentActions } = await import("../domain/agent-actions.js");
        const { liveAgentActionDeps } = await import("../db/agent-actions.js");
        const { mayUndoAgentAction } =
            await import("../domain/notices-agent.js");
        const { can } = await import("../domain/permissions.js");
        const { now } = await import("../domain/clock.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const entries = await listAgentActions(
            liveAgentActionDeps(),
            member.householdId,
            { limit: 50, now: now() },
        );
        const viewer = {
            userId: member.userId,
            isOwner: can(member, "agents.undo_any").ok,
        };
        return {
            json: {
                actions: entries.map((e) => ({
                    id: e.id,
                    member_id: e.memberId,
                    connection: e.connection,
                    tool: e.tool,
                    summary: e.summary,
                    created_at: e.createdAt,
                    undo_expires_at: e.undoExpiresAt,
                    undone_at: e.undoneAt,
                    can_undo: e.canUndo,
                    may_undo: mayUndoAgentAction(e, viewer),
                })),
            },
        };
    });
    fake.fallback(
        "POST",
        "/api/v1/agent/actions/{action_id}/undo",
        async (req, params) => {
            const { undoAgentAction } =
                await import("../domain/agent-actions.js");
            const { liveAgentActionDeps } =
                await import("../db/agent-actions.js");
            const { now } = await import("../domain/clock.js");
            const member = await caller(req);
            if (!member) return problem(403, "no_household");
            const result = await undoAgentAction(liveAgentActionDeps(), {
                householdId: member.householdId,
                userId: member.userId,
                actionId: params.action_id!,
                now: now(),
            });
            if (result.status === "undone") {
                return { json: { status: "undone", message: result.message } };
            }
            return problem(
                result.status === "not_found" ? 404 : 409,
                result.status === "not_found" ? "not_found" : "conflict",
                result.message,
            );
        },
    );

    // ---- pictures
    fake.fallback(
        "GET",
        "/api/v1/household/avatars/{user_id}",
        async (req, params) => {
            const { getAvatar } = await import("../db/avatars.js");
            const { createHash } = await import("node:crypto");
            const member = await caller(req);
            if (!member) return problem(403, "no_household");
            const avatar = await getAvatar(member.householdId, params.user_id!);
            if (!avatar) return problem(404, "not_found");
            const etag = `"${createHash("sha256").update(avatar.bytes).digest("base64url").slice(0, 22)}"`;
            const headers = {
                "Content-Type": avatar.contentType,
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=31536000, immutable",
                "Content-Disposition": "inline",
                "Content-Security-Policy": "default-src 'none'; sandbox",
                ETag: etag,
            };
            if (req.raw.headers.get("if-none-match") === etag) {
                return new Response(null, { status: 304, headers });
            }
            return new Response(avatar.bytes as Uint8Array<ArrayBuffer>, {
                status: 200,
                headers,
            });
        },
    );
    fake.fallback("PUT", "/api/v1/household/avatars/me", async (req) => {
        const { setAvatar } = await import("../db/avatars.js");
        const { validateAvatar } = await import("../domain/avatar.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        const bytes = new Uint8Array(await req.raw.arrayBuffer());
        const check = validateAvatar(bytes);
        if (!check.ok) return refused(new Error(check.message));
        await setAvatar(
            member.householdId,
            member.userId,
            check.contentType,
            bytes,
        );
        return { json: { updated_at: new Date().toISOString() } };
    });
    fake.fallback("DELETE", "/api/v1/household/avatars/me", async (req) => {
        const { deleteAvatar } = await import("../db/avatars.js");
        const member = await caller(req);
        if (!member) return problem(403, "no_household");
        await deleteAvatar(member.householdId, member.userId);
        return { status: 204 };
    });
}
