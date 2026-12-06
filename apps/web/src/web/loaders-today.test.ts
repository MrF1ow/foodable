// Today's pure parts: the Use soon highlight and the macros left. Today's
// view as a whole (the api's rows made into what the page shows) is tested
// against the real api in tests/db/today-view.db.test.ts.
import { describe, expect, test } from "bun:test";
import type { NutritionGoals } from "../view/lib/nutrition.js";
import { newFood, type EffectiveFood } from "../view/lib/foods.js";
import type { FridgeItem } from "../view/lib/fridge.js";
import type { Recipe, RecipeIngredient } from "../view/lib/recipes.js";
import type { RecipesListPrefetch } from "../view/lib/notices-for.js";
import { listExpiring } from "../view/lib/stock.js";
import { macrosLeftFor, useSoonFor } from "./loaders-today.js";

const viewer = { userId: "11111111-1111-4111-8111-111111111111" };

const goals: NutritionGoals = {
    user_id: viewer.userId,
    daily_calories: 2000,
    daily_protein_g: null,
    daily_carbs_g: null,
    daily_fat_g: null,
    daily_fiber_g: null,
    daily_sugar_g: null,
    daily_alcohol_g: null,
    daily_caffeine_mg: null,
    daily_water_ml: null,
    target_weight_g: null,
    updated_at: "2026-01-01T00:00:00Z",
};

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

describe("macrosLeftFor", () => {
    const totals = {
        calories: 600,
        protein_g: 50,
        carbs_g: null,
        fat_g: 90,
    };
    test("subtracts what was eaten from each target", () => {
        expect(
            macrosLeftFor(
                {
                    ...goals,
                    daily_protein_g: 150,
                    daily_carbs_g: 200,
                    daily_fat_g: 80,
                },
                totals,
            ),
        ).toEqual({
            calories: 1400,
            protein_g: 100,
            carbs_g: 200,
            fat_g: -10,
        });
    });
    test("is null without a calorie goal", () => {
        expect(macrosLeftFor(null, totals)).toBeNull();
        expect(
            macrosLeftFor({ ...goals, daily_calories: null }, totals),
        ).toBeNull();
    });
});
