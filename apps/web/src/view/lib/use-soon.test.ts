import { expect, test } from "bun:test";
import {
    recipesUsingExpiring,
    recipeRowsFromPrefetch,
    useSoonFromPrefetch,
    type ExpiringItem,
    type SuggestionRecipe,
} from "./use-soon.js";
import type { LinkedNeed } from "./linking.js";
import type { RecipeMacros } from "./recipes.js";
import type { FridgeItem } from "./fridge.js";
import type { RecipesListPrefetch } from "./notices-for.js";

const HH = "hh-1";

const EGGS = "food-eggs";
const SPINACH = "food-spinach";
const RICE = "food-rice";
const MILK = "food-milk";
const TOFU = "food-tofu";

function macros(
    calories: number | null,
    over: Partial<RecipeMacros> = {},
): RecipeMacros {
    return {
        calories,
        protein_g: 20,
        carbs_g: 30,
        fat_g: 10,
        fiber_g: null,
        sugar_g: null,
        alcohol_g: null,
        incomplete: false,
        ...over,
    };
}

function recipe(
    id: string,
    name: string,
    foodIds: string[],
    macrosPerPortion: RecipeMacros,
    over: { tags?: string[]; verified?: boolean } = {},
): SuggestionRecipe {
    return {
        recipe: {
            id,
            householdId: HH,
            creatorId: "u1",
            name,
            yieldPortions: 2,
            instructions: "Cook it.",
            sourceUrl: null,
            tags: over.tags ?? [],
            notes: null,
            prepMinutes: null,
            cookMinutes: null,
            verification: over.verified === false ? "unverified" : "verified",
            updatedAt: "2026-11-01T00:00:00.000Z",
        },
        ingredients: foodIds.map((foodId, index) => ({
            id: `${id}-i${index}`,
            householdId: HH,
            recipeId: id,
            kind: "food" as const,
            displayName: foodId,
            quantity: { amount: 100, unit: "g" },
            foodId,
            sortOrder: index,
            note: null,
        })),
        macrosPerPortion,
    };
}

function stockOf(...foodIds: string[]): LinkedNeed[] {
    return foodIds.map((foodId) => ({
        foodId,
        quantity: { amount: 1000, unit: "g" },
    }));
}

function expiring(
    id: string,
    foodId: string,
    expiresOn: string,
    displayName = foodId,
): ExpiringItem {
    return { id, displayName, foodId, expiresOn };
}

const OMELETTE = recipe(
    "r-omelette",
    "Spinach omelette",
    [EGGS, SPINACH],
    macros(350),
);
const PILAF = recipe("r-pilaf", "Rice pilaf", [RICE], macros(500));

test("an incomplete recipe still shows under Use soon", () => {
    const unknown = recipe(
        "r-unknown",
        "Mystery stew",
        [RICE],
        macros(null, { incomplete: true }),
    );
    const uses = recipesUsingExpiring([unknown], stockOf(RICE), [
        expiring("f-rice", RICE, "2026-11-12", "Rice"),
    ]);
    expect(uses).toEqual([
        {
            item: {
                id: "f-rice",
                displayName: "Rice",
                expiresOn: "2026-11-12",
            },
            recipes: [
                {
                    recipeId: "r-unknown",
                    name: "Mystery stew",
                    incomplete: true,
                },
            ],
        },
    ]);
});

test("Use soon lists only cookable recipes, complete ones first", () => {
    const mystery = recipe(
        "r-a-mystery",
        "A mystery",
        [EGGS],
        macros(null, { incomplete: true }),
    );
    const uses = recipesUsingExpiring(
        [mystery, OMELETTE, PILAF],
        // No spinach in stock: the omelette cannot be cooked.
        stockOf(EGGS, RICE),
        [
            expiring("f-eggs", EGGS, "2026-11-12", "Eggs"),
            expiring("f-tofu", TOFU, "2026-11-13", "Tofu"),
        ],
    );
    expect(uses.map((u) => u.item.id)).toEqual(["f-eggs", "f-tofu"]);
    expect(uses[0]!.recipes.map((r) => r.recipeId)).toEqual(["r-a-mystery"]);
    // Nothing uses the tofu: the row is still there, with no recipes.
    expect(uses[1]!.recipes).toEqual([]);

    const withSpinach = recipesUsingExpiring(
        [mystery, OMELETTE],
        stockOf(EGGS, SPINACH),
        [expiring("f-eggs", EGGS, "2026-11-12", "Eggs")],
    );
    // The complete recipe leads even though "A mystery" sorts first by name.
    expect(withSpinach[0]!.recipes.map((r) => r.recipeId)).toEqual([
        "r-omelette",
        "r-a-mystery",
    ]);
});

test("Use soon puts the expiring item that goes off first first", () => {
    const uses = recipesUsingExpiring([PILAF], stockOf(RICE, MILK), [
        expiring("f-milk", MILK, "2026-11-14", "Milk"),
        expiring("f-rice", RICE, "2026-11-12", "Rice"),
        expiring("f-nodate", EGGS, "", "Undated"),
    ]);
    expect(uses.map((u) => u.item.id)).toEqual(["f-rice", "f-milk"]);
});

function prefetchOf(
    rows: SuggestionRecipe[],
    foodIds: string[],
): RecipesListPrefetch {
    const fridgeItems: FridgeItem[] = foodIds.map((foodId) => ({
        id: `f-${foodId}`,
        householdId: HH,
        locationId: "loc-1",
        kind: "food",
        displayName: foodId,
        quantity: { amount: 1000, unit: "g" },
        foodId,
        expiresOn: "2026-11-13",
    }));
    return {
        recipes: rows.map((row) => row.recipe),
        allIngredients: rows.flatMap((row) => row.ingredients),
        fridgeItems,
        foodsById: new Map(),
    };
}

test("recipeRowsFromPrefetch groups ingredients under their recipe, in recipe order", () => {
    const rows = recipeRowsFromPrefetch(
        prefetchOf([PILAF, OMELETTE], [RICE, EGGS, SPINACH]),
    );
    expect(rows.map((row) => row.recipe.id)).toEqual(["r-pilaf", "r-omelette"]);
    expect(rows[0]!.ingredients.map((i) => i.foodId)).toEqual([RICE]);
    expect(rows[1]!.ingredients.map((i) => i.foodId)).toEqual([EGGS, SPINACH]);
});

test("useSoonFromPrefetch: the best recipe is the cookable one using two or more expiring items", () => {
    const result = useSoonFromPrefetch(
        prefetchOf([PILAF, OMELETTE], [RICE, EGGS, SPINACH]),
        [
            expiring("f-eggs", EGGS, "2026-11-13"),
            expiring("f-spinach", SPINACH, "2026-11-14"),
            expiring("f-rice", RICE, "2026-11-15"),
        ],
    );
    expect(result.uses.map((u) => u.recipes[0]?.recipeId)).toEqual([
        "r-omelette",
        "r-omelette",
        "r-pilaf",
    ]);
    expect(result.best?.row.recipe.id).toBe("r-omelette");
    expect(result.best?.itemCount).toBe(2);
});

test("useSoonFromPrefetch: no best recipe when each uses a single item, or nothing expires, or the recipe is not cookable", () => {
    const single = useSoonFromPrefetch(
        prefetchOf([PILAF, OMELETTE], [RICE, EGGS, SPINACH]),
        [expiring("f-rice", RICE, "2026-11-15")],
    );
    expect(single.uses).toHaveLength(1);
    expect(single.best).toBeNull();

    expect(
        useSoonFromPrefetch(prefetchOf([OMELETTE], [EGGS, SPINACH]), []),
    ).toEqual({ uses: [], best: null });

    // Spinach is not in the fridge, so the omelette cannot be made now.
    const short = useSoonFromPrefetch(prefetchOf([OMELETTE], [EGGS]), [
        expiring("f-eggs", EGGS, "2026-11-13"),
        expiring("f-spinach", SPINACH, "2026-11-14"),
    ]);
    expect(short.uses.every((u) => u.recipes.length === 0)).toBe(true);
    expect(short.best).toBeNull();
});
