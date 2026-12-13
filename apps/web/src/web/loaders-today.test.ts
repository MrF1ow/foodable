// Today's loader: what it asks the api for, and the Use soon highlight. Today's
// view as a whole (the api's rows made into what the page shows) is tested
// against the real api in tests/db/today-view.db.test.ts.
import { afterEach, describe, expect, test } from "bun:test";
import {
    fakeApi,
    installFakeApi,
    signedInContext,
} from "../test-support/fake-api.js";
import { newFood, type EffectiveFood } from "../view/lib/foods.js";
import type { FridgeItem } from "../view/lib/fridge.js";
import type { Recipe, RecipeIngredient } from "../view/lib/recipes.js";
import type { RecipesListPrefetch } from "../view/lib/notices-for.js";
import { listExpiring } from "../view/lib/stock.js";
import { useSoonFor } from "../view/lib/use-soon.js";
import { loadTodayView } from "./loaders.js";

const viewer = { userId: "11111111-1111-4111-8111-111111111111" };

const HH = "hh-1";

function effectiveFood(id: string, name: string): EffectiveFood {
    return {
        ...newFood({
            householdId: HH,
            kind: "food",
            name,
            calories: 150,
            proteinG: 10,
            carbsG: 10,
            fatG: 5,
        }),
        id,
        product: null,
    };
}

function recipeWith(id: string, name: string, foodIds: string[]) {
    const recipe: Recipe = {
        id,
        householdId: HH,
        creatorId: viewer.userId,
        name,
        yieldPortions: 1,
        instructions: "Cook.",
        sourceUrl: null,
        tags: [],
        notes: null,
        prepMinutes: 10,
        cookMinutes: 15,
        verification: "verified",
        updatedAt: "2026-03-01T00:00:00.000Z",
    };
    const ingredients: RecipeIngredient[] = foodIds.map((foodId, index) => ({
        id: `${id}-i${index}`,
        householdId: HH,
        recipeId: id,
        kind: "food",
        displayName: foodId,
        quantity: { amount: 200, unit: "g" },
        foodId,
        sortOrder: index,
        note: null,
    }));
    return { recipe, ingredients };
}

function stockItem(id: string, foodId: string, expiresOn: string): FridgeItem {
    return {
        id,
        householdId: HH,
        locationId: "loc-fridge",
        kind: "food",
        displayName: foodId,
        quantity: { amount: 1000, unit: "g" },
        foodId,
        expiresOn,
        openedOn: null,
        purchasedOn: null,
    };
}

function prefetchWithRecipes(recipeCount = 1): RecipesListPrefetch {
    const foods = [
        effectiveFood("salmon", "Salmon"),
        effectiveFood("rice", "Rice"),
        effectiveFood("spinach", "Spinach"),
    ];
    const built = [
        recipeWith("r-salmon-rice", "Salmon & rice", ["salmon", "rice"]),
        ...Array.from({ length: recipeCount - 1 }, (_, i) =>
            recipeWith(`r-extra-${i}`, `Extra ${i}`, ["spinach"]),
        ),
    ];
    return {
        recipes: built.map((b) => b.recipe),
        allIngredients: built.flatMap((b) => b.ingredients),
        fridgeItems: [
            stockItem("i-salmon", "salmon", "2026-03-04"),
            stockItem("i-rice", "rice", "2026-03-05"),
            stockItem("i-spinach", "spinach", "2026-03-30"),
        ],
        foodsById: new Map(foods.map((f) => [f.id, f])),
    };
}

describe("Use soon", () => {
    test("Use soon names the recipes that use the expiring items", () => {
        const prefetch = prefetchWithRecipes();
        const use = useSoonFor(
            prefetch,
            listExpiring(prefetch.fridgeItems, "2026-03-03", 3),
        );
        expect(use.uses.map((u) => u.recipes[0]?.name)).toEqual([
            "Salmon & rice",
            "Salmon & rice",
        ]);
        expect(use.highlight).toEqual({
            recipeId: "r-salmon-rice",
            name: "Salmon & rice",
            itemCount: 2,
            totalItems: 2,
            minutes: 25,
            kcalPerPortion: expect.any(Number),
        });
    });
});

describe("loading Today", () => {
    const profile = {
        alcohol_tracking_enabled: false,
        hidden_nutrients: [],
        preferred_drink_unit: null,
        preferred_weight_unit: null,
        theme: null,
        timezone: "UTC",
        user_id: viewer.userId,
        widgets_enabled: true,
    };
    const day = "2026-11-10";

    afterEach(() => fakeApi.reset());

    function answerToday() {
        // The preload installs the fake already; this keeps the test whole when run alone.
        installFakeApi();
        fakeApi.person(viewer.userId, {
            household: { id: HH, name: "Test household" },
            role: "owner",
        });
        fakeApi.on("GET", "/api/v1/views/log-pages/today", async (req) => ({
            json: {
                viewer: await fakeApi.me(req.userId!),
                page: {
                    date: day,
                    today: day,
                    household_today: day,
                    goal_days: [],
                    goals: null,
                    latest_weight: null,
                    logged_dates: [],
                    meals: [],
                    subject_id: viewer.userId,
                    subject_name: null,
                    subject_profile: profile,
                    viewer_profile: profile,
                    week_meals: [],
                    week_water: [],
                    yesterday_meals: [],
                },
            },
        }));
        fakeApi.on("GET", "/api/v1/views/app-pages/shell", async (req) => ({
            json: { viewer: await fakeApi.me(req.userId!), page: null },
        }));
    }

    test("makes no week plan call, so Today has no plan and no suggestions to build", async () => {
        answerToday();
        const loaded = await loadTodayView(
            signedInContext(viewer.userId),
            undefined,
        );
        expect(typeof loaded).toBe("object");
        expect("todayView" in (loaded as object)).toBe(true);
        expect(
            fakeApi.calls.filter((call) => call.path.includes("recipe-pages")),
        ).toEqual([]);
        expect(
            fakeApi.calls.filter((call) =>
                call.path.endsWith("/views/log-pages/today"),
            ),
        ).toHaveLength(1);
    });
});
