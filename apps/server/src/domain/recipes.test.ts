import { describe, test, expect, setSystemTime } from "bun:test";
import {
    addFoodByBarcode,
    addFoodById,
    addLocation,
    createMemoryFridgeStore,
    listFridge,
} from "./fridge.js";
import { createMemoryGroceryStore, listGrocery } from "./grocery.js";
import { recipeToGroceryRemainder } from "./linking.js";
import { RecipeUnverifiedError } from "./recipe-import.js";
import {
    createMemoryVariantsStore,
    setRecipeVariant,
} from "./recipe-variants.js";
import { cookRecipe, createMemoryStockStore } from "./stock.js";
import {
    addRecipeIngredientByBarcode,
    addRecipeIngredientById,
    addRecipeManualIngredient,
    RecipeEditBreaksCheckError,
    saveRecipeDraft,
    swapRecipeIngredientFood,
    addRecipeToGrocery,
    amountForPortion,
    createMemoryRecipesStore,
    createRecipe,
    deleteRecipe,
    editRecipeIngredient,
    getRecipeView,
    importRecipeFromText,
    listRecipes,
    listRecipesFiltered,
    gapFromNotice,
    macrosForPerson,
    perPortionAmount,
    recipeIngredientGaps,
    recipeNotices,
    RecipeForbiddenError,
    RecipeInputError,
    recipeSteps,
    resolveTotalPortions,
    removeRecipeIngredient,
    reorderRecipeIngredients,
    resolveLineAsIngredient,
    recipeCanMakeNow,
    recipeFilters,
    recipeHighProtein,
    recipeTotalMinutes,
    recipeMatchesFilter,
    setPersonPortion,
    updateRecipe,
    updateRecipeIngredient,
    recipeIngredientFromRow,
    recipeIngredientToRow,
    toTasteNote,
    measuredNote,
    type RecipeIngredient,
} from "./recipes.js";
import {
    createMemoryFoodsStore,
    createProduct,
    effectiveFoodsByIds,
    findOrCreateManualFood,
    newFood,
    SimilarFoodsError,
    setUsualProduct,
    updateFood,
} from "./foods.js";
import { createGroceryStore, createMemorySettingsStore } from "./settings.js";
import type { FoodResult } from "../foods.js";
import { notifierFor } from "../db/notify.js";
import { createMemoryNotificationsStore } from "./notifications.js";

const HH = "hh-1";
const ALICE = "alice";
const BOB = "bob";

function food(
    over: Partial<FoodResult> & Pick<FoodResult, "name" | "barcode">,
): FoodResult {
    return {
        brand: null,
        serving: "100 g",
        calories: 98,
        protein_g: 11,
        carbs_g: 3,
        fat_g: 4.3,
        fiber_g: 0,
        sugar_g: 3,
        alcohol_g: null,
        nutriscore_grade: null,
        nova_group: null,
        source: `off:${over.barcode}`,
        source_name: "openfoodfacts",
        ...over,
    };
}

test("yield math splits batch totals into per-portion amounts", async () => {
    const store = createMemoryRecipesStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Mac",
        yieldPortions: 4,
    });
    const ingredient = await addRecipeManualIngredient(
        store,
        createMemoryFoodsStore(),
        {
            householdId: HH,
            recipeId: recipe.id,
            name: "Pasta",
            amount: 400,
        },
    );
    expect(perPortionAmount(ingredient.quantity!.amount, 4)).toBe(100);
    expect(amountForPortion(ingredient.quantity!.amount, 4, 1)).toBe(100);
});

test("person portion override scales that person's amounts and macros", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Mac",
        yieldPortions: 4,
    });
    await addRecipeIngredientByBarcode(
        store,
        foods,
        {
            householdId: HH,
            recipeId: recipe.id,
            barcode: "070852010016",
            amount: 400,
        },
        {
            lookup: async () =>
                food({
                    name: "Cottage Cheese",
                    barcode: "070852010016",
                }),
        },
    );
    await setPersonPortion(store, {
        householdId: HH,
        recipeId: recipe.id,
        userId: ALICE,
        portionCount: 2,
    });
    const view = await getRecipeView(store, HH, recipe.id, ALICE);
    expect(view.portionCount).toBe(2);
    expect(view.ingredients[0]?.personAmount).toBe(200);
    const macros = macrosForPerson(
        view.ingredients,
        view.yieldPortions,
        2,
        new Map((await foods.listFoods(HH)).map((row) => [row.id, row])),
    );
    expect(macros.incomplete).toBe(false);
    expect(macros.calories).toBe(196);
    expect(macros.protein_g).toBe(22);
});

test("creator can delete and a non-creator member cannot", async () => {
    const store = createMemoryRecipesStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Soup",
        yieldPortions: 2,
    });
    await expect(
        deleteRecipe(store, HH, recipe.id, { userId: BOB, isOwner: false }),
    ).rejects.toBeInstanceOf(RecipeForbiddenError);
    expect(await listRecipes(store, HH)).toHaveLength(1);
    expect(
        await deleteRecipe(store, HH, recipe.id, {
            userId: ALICE,
            isOwner: false,
        }),
    ).toBe(true);
    expect(await listRecipes(store, HH)).toEqual([]);
});

test("household owner can delete a member-created recipe", async () => {
    const store = createMemoryRecipesStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: BOB,
        name: "Salad",
        yieldPortions: 1,
    });
    expect(
        await deleteRecipe(store, HH, recipe.id, {
            userId: ALICE,
            isOwner: true,
        }),
    ).toBe(true);
    expect(await listRecipes(store, HH)).toEqual([]);
});

test("memory deleteRecipe removes recipe import row", async () => {
    const store = createMemoryRecipesStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Imported",
        yieldPortions: 2,
        sourceUrl: "https://example.com/x",
    });
    await store.upsertImport({
        recipeId: recipe.id,
        householdId: HH,
        sourceKind: "website",
        sourceUrl: "https://example.com/x",
        sourceText: null,
        sourceTextOrigin: null,
        transcript: null,
        credit: null,
        unresolvedLines: [],
        problems: [],
        dismissedMentions: [],
        importedAt: "2026-01-01T00:00:00.000Z",
    });
    expect(await store.getImport(HH, recipe.id)).not.toBeNull();
    await store.deleteRecipe(HH, recipe.id);
    expect(await store.getImport(HH, recipe.id)).toBeNull();
});

test("manual ingredients without nutrition mark macros incomplete", async () => {
    const store = createMemoryRecipesStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Mystery",
        yieldPortions: 2,
    });
    await addRecipeManualIngredient(store, createMemoryFoodsStore(), {
        householdId: HH,
        recipeId: recipe.id,
        name: "Whatever",
        amount: 50,
    });
    const view = await getRecipeView(store, HH, recipe.id, ALICE);
    const macros = macrosForPerson(view.ingredients, view.yieldPortions, 1);
    expect(macros.incomplete).toBe(true);
    expect(macros.calories).toBeNull();
});

test("filling food nutrition completes recipe macros", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Eggs",
        yieldPortions: 1,
    });
    const ingredient = await addRecipeManualIngredient(store, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Eggs",
        amount: 100,
    });
    const view = await getRecipeView(store, HH, recipe.id, ALICE);
    const before = macrosForPerson(
        view.ingredients,
        view.yieldPortions,
        1,
        new Map((await foods.listFoods(HH)).map((row) => [row.id, row])),
    );
    expect(before.incomplete).toBe(true);
    await updateFood(foods, HH, ingredient.foodId!, {
        calories: 155,
        proteinG: 13,
        carbsG: 1.1,
        fatG: 11,
        nutritionSource: "manual",
    });
    const after = macrosForPerson(
        view.ingredients,
        view.yieldPortions,
        1,
        new Map((await foods.listFoods(HH)).map((row) => [row.id, row])),
    );
    expect(after.incomplete).toBe(false);
    expect(after.calories).toBe(155);
});

test("each without grams_per_each marks macros incomplete with a named reason", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Eggs",
        yieldPortions: 1,
    });
    const ingredient = await addRecipeManualIngredient(store, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Eggs",
        amount: 3,
        unit: "each",
    });
    await updateFood(foods, HH, ingredient.foodId!, {
        calories: 155,
        proteinG: 13,
        carbsG: 1.1,
        fatG: 11,
        nutritionSource: "manual",
    });
    const view = await getRecipeView(store, HH, recipe.id, ALICE);
    const macros = macrosForPerson(
        view.ingredients,
        view.yieldPortions,
        1,
        new Map((await foods.listFoods(HH)).map((row) => [row.id, row])),
    );
    expect(macros.incomplete).toBe(true);
    expect(macros.calories).toBeNull();
    const gapNotices = recipeNotices(
        recipe.id,
        view.ingredients,
        new Map((await foods.listFoods(HH)).map((row) => [row.id, row])),
    );
    expect(gapNotices.map((n) => n.code)).toEqual([
        "recipe.missing_grams_per_each",
    ]);
    await updateFood(foods, HH, ingredient.foodId!, { gramsPerEach: 50 });
    const complete = macrosForPerson(
        view.ingredients,
        view.yieldPortions,
        1,
        new Map((await foods.listFoods(HH)).map((row) => [row.id, row])),
    );
    expect(complete.incomplete).toBe(false);
    expect(complete.calories).toBe(232.5);
});

test("add-to-grocery writes remainder lines and skips full fridge cover", async () => {
    const recipes = createMemoryRecipesStore();
    const grocery = createMemoryGroceryStore();
    const fridge = createMemoryFridgeStore();
    const foods = createMemoryFoodsStore();
    const settings = createMemorySettingsStore();
    const store = await createGroceryStore(settings, HH, "Safeway");
    const loc = await addLocation(fridge, HH, "Fridge");
    const lookup = async (barcode: string) =>
        barcode === "070852010016"
            ? food({ name: "Cottage Cheese", barcode: "070852010016" })
            : food({ name: "Pasta", barcode: "8076809513388" });
    await addFoodByBarcode(
        fridge,
        foods,
        {
            householdId: HH,
            locationId: loc.id,
            barcode: "070852010016",
            amount: 50,
        },
        { lookup },
    );
    await addFoodByBarcode(
        fridge,
        foods,
        {
            householdId: HH,
            locationId: loc.id,
            barcode: "8076809513388",
            amount: 200,
        },
        { lookup },
    );
    const recipe = await createRecipe(recipes, {
        householdId: HH,
        creatorId: ALICE,
        name: "Mac",
        yieldPortions: 4,
    });
    await addRecipeIngredientByBarcode(
        recipes,
        foods,
        {
            householdId: HH,
            recipeId: recipe.id,
            barcode: "070852010016",
            amount: 400,
        },
        { lookup },
    );
    await addRecipeIngredientByBarcode(
        recipes,
        foods,
        {
            householdId: HH,
            recipeId: recipe.id,
            barcode: "8076809513388",
            amount: 200,
        },
        { lookup },
    );
    const fridgeItems = (await fridge.listItems(HH)).map((item) => ({
        quantity: item.quantity,
        foodId: item.foodId,
    }));
    const recipeRow = (await listRecipes(recipes, HH))[0]!;
    const ingredients = (await getRecipeView(recipes, HH, recipe.id, ALICE))
        .ingredients;
    const plan = recipeToGroceryRemainder({
        ingredients: ingredients.map((row) => ({
            displayName: row.displayName,
            quantity: row.quantity,
            foodId: row.foodId,
        })),
        yieldPortions: recipeRow.yieldPortions,
        portionCounts: [1],
        stock: fridgeItems,
    });
    const cottageLine = plan.find(
        (row) => row.displayName === "Cottage Cheese",
    );
    const pastaLine = plan.find((row) => row.displayName === "Pasta");
    expect(cottageLine?.skipped).toBe(false);
    expect(cottageLine?.remainder).toEqual({ amount: 50, unit: "g" });
    expect(pastaLine?.skipped).toBe(true);
    expect(pastaLine?.remainder).toBeNull();

    const result = await addRecipeToGrocery({
        recipes,
        grocery,
        settings,
        fridgeItems,
        householdId: HH,
        recipeId: recipe.id,
        storeId: store.id,
        portionCounts: [1],
    });
    expect(result.added).toHaveLength(1);
    expect(result.skipped).toHaveLength(1);
    const listed = await listGrocery(grocery, settings, HH);
    expect(listed.lines).toHaveLength(1);
    expect(listed.lines[0]?.displayName).toBe("Cottage Cheese");
    expect(listed.lines[0]?.quantity).toEqual({ amount: 50, unit: "g" });
    expect(listed.lines[0]?.foodId).toBe(cottageLine?.foodId);
    expect(listed.lines[0]?.source).toBe("recipe");
    expect(listed.lines[0]?.sourceFridgeItemId).toBeNull();
    const section = listed.sections.find(
        (row) => row.id === listed.lines[0]?.sectionId,
    );
    expect(section?.name).toBe("Dairy");
});

test("create recipe requires a name and a positive yield", async () => {
    const store = createMemoryRecipesStore();
    await expect(
        createRecipe(store, {
            householdId: HH,
            creatorId: ALICE,
            name: "  ",
            yieldPortions: 4,
        }),
    ).rejects.toBeInstanceOf(RecipeInputError);
    await expect(
        createRecipe(store, {
            householdId: HH,
            creatorId: ALICE,
            name: "Mac",
            yieldPortions: 0,
        }),
    ).rejects.toBeInstanceOf(RecipeInputError);
});

test("updateRecipe writes fuller fields and updateRecipeIngredient stores a note", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Mac",
        yieldPortions: 4,
    });
    const updated = await updateRecipe(store, HH, recipe.id, {
        name: "Baked mac",
        instructions: "Boil, then bake.",
        sourceUrl: "https://example.com/mac",
        tags: ["Dinner", " dinner ", "comfort"],
        notes: "Blue pot",
        prepMinutes: 15,
        cookMinutes: 30,
    });
    expect(updated.name).toBe("Baked mac");
    expect(updated.instructions).toBe("Boil, then bake.");
    expect(updated.sourceUrl).toBe("https://example.com/mac");
    expect(updated.tags).toEqual(["dinner", "comfort"]);
    expect(updated.notes).toBe("Blue pot");
    expect(updated.prepMinutes).toBe(15);
    expect(updated.cookMinutes).toBe(30);
    const ingredient = await addRecipeManualIngredient(store, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Cheddar",
        amount: 100,
    });
    const noted = await updateRecipeIngredient(
        store,
        HH,
        recipe.id,
        ingredient.id,
        { note: "grated", amount: 120 },
    );
    expect(noted.note).toBe("grated");
    expect(noted.quantity!.amount).toBe(120);
});

test("remove and reorder recipe ingredients", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Soup",
        yieldPortions: 2,
    });
    const first = await addRecipeManualIngredient(store, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Onion",
        amount: 50,
    });
    const second = await addRecipeManualIngredient(store, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Carrot",
        amount: 80,
    });
    const reordered = await reorderRecipeIngredients(store, HH, recipe.id, [
        second.id,
        first.id,
    ]);
    expect(reordered.map((row) => row.displayName)).toEqual([
        "Carrot",
        "Onion",
    ]);
    expect(await removeRecipeIngredient(store, HH, recipe.id, first.id)).toBe(
        true,
    );
    const left = await store.listIngredients(HH, recipe.id);
    expect(left).toHaveLength(1);
    expect(left[0]?.displayName).toBe("Carrot");
});

test("listRecipesFiltered matches tag, can-make-now, and safe-for", async () => {
    const recipes = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const fridge = createMemoryFridgeStore();
    const loc = await addLocation(fridge, HH, "Fridge");
    const pasta = await createRecipe(recipes, {
        householdId: HH,
        creatorId: ALICE,
        name: "Pasta",
        yieldPortions: 1,
        tags: ["dinner"],
    });
    const salad = await createRecipe(recipes, {
        householdId: HH,
        creatorId: ALICE,
        name: "Salad",
        yieldPortions: 1,
        tags: ["lunch"],
    });
    const lookup = async (barcode: string) =>
        food({ name: "Cottage Cheese", barcode });
    await addRecipeIngredientByBarcode(
        recipes,
        foods,
        {
            householdId: HH,
            recipeId: pasta.id,
            barcode: "070852010016",
            amount: 50,
        },
        { lookup },
    );
    await addFoodByBarcode(
        fridge,
        foods,
        {
            householdId: HH,
            locationId: loc.id,
            barcode: "070852010016",
            amount: 50,
        },
        { lookup },
    );
    const peanut = await addRecipeManualIngredient(recipes, foods, {
        householdId: HH,
        recipeId: salad.id,
        name: "peanut butter",
        amount: 20,
    });
    await updateFood(foods, HH, peanut.foodId!, {
        allergens: ["peanut"],
        nutritionSource: "manual",
    });
    const catalog = new Map(
        (await foods.listFoods(HH)).map((row) => [row.id, row]),
    );
    const stock = (await fridge.listItems(HH)).map((item) => ({
        quantity: item.quantity,
        foodId: item.foodId,
    }));
    const byTag = await listRecipesFiltered(recipes, HH, catalog, stock, {
        tag: "Dinner",
    });
    expect(byTag.map((row) => row.name)).toEqual(["Pasta"]);
    const canMake = await listRecipesFiltered(recipes, HH, catalog, stock, {
        canMakeNow: true,
    });
    expect(canMake.map((row) => row.name)).toEqual(["Pasta"]);
    const safe = await listRecipesFiltered(recipes, HH, catalog, stock, {
        safeFor: {
            allergens: [
                {
                    id: "a1",
                    householdId: HH,
                    userId: BOB,
                    allergen: "peanut",
                    otherLabel: null,
                },
            ],
            dislikes: [],
        },
    });
    expect(safe.map((row) => row.name)).toEqual(["Pasta"]);
});

test("importRecipeFromText links prep-sized ingredient lines via lookup variants", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    foods.setPluralsSameFood(HH, true);
    const eggs = await foods.insertFood(
        newFood({ householdId: HH, kind: "food", name: "Eggs" }),
    );
    const mozzarella = await foods.insertFood(
        newFood({ householdId: HH, kind: "food", name: "Fresh mozzarella" }),
    );

    const result = await importRecipeFromText(
        store,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "Caprese",
            instructions: "Assemble.",
            name: "Caprese",
            ingredients: [
                { name: "large eggs (beaten)" },
                { name: "chopped fresh mozzarella" },
            ],
        },
        { lookup: async () => null },
    );

    expect(result.ingredients).toHaveLength(2);
    const eggRow = result.ingredients.find(
        (row) => row.displayName === eggs.name,
    );
    const mozRow = result.ingredients.find(
        (row) => row.displayName === mozzarella.name,
    );
    expect(eggRow?.foodId).toBe(eggs.id);
    expect(mozRow?.foodId).toBe(mozzarella.id);
    expect((await foods.getFood(HH, eggs.id))?.name).toBe("Eggs");
    expect((await foods.getFood(HH, mozzarella.id))?.name).toBe(
        "Fresh mozzarella",
    );
    expect(
        (await foods.listFoods(HH)).filter((f) => !f.archivedAt),
    ).toHaveLength(2);
});

test("importRecipeFromText find-or-creates foods and reports nutrition gaps", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const result = await importRecipeFromText(
        store,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "Pancakes\nMix and fry.",
            instructions: "Mix and fry.",
            sourceUrl: "https://example.com/pancakes",
            name: "Pancakes",
            yieldPortions: 4,
            tags: ["breakfast"],
            ingredients: [
                { name: "Flour", amount: 120, unit: "g", note: "sifted" },
                { name: "Milk", amount: 200, unit: "ml" },
            ],
        },
        { lookup: async () => null },
    );
    expect(result.recipe.name).toBe("Pancakes");
    expect(result.recipe.instructions).toBe("Mix and fry.");
    expect(result.recipe.sourceUrl).toBe("https://example.com/pancakes");
    expect(result.ingredients).toHaveLength(2);
    expect(result.ingredients[0]?.note).toBe("sifted");
    expect(result.ingredients[0]?.foodId).toBeTruthy();
    expect(result.ingredients[1]?.quantity!.unit).toBe("ml");
    expect(
        result.gaps.find((row) => row.displayName === "Flour")?.missing,
    ).toContain("nutrition");
    expect(
        result.gaps.find((row) => row.displayName === "Milk")?.missing,
    ).toEqual(["nutrition", "grams_per_ml"]);
    const again = await importRecipeFromText(
        store,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "More pancakes",
            name: "Pancakes 2",
            ingredients: [{ name: "flour", amount: 50 }],
        },
        { lookup: async () => null },
    );
    expect(again.ingredients[0]?.foodId).toBe(result.ingredients[0]?.foodId);
});

function sampleIngredient(
    over: Partial<{
        id: string;
        displayName: string;
        foodId: string | null;
        amount: number;
        unit: string;
    }> = {},
) {
    return {
        id: over.id ?? "ing-1",
        householdId: HH,
        recipeId: "r1",
        kind: "food" as const,
        displayName: over.displayName ?? "Item",
        quantity: { amount: over.amount ?? 100, unit: over.unit ?? "g" },
        foodId: over.foodId === undefined ? "f1" : over.foodId,
        sortOrder: 0,
        note: null,
    };
}

test("recipeNotices and gapFromNotice align with recipeIngredientGaps", async () => {
    const foods = createMemoryFoodsStore();
    const plain = await findOrCreateManualFood(
        foods,
        HH,
        "food",
        "Half and half",
    );
    await updateFood(foods, HH, plain.id, { gramsPerMl: 1 });
    const catalog = await effectiveFoodsByIds(foods, HH, [plain.id]);
    const eff = catalog.get(plain.id)!;
    const ing = sampleIngredient({
        displayName: "Half and half",
        foodId: plain.id,
        amount: 60,
        unit: "ml",
    });

    const rId = "r-gap-test";
    expect(recipeNotices(rId, [{ ...ing, foodId: null }], catalog)).toEqual([
        expect.objectContaining({
            code: "recipe.no_food",
            subject: { kind: "recipe_ingredient", id: ing.id, recipeId: rId },
            related: [],
            params: { name: ing.displayName },
        }),
    ]);

    const noFoodGaps = recipeIngredientGaps(
        { ...ing, foodId: null },
        undefined,
    );
    expect(
        gapFromNotice(
            recipeNotices(rId, [{ ...ing, foodId: null }], catalog)[0]!,
        ),
    ).toEqual(noFoodGaps[0]!);

    const effNotices = recipeNotices(rId, [ing], catalog);
    expect(effNotices.map((n) => n.code)).toEqual(["recipe.no_nutrition"]);
    expect(effNotices[0]).toMatchObject({
        subject: { kind: "recipe_ingredient", id: ing.id, recipeId: rId },
        related: [],
        params: { name: ing.displayName, foodId: plain.id },
    });
    expect(gapFromNotice(effNotices[0]!)).toEqual(
        recipeIngredientGaps(ing, eff)[0]!,
    );

    const product = await createProduct(foods, HH, plain.id, {
        name: "Store Half and Half",
        defaultUnit: "ml",
        nutritionSource: "manual",
    });
    await setUsualProduct(foods, HH, plain.id, product.id);
    const withUsual = (await effectiveFoodsByIds(foods, HH, [plain.id])).get(
        plain.id,
    )!;
    const usualN = recipeNotices(
        rId,
        [ing],
        await effectiveFoodsByIds(foods, HH, [plain.id]),
    )[0]!;
    expect(usualN).toMatchObject({
        code: "recipe.no_nutrition",
        related: [
            { kind: "food", id: product.id, name: "Store Half and Half" },
        ],
    });
    expect(gapFromNotice(usualN)).toEqual(
        recipeIngredientGaps(ing, withUsual)[0]!,
    );

    await updateFood(foods, HH, product.id, {
        calories: 100,
        proteinG: 2,
        carbsG: 3,
        fatG: 4,
        nutritionSource: "manual",
    });
    const completeCatalog = await effectiveFoodsByIds(foods, HH, [plain.id]);
    expect(recipeNotices(rId, [ing], completeCatalog)).toEqual([]);

    const partial = await findOrCreateManualFood(foods, HH, "food", "Yogurt");
    await updateFood(foods, HH, partial.id, {
        calories: 80,
        proteinG: null,
        carbsG: 6,
        fatG: null,
        nutritionSource: "manual",
    });
    const partialIng = sampleIngredient({
        displayName: "Yogurt",
        foodId: partial.id,
        unit: "g",
    });
    const partialCat = await effectiveFoodsByIds(foods, HH, [partial.id]);
    const pNotices = recipeNotices(rId, [partialIng], partialCat);
    expect(pNotices[0]).toMatchObject({
        code: "recipe.partial_nutrition",
        params: {
            name: "Yogurt",
            foodId: partial.id,
            missing: ["protein_g", "fat_g"],
        },
    });
    expect(gapFromNotice(pNotices[0]!)).toEqual(
        recipeIngredientGaps(partialIng, partialCat.get(partial.id)!)[0]!,
    );

    const eggs = await findOrCreateManualFood(foods, HH, "food", "Eggs");
    const eggIng = sampleIngredient({
        displayName: "Eggs",
        foodId: eggs.id,
        amount: 2,
        unit: "each",
    });
    const eggCat = await effectiveFoodsByIds(foods, HH, [eggs.id]);
    const eggFood = eggCat.get(eggs.id)!;
    const eggNotes = recipeNotices(rId, [eggIng], eggCat);
    expect(eggNotes.map((n) => n.code)).toEqual([
        "recipe.no_nutrition",
        "recipe.missing_grams_per_each",
    ]);
    expect(gapFromNotice(eggNotes[0]!)).toEqual(
        recipeIngredientGaps(eggIng, eggFood)[0]!,
    );
    expect(gapFromNotice(eggNotes[1]!)).toEqual(
        recipeIngredientGaps(eggIng, eggFood)[1]!,
    );

    const badUnit = sampleIngredient({
        displayName: "Spice",
        foodId: plain.id,
        unit: "pinch",
    });
    const spiceNotices = recipeNotices(rId, [badUnit], catalog);
    expect(spiceNotices.some((n) => n.code === "recipe.unknown_unit")).toBe(
        true,
    );
    const unknown = spiceNotices.find((n) => n.code === "recipe.unknown_unit")!;
    expect(gapFromNotice(unknown)).toEqual(
        recipeIngredientGaps(badUnit, eff).find(
            (g) => g.reason === "unknown_unit",
        )!,
    );
});

test("macrosForPerson incomplete mirrors recipe gap notices", async () => {
    const foods = createMemoryFoodsStore();
    const plain = await findOrCreateManualFood(
        foods,
        HH,
        "food",
        "Half and half",
    );
    await updateFood(foods, HH, plain.id, { gramsPerMl: 1 });
    const ing = sampleIngredient({
        displayName: "Half and half",
        foodId: plain.id,
        amount: 60,
        unit: "ml",
    });

    const yogurt = await findOrCreateManualFood(foods, HH, "food", "Yogurt");
    await updateFood(foods, HH, yogurt.id, {
        calories: 80,
        proteinG: null,
        carbsG: 6,
        fatG: null,
        nutritionSource: "manual",
    });
    const yogurtIng = sampleIngredient({
        displayName: "Yogurt",
        foodId: yogurt.id,
        unit: "g",
    });

    const eggs = await findOrCreateManualFood(foods, HH, "food", "Eggs");
    const eggIng = sampleIngredient({
        displayName: "Eggs",
        foodId: eggs.id,
        amount: 2,
        unit: "each",
    });

    const combos: RecipeIngredient[][] = [
        [{ ...ing, foodId: null }],
        [ing],
        [yogurtIng],
        [eggIng],
    ];
    for (const list of combos) {
        const ids = list
            .map((i) => i.foodId)
            .filter((id): id is string => id != null);
        const cat = await effectiveFoodsByIds(foods, HH, ids);
        const macros = macrosForPerson(list, 1, 1, cat);
        const gapNotices = recipeNotices("r1", list, cat);
        expect(macros.incomplete).toBe(gapNotices.length > 0);
    }
});

test("macrosForPerson uses the exact per-portion amount for a high-yield recipe in cups", async () => {
    const foods = createMemoryFoodsStore();
    const oil = await findOrCreateManualFood(foods, HH, "food", "Oil");
    await updateFood(foods, HH, oil.id, {
        calories: 884,
        proteinG: 0,
        carbsG: 0,
        fatG: 100,
        gramsPerMl: 0.92,
        nutritionSource: "manual",
    });
    const mix = await findOrCreateManualFood(foods, HH, "food", "Mix");
    await updateFood(foods, HH, mix.id, {
        calories: 400,
        proteinG: 10,
        carbsG: 80,
        fatG: 10,
        gramsPerMl: 0.5,
        nutritionSource: "manual",
    });
    const list = [
        sampleIngredient({
            id: "ing-oil",
            displayName: "Oil",
            foodId: oil.id,
            amount: 0.5,
            unit: "cup",
        }),
        sampleIngredient({
            id: "ing-mix",
            displayName: "Mix",
            foodId: mix.id,
            amount: 2,
            unit: "cup",
        }),
    ];
    const cat = await effectiveFoodsByIds(foods, HH, [oil.id, mix.id]);
    // Yield 16, one portion, 1 cup = 240 ml. Oil: 0.5 cup / 16 = 0.03125 cup
    // = 7.5 ml = 6.9 g -> 61.0 kcal, 6.9 g fat. Mix: 0.125 cup = 30 ml = 15 g
    // -> 60 kcal, 1.5 g fat. Rounding the portion to 0.1 cup first gave
    // 0 g oil and 12 g mix.
    const macros = macrosForPerson(list, 16, 1, cat);
    expect(macros.incomplete).toBe(false);
    expect(macros.calories).toBe(121);
    expect(macros.fat_g).toBe(8.4);
    expect(macros.protein_g).toBe(1.5);
    expect(macros.carbs_g).toBe(12);
});

async function perHundredMlOil(
    foods: ReturnType<typeof createMemoryFoodsStore>,
    gramsPerMl: number | null,
) {
    const oil = await findOrCreateManualFood(foods, HH, "food", "Oil");
    const saved = await updateFood(foods, HH, oil.id, {
        calories: 884,
        proteinG: 0,
        carbsG: 0,
        fatG: 100,
        gramsPerMl,
        nutritionSource: "manual",
    });
    // The columns are per 100 ml (updateFood has no basis field).
    return (await foods.updateFoodRow({ ...saved, nutritionBasis: "100ml" }))!;
}

test("macrosForPerson scales a per-100 ml food by ml, not by its density", async () => {
    const foods = createMemoryFoodsStore();
    const oil = await perHundredMlOil(foods, 0.92);
    const cat = await effectiveFoodsByIds(foods, HH, [oil.id]);
    const list = [
        sampleIngredient({
            displayName: "Oil",
            foodId: oil.id,
            amount: 100,
            unit: "ml",
        }),
    ];
    // 100 ml of a per-100 ml food is exactly its columns, not 92 g of them.
    const macros = macrosForPerson(list, 1, 1, cat);
    expect(macros.incomplete).toBe(false);
    expect(macros.calories).toBe(884);
    expect(macros.fat_g).toBe(100);
});

test("macrosForPerson counts a per-100 ml food in ml with no grams per ml", async () => {
    const foods = createMemoryFoodsStore();
    const oil = await perHundredMlOil(foods, null);
    const cat = await effectiveFoodsByIds(foods, HH, [oil.id]);
    const list = [
        sampleIngredient({
            displayName: "Oil",
            foodId: oil.id,
            amount: 0.5,
            unit: "cup",
        }),
    ];
    expect(recipeIngredientGaps(list[0]!, cat.get(oil.id))).toEqual([]);
    // Half a cup is 120 ml.
    const macros = macrosForPerson(list, 1, 1, cat);
    expect(macros.incomplete).toBe(false);
    expect(macros.calories).toBe(1060.8);
    expect(macros.fat_g).toBe(120);
});

test("macrosForPerson turns grams of a per-100 ml food into ml through its density", async () => {
    const foods = createMemoryFoodsStore();
    const oil = await perHundredMlOil(foods, 0.92);
    const cat = await effectiveFoodsByIds(foods, HH, [oil.id]);
    const list = [
        sampleIngredient({
            displayName: "Oil",
            foodId: oil.id,
            amount: 92,
            unit: "g",
        }),
    ];
    // 92 g at 0.92 g/ml is 100 ml.
    const macros = macrosForPerson(list, 1, 1, cat);
    expect(macros.incomplete).toBe(false);
    expect(macros.calories).toBe(884);
    expect(macros.fat_g).toBe(100);
});

test("a per-100 ml food in grams with no grams per ml is a gap", async () => {
    const foods = createMemoryFoodsStore();
    const oil = await perHundredMlOil(foods, null);
    const cat = await effectiveFoodsByIds(foods, HH, [oil.id]);
    const ingredient = sampleIngredient({
        displayName: "Oil",
        foodId: oil.id,
        amount: 92,
        unit: "g",
    });
    expect(
        recipeIngredientGaps(ingredient, cat.get(oil.id)).map((g) => g.reason),
    ).toEqual(["missing_grams_per_ml"]);
    const macros = macrosForPerson([ingredient], 1, 1, cat);
    expect(macros.incomplete).toBe(true);
    expect(macros.calories).toBeNull();
});

test("macrosForPerson rounds once per total, not per ingredient", async () => {
    const foods = createMemoryFoodsStore();
    const ids: string[] = [];
    for (const name of ["A", "B", "C"]) {
        const food = await findOrCreateManualFood(foods, HH, "food", name);
        await updateFood(foods, HH, food.id, {
            calories: 100,
            proteinG: 0.04,
            carbsG: 0,
            fatG: 0,
            nutritionSource: "manual",
        });
        ids.push(food.id);
    }
    const list = ids.map((foodId, i) =>
        sampleIngredient({
            id: `ing-${i}`,
            displayName: `F${i}`,
            foodId,
            amount: 100,
            unit: "g",
        }),
    );
    const cat = await effectiveFoodsByIds(foods, HH, ids);
    // 3 x 0.04 g protein = 0.12 g -> 0.1; each 0.04 alone would round to 0.
    const macros = macrosForPerson(list, 1, 1, cat);
    expect(macros.protein_g).toBe(0.1);
    expect(macros.calories).toBe(300);
});

test("recipeIngredientGaps reports every reason in order", async () => {
    const foods = createMemoryFoodsStore();
    const plain = await findOrCreateManualFood(
        foods,
        HH,
        "food",
        "Half and half",
    );
    await updateFood(foods, HH, plain.id, { gramsPerMl: 1 });
    const catalog = await effectiveFoodsByIds(foods, HH, [plain.id]);
    const eff = catalog.get(plain.id)!;
    const ing = sampleIngredient({
        displayName: "Half and half",
        foodId: plain.id,
        amount: 60,
        unit: "ml",
    });
    expect(recipeIngredientGaps(ing, undefined)).toEqual([
        expect.objectContaining({
            reason: "no_food",
            message: "Half and half: not linked to a food",
        }),
    ]);
    expect(recipeIngredientGaps(ing, eff).map((g) => g.reason)).toEqual([
        "no_nutrition",
    ]);
    expect(recipeIngredientGaps(ing, eff)[0]?.message).toBe(
        "Half and half: no nutrition — add it, or pick a usual product",
    );

    const product = await createProduct(foods, HH, plain.id, {
        name: "Store Half and Half",
        defaultUnit: "ml",
        nutritionSource: "manual",
    });
    await setUsualProduct(foods, HH, plain.id, product.id);
    const withUsual = (await effectiveFoodsByIds(foods, HH, [plain.id])).get(
        plain.id,
    )!;
    expect(recipeIngredientGaps(ing, withUsual)[0]?.message).toBe(
        "Half and half: no nutrition — its usual product, Store Half and Half, has none either",
    );

    await updateFood(foods, HH, product.id, {
        calories: 100,
        proteinG: 2,
        carbsG: 3,
        fatG: 4,
        nutritionSource: "manual",
    });
    const completeCatalog = await effectiveFoodsByIds(foods, HH, [plain.id]);
    expect(recipeIngredientGaps(ing, completeCatalog.get(plain.id)!)).toEqual(
        [],
    );

    const partial = await findOrCreateManualFood(foods, HH, "food", "Yogurt");
    await updateFood(foods, HH, partial.id, {
        calories: 80,
        proteinG: null,
        carbsG: 6,
        fatG: null,
        nutritionSource: "manual",
    });
    const partialIng = sampleIngredient({
        displayName: "Yogurt",
        foodId: partial.id,
        unit: "g",
    });
    const partialGaps = recipeIngredientGaps(
        partialIng,
        (await effectiveFoodsByIds(foods, HH, [partial.id])).get(partial.id),
    );
    expect(partialGaps[0]).toMatchObject({
        reason: "partial_nutrition",
        missingNutrients: ["protein_g", "fat_g"],
        message: "Yogurt: missing protein and fat",
    });

    const eggs = await findOrCreateManualFood(foods, HH, "food", "Eggs");
    const eggIng = sampleIngredient({
        displayName: "Eggs",
        foodId: eggs.id,
        amount: 2,
        unit: "each",
    });
    const both = recipeIngredientGaps(
        eggIng,
        (await effectiveFoodsByIds(foods, HH, [eggs.id])).get(eggs.id),
    );
    expect(both.map((g) => g.reason)).toEqual([
        "no_nutrition",
        "missing_grams_per_each",
    ]);

    expect(
        recipeIngredientGaps(
            sampleIngredient({
                displayName: "Flour",
                foodId: plain.id,
                unit: "g",
            }),
            (await effectiveFoodsByIds(foods, HH, [plain.id])).get(plain.id),
        ),
    ).toEqual([]);

    const badUnit = sampleIngredient({
        displayName: "Spice",
        foodId: plain.id,
        unit: "pinch",
    });
    expect(recipeIngredientGaps(badUnit, eff).map((g) => g.reason)).toContain(
        "unknown_unit",
    );
});

test("macrosForPerson names Half and half nutrition gap and completes with usual product", async () => {
    const foods = createMemoryFoodsStore();
    const recipes = createMemoryRecipesStore();
    const plain = await findOrCreateManualFood(
        foods,
        HH,
        "food",
        "Half and half",
    );
    await updateFood(foods, HH, plain.id, { gramsPerMl: 1 });
    const recipe = await createRecipe(recipes, {
        householdId: HH,
        creatorId: ALICE,
        name: "Coffee",
        yieldPortions: 1,
    });
    const ingredient = await addRecipeManualIngredient(recipes, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Half and half",
        amount: 60,
        unit: "ml",
    });
    let catalog = await effectiveFoodsByIds(foods, HH, [plain.id]);
    const incomplete = macrosForPerson([ingredient], 1, 1, catalog);
    expect(incomplete.incomplete).toBe(true);
    expect(
        recipeIngredientGaps(ingredient, catalog.get(plain.id)!)[0]?.reason,
    ).toBe("no_nutrition");

    const product = await createProduct(foods, HH, plain.id, {
        name: "Member's Mark Half and Half",
        defaultUnit: "ml",
        calories: 130,
        proteinG: 2,
        carbsG: 4,
        fatG: 11,
        nutritionSource: "manual",
        gramsPerMl: 1,
    });
    await setUsualProduct(foods, HH, plain.id, product.id);
    catalog = await effectiveFoodsByIds(foods, HH, [plain.id]);
    const complete = macrosForPerson([ingredient], 1, 1, catalog);
    expect(complete.incomplete).toBe(false);
    expect(complete.calories).toBe(78);
});

test("macrosForPerson sets incomplete when nutrition gaps exist", async () => {
    const foods = createMemoryFoodsStore();
    const recipes = createMemoryRecipesStore();
    const cases: Array<() => Promise<void>> = [
        async () => {
            const oats = await findOrCreateManualFood(
                foods,
                HH,
                "food",
                "Oats",
            );
            await updateFood(foods, HH, oats.id, {
                calories: 389,
                proteinG: 17,
                carbsG: 66,
                fatG: 7,
                nutritionSource: "manual",
            });
            const recipe = await createRecipe(recipes, {
                householdId: HH,
                creatorId: ALICE,
                name: "Porridge",
                yieldPortions: 1,
            });
            const ing = await addRecipeManualIngredient(recipes, foods, {
                householdId: HH,
                recipeId: recipe.id,
                name: "Oats",
                amount: 50,
                unit: "g",
            });
            const catalog = await effectiveFoodsByIds(foods, HH, [oats.id]);
            const macros = macrosForPerson([ing], 1, 1, catalog);
            expect(macros.incomplete).toBe(false);
        },
        async () => {
            const plain = await findOrCreateManualFood(
                foods,
                HH,
                "food",
                "Milk",
            );
            const recipe = await createRecipe(recipes, {
                householdId: HH,
                creatorId: ALICE,
                name: "Drink",
                yieldPortions: 1,
            });
            const ing = await addRecipeManualIngredient(recipes, foods, {
                householdId: HH,
                recipeId: recipe.id,
                name: "Milk",
                amount: 200,
                unit: "ml",
            });
            const catalog = await effectiveFoodsByIds(foods, HH, [plain.id]);
            const macros = macrosForPerson([ing], 1, 1, catalog);
            expect(macros.incomplete).toBe(true);
        },
    ];
    for (const run of cases) await run();
});

test("total portions default to the members' sum and may only grow it", () => {
    expect(resolveTotalPortions(3)).toBe(3);
    expect(resolveTotalPortions(3, null)).toBe(3);
    // Whole batch, leftovers, and baking ahead with nobody eating yet.
    expect(resolveTotalPortions(2, 10)).toBe(10);
    expect(resolveTotalPortions(0, 10)).toBe(10);
    expect(() => resolveTotalPortions(0)).toThrow(RecipeInputError);
    expect(() => resolveTotalPortions(3, 2)).toThrow(/can't be less/);
    expect(() => resolveTotalPortions(0, 0)).toThrow(RecipeInputError);
    expect(() => resolveTotalPortions(0, Number.NaN)).toThrow(RecipeInputError);
});

test("recipeSteps splits lines and drops typed numbering", () => {
    expect(recipeSteps(null)).toEqual([]);
    expect(recipeSteps("  \n ")).toEqual([]);
    expect(
        recipeSteps("1. Boil water\n2) Add pasta\n\nStep 3: Drain\n- Serve"),
    ).toEqual(["Boil water", "Add pasta", "Drain", "Serve"]);
    expect(recipeSteps("1.5 cups flour into a bowl\r\nWhisk")).toEqual([
        "1.5 cups flour into a bowl",
        "Whisk",
    ]);
});

test("recipeSteps treats paragraphs as steps when blank lines separate them", () => {
    expect(
        recipeSteps(
            "Heat the oil\nin a large pan.\n\n2. Add onions\nand stir.",
        ),
    ).toEqual(["Heat the oil in a large pan.", "Add onions and stir."]);
});

test("recipeSteps wraps unnumbered lines into the numbered step above", () => {
    expect(recipeSteps("1. Boil the water\nwith salt\n2. Add pasta")).toEqual([
        "Boil the water with salt",
        "Add pasta",
    ]);
});

test("recipe ingredient null quantity round-trips row mappers", () => {
    const ingredient = recipeIngredientFromRow({
        id: "ing-1",
        household_id: HH,
        recipe_id: "rec-1",
        kind: "food",
        display_name: "Salt",
        amount: null,
        unit: null,
        sort_order: 0,
        food_id: "food-salt",
        note: "to taste",
    });
    expect(ingredient.quantity).toBeNull();
    const row = recipeIngredientToRow(ingredient);
    expect(row.amount).toBeNull();
    expect(row.unit).toBeNull();
    expect(recipeIngredientFromRow(row as never).quantity).toBeNull();
});

test("macrosForPerson counts only measured ingredients when one is unmeasured", async () => {
    const foods = createMemoryFoodsStore();
    const flour = await findOrCreateManualFood(foods, HH, "food", "Flour");
    await updateFood(foods, HH, flour.id, {
        calories: 364,
        proteinG: 10,
        carbsG: 76,
        fatG: 1,
    });
    const salt = await findOrCreateManualFood(foods, HH, "food", "Salt");
    await updateFood(foods, HH, salt.id, {
        calories: 9999,
        proteinG: 999,
        carbsG: 999,
        fatG: 999,
    });
    const catalog = await effectiveFoodsByIds(foods, HH, [flour.id, salt.id]);
    const measured = recipeIngredientFromRow({
        id: "i-flour",
        household_id: HH,
        recipe_id: "r1",
        kind: "food",
        display_name: "Flour",
        amount: 100,
        unit: "g",
        sort_order: 0,
        food_id: flour.id,
    });
    const unmeasured = recipeIngredientFromRow({
        id: "i-salt",
        household_id: HH,
        recipe_id: "r1",
        kind: "food",
        display_name: "Salt",
        amount: null,
        unit: null,
        sort_order: 1,
        food_id: salt.id,
        note: "to taste",
    });
    const macros = macrosForPerson([measured, unmeasured], 1, 1, catalog);
    expect(macros.incomplete).toBe(true);
    expect(
        recipeIngredientGaps(unmeasured, catalog.get(salt.id)!)?.[0]?.message,
    ).toContain("Salt has no amount");
    expect(macros.calories).toBe(364);
    expect(macros.protein_g).toBe(10);
    expect(macros.carbs_g).toBe(76);
    expect(macros.fat_g).toBe(1);
});

test("updateRecipeIngredient uses food default unit when measuring unmeasured ingredient", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const eggs = await findOrCreateManualFood(foods, HH, "food", "Eggs");
    await updateFood(foods, HH, eggs.id, { defaultUnit: "each" });
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Omelette",
        yieldPortions: 1,
    });
    const ingredient = await store.insertIngredient({
        id: "ing-eggs",
        householdId: HH,
        recipeId: recipe.id,
        kind: "food",
        displayName: "Eggs",
        quantity: null,
        foodId: eggs.id,
        sortOrder: 0,
        note: "to taste",
    });
    const updated = await updateRecipeIngredient(
        store,
        HH,
        recipe.id,
        ingredient.id,
        { amount: 2 },
        foods,
    );
    expect(updated.quantity).toEqual({ amount: 2, unit: "each" });
    // The web form always posts ing_unit; a blank one is "not given", not grams.
    await updateRecipeIngredient(
        store,
        HH,
        recipe.id,
        ingredient.id,
        { amount: null },
        foods,
    );
    const blankUnit = await updateRecipeIngredient(
        store,
        HH,
        recipe.id,
        ingredient.id,
        { amount: 3, unit: "", note: "" },
        foods,
    );
    expect(blankUnit.quantity).toEqual({ amount: 3, unit: "each" });
    // Saving the note alone keeps a measured amount.
    const noteOnly = await updateRecipeIngredient(
        store,
        HH,
        recipe.id,
        ingredient.id,
        { amount: 3, unit: "each", note: "beaten" },
        foods,
    );
    expect(noteOnly.quantity).toEqual({ amount: 3, unit: "each" });
});

test("unmeasured ingredient per-portion and per-person amounts stay null", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const salt = await findOrCreateManualFood(foods, HH, "food", "Salt");
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Soup",
        yieldPortions: 4,
    });
    await store.insertIngredient({
        id: "ing-salt",
        householdId: HH,
        recipeId: recipe.id,
        kind: "food",
        displayName: "Salt",
        quantity: null,
        foodId: salt.id,
        sortOrder: 0,
        note: "to taste",
    });
    for (const portions of [1, 2, 7] as const) {
        await setPersonPortion(store, {
            householdId: HH,
            recipeId: recipe.id,
            userId: ALICE,
            portionCount: portions,
        });
        const view = await getRecipeView(store, HH, recipe.id, ALICE);
        expect(view.ingredients[0]?.perPortionAmount).toBeNull();
        expect(view.ingredients[0]?.personAmount).toBeNull();
    }
});

test("addRecipeToGrocery handles unmeasured salt against list and stock", async () => {
    const recipes = createMemoryRecipesStore();
    const grocery = createMemoryGroceryStore();
    const settings = createMemorySettingsStore();
    const foods = createMemoryFoodsStore();
    const fridge = createMemoryFridgeStore();
    const salt = await findOrCreateManualFood(foods, HH, "food", "Salt");
    await updateFood(foods, HH, salt.id, { defaultUnit: "g" });
    const recipe = await createRecipe(recipes, {
        householdId: HH,
        creatorId: ALICE,
        name: "Eggs",
        yieldPortions: 1,
    });
    await recipes.insertIngredient({
        id: "ing-salt",
        householdId: HH,
        recipeId: recipe.id,
        kind: "food",
        displayName: "Salt",
        quantity: null,
        foodId: salt.id,
        sortOrder: 0,
        note: "to taste",
    });
    const store = await createGroceryStore(settings, HH, "Shop");
    const catalog = await effectiveFoodsByIds(foods, HH, [salt.id]);
    const base = {
        recipes,
        grocery,
        settings,
        foods,
        householdId: HH,
        recipeId: recipe.id,
        storeId: store.id,
        portionCounts: [1],
        foodsById: catalog,
    };
    const first = await addRecipeToGrocery({
        ...base,
        fridgeItems: [],
    });
    expect(first.added).toHaveLength(1);
    // The amount is a placeholder under the note: never 1 g of salt.
    expect(first.added[0]?.quantity).toEqual({ amount: 1, unit: "each" });
    expect(first.added[0]?.note).toBe("to taste");
    const again = await addRecipeToGrocery({
        ...base,
        fridgeItems: [],
    });
    expect(again.added).toHaveLength(0);
    await grocery.deleteLine(HH, first.added[0]!.id);
    const loc = await addLocation(fridge, HH, "Pantry");
    await addFoodById(fridge, foods, {
        householdId: HH,
        locationId: loc.id,
        foodId: salt.id,
        amount: 50,
        unit: "g",
    });
    const saltItem = (await listFridge(fridge, HH)).items.find(
        (row) => row.foodId === salt.id,
    );
    const withStock = await addRecipeToGrocery({
        ...base,
        fridgeItems: [{ quantity: saltItem!.quantity, foodId: salt.id }],
    });
    expect(withStock.added).toHaveLength(0);
});

test("addRecipeToGrocery skips unmeasured when usual product is already on the list", async () => {
    const recipes = createMemoryRecipesStore();
    const grocery = createMemoryGroceryStore();
    const settings = createMemorySettingsStore();
    const foods = createMemoryFoodsStore();
    const plain = await findOrCreateManualFood(foods, HH, "food", "Salt");
    const morton = await createProduct(foods, HH, plain.id, {
        name: "Morton Salt",
        brand: "Morton",
    });
    const store = await createGroceryStore(settings, HH, "Shop");
    const sections = await settings.listSections(store.id);
    await grocery.insertLine({
        id: crypto.randomUUID(),
        householdId: HH,
        storeId: store.id,
        sectionId: sections[0]!.id,
        kind: "food",
        displayName: "Morton Salt",
        quantity: { amount: 1, unit: "g" },
        foodId: morton.id,
        checked: false,
        note: "to taste",
        source: "manual",
        sourceFridgeItemId: null,
    });
    const recipe = await createRecipe(recipes, {
        householdId: HH,
        creatorId: ALICE,
        name: "Eggs",
        yieldPortions: 1,
    });
    await recipes.insertIngredient({
        id: "ing-salt",
        householdId: HH,
        recipeId: recipe.id,
        kind: "food",
        displayName: "Salt",
        quantity: null,
        foodId: plain.id,
        sortOrder: 0,
        note: "to taste",
    });
    const catalog = await effectiveFoodsByIds(foods, HH, [plain.id]);
    const result = await addRecipeToGrocery({
        recipes,
        grocery,
        settings,
        foods,
        householdId: HH,
        recipeId: recipe.id,
        storeId: store.id,
        portionCounts: [1],
        foodsById: catalog,
        fridgeItems: [],
    });
    expect(result.added).toHaveLength(0);
});

test("importRecipeFromText optional amount instructions and rollback", async () => {
    const recipes = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const lookup = async () => null;
    const imported = await importRecipeFromText(
        recipes,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "Raw paste\n\nStep 1: mix",
            instructions: "Step 1: mix\nStep 2: bake",
            name: "Bread",
            ingredients: [
                { name: "Salt" },
                { name: "Flour", amount: 500, unit: "g" },
            ],
        },
        { lookup },
    );
    expect(imported.ingredients[0]?.quantity).toBeNull();
    // No invented note: an import only counts as not measured when it says so.
    expect(imported.ingredients[0]?.note).toBeNull();
    expect(imported.recipe.verification).toBe("unverified");
    expect(imported.recipe.instructions).toBe("Step 1: mix\nStep 2: bake");
    const legacy = await importRecipeFromText(
        recipes,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "Title\nBody only",
            name: "Legacy",
            ingredients: [],
        },
        { lookup },
    );
    expect(legacy.recipe.instructions).toBeNull();
    expect(legacy.verification).toBe("unverified");
    expect(legacy.problems.some((p) => p.code === "no_instructions")).toBe(
        true,
    );
    const imp = await recipes.getImport(HH, legacy.recipe.id);
    expect(imp?.sourceText).toBe("Title\nBody only");
    const supply = await findOrCreateManualFood(foods, HH, "supply", "Spice");
    const rollback = async <T>(fn: () => Promise<T>): Promise<T> => {
        const recipeIdsBefore = new Set(
            (await recipes.listRecipes(HH)).map((row) => row.id),
        );
        const foodIdsBefore = new Set(
            (await foods.listFoods(HH)).map((row) => row.id),
        );
        try {
            return await fn();
        } catch (err) {
            for (const row of await recipes.listRecipes(HH)) {
                if (!recipeIdsBefore.has(row.id)) {
                    await recipes.deleteRecipe(HH, row.id);
                }
            }
            for (const row of await foods.listFoods(HH)) {
                if (!foodIdsBefore.has(row.id)) {
                    await foods.updateFoodRow({
                        ...row,
                        archivedAt: new Date().toISOString(),
                    });
                }
            }
            throw err;
        }
    };
    await expect(
        importRecipeFromText(
            recipes,
            foods,
            {
                householdId: HH,
                creatorId: ALICE,
                text: "Bad import",
                name: "Bad",
                ingredients: [
                    { name: "Ok", amount: 1, unit: "g" },
                    { name: "Ok2", amount: 1, unit: "g" },
                    { name: "Spice", amount: 1, unit: "g", foodId: supply.id },
                ],
            },
            { lookup, transaction: rollback },
        ),
    ).rejects.toThrow(/supply/);
    expect((await recipes.listRecipes(HH)).some((r) => r.name === "Bad")).toBe(
        false,
    );
    expect((await foods.listFoods(HH)).some((f) => f.name === "Ok")).toBe(
        false,
    );
    expect((await foods.listFoods(HH)).some((f) => f.name === "Ok2")).toBe(
        false,
    );
});

test("createRecipe defaults to verified", async () => {
    const store = createMemoryRecipesStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Handmade",
        yieldPortions: 2,
    });
    expect(recipe.verification).toBe("verified");
});

test("importRecipeFromText keeps a complete recipe a draft, ready to save", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const result = await importRecipeFromText(
        store,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "Raw caption",
            instructions: "1. Mix\n2. Bake",
            name: "Complete",
            ingredients: [{ name: "Flour", amount: 200, unit: "g" }],
        },
        { lookup: async () => null },
    );
    expect(result.verification).toBe("unverified");
    expect(result.recipe.draftExpiresAt).not.toBeNull();
    expect(result.problems).toHaveLength(0);
    const imp = await store.getImport(HH, result.recipe.id);
    expect(imp?.sourceKind).toBe("text");
    expect(imp?.sourceText).toBe("Raw caption");
});

test("importRecipeFromText stays unverified when instructions are missing", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const result = await importRecipeFromText(
        store,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "Caption only",
            instructions: "",
            name: "Incomplete",
            ingredients: [{ name: "Flour", amount: 200, unit: "g" }],
        },
        { lookup: async () => null },
    );
    expect(result.verification).toBe("unverified");
    expect(result.problems.some((p) => p.code === "no_instructions")).toBe(
        true,
    );
});

test("importRecipeFromText without instructions field keeps source text separate", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const result = await importRecipeFromText(
        store,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "Raw caption only",
            name: "No steps param",
            ingredients: [{ name: "Flour", amount: 100, unit: "g" }],
        },
        { lookup: async () => null },
    );
    expect(result.recipe.instructions).toBeNull();
    expect(result.verification).toBe("unverified");
    expect(result.problems.some((p) => p.code === "no_instructions")).toBe(
        true,
    );
    const imp = await store.getImport(HH, result.recipe.id);
    expect(imp?.sourceText).toBe("Raw caption only");
});

test("addRecipeManualIngredient with unmeasured amount stores to taste", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Seasoned",
        yieldPortions: 2,
        instructions: "1. Mix",
    });
    const ingredient = await addRecipeManualIngredient(store, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Salt",
        amount: null,
    });
    expect(ingredient.quantity).toBeNull();
    expect(ingredient.note).toBe("to taste");
    const saved = await store.getRecipe(HH, recipe.id);
    expect(saved?.verification).toBe("verified");
});

test("updateRecipeIngredient clearing amount with blank note stores to taste", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Adjustable",
        yieldPortions: 2,
        instructions: "1. Stir",
    });
    const ingredient = await addRecipeManualIngredient(store, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Pepper",
        amount: 1,
        unit: "g",
    });
    const updated = await updateRecipeIngredient(
        store,
        HH,
        recipe.id,
        ingredient.id,
        { amount: null, note: "" },
        foods,
    );
    expect(updated.quantity).toBeNull();
    expect(updated.note).toBe("to taste");
    const saved = await store.getRecipe(HH, recipe.id);
    expect(saved?.verification).toBe("verified");
});

test("editing a draft until complete records no problems, and only Save verifies it", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const result = await importRecipeFromText(
        store,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "Paste",
            instructions: "",
            name: "Fix me",
            ingredients: [{ name: "Flour", amount: 100, unit: "g" }],
        },
        { lookup: async () => null },
    );
    expect(result.recipe.verification).toBe("unverified");
    const refused = await saveRecipeDraft(store, HH, result.recipe.id);
    expect(refused.saved).toBe(false);
    expect(refused.problems.map((p) => p.code)).toEqual(["no_instructions"]);
    await updateRecipe(store, HH, result.recipe.id, {
        instructions: "1. Stir\n2. Serve",
    });
    expect((await store.getImport(HH, result.recipe.id))?.problems).toEqual([]);
    expect((await store.getRecipe(HH, result.recipe.id))?.verification).toBe(
        "unverified",
    );
    const saved = await saveRecipeDraft(store, HH, result.recipe.id);
    expect(saved).toMatchObject({ saved: true, alreadySaved: false });
    const row = await store.getRecipe(HH, result.recipe.id);
    expect(row?.verification).toBe("verified");
    expect(row?.draftExpiresAt).toBeNull();
    // Saving again is a no-op success.
    expect(await saveRecipeDraft(store, HH, result.recipe.id)).toMatchObject({
        saved: true,
        alreadySaved: true,
    });
});

test("editing a verified recipe keeps it verified", async () => {
    const store = createMemoryRecipesStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Stable",
        yieldPortions: 1,
        instructions: "1. Go",
    });
    await updateRecipe(store, HH, recipe.id, { name: "Stable v2" });
    const saved = await store.getRecipe(HH, recipe.id);
    expect(saved?.verification).toBe("verified");
});

test("ingredient edits bump updatedAt on memory store", async () => {
    const store = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const recipe = await createRecipe(store, {
        householdId: HH,
        creatorId: ALICE,
        name: "Bump",
        yieldPortions: 1,
    });
    const before = recipe.updatedAt;
    setSystemTime(new Date(Date.parse(before) + 5));
    try {
        await addRecipeManualIngredient(store, foods, {
            householdId: HH,
            recipeId: recipe.id,
            name: "Flour",
            amount: 10,
            unit: "g",
        });
    } finally {
        setSystemTime();
    }
    const saved = await store.getRecipe(HH, recipe.id);
    expect(saved!.updatedAt >= before).toBe(true);
    expect(saved!.updatedAt !== before).toBe(true);
});

test("addRecipeToGrocery refuses a draft, saying it is a draft", async () => {
    const recipes = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const grocery = createMemoryGroceryStore();
    const settings = createMemorySettingsStore();
    const store = await createGroceryStore(settings, HH, "Shop");
    const imported = await importRecipeFromText(
        recipes,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "x",
            instructions: "",
            name: "Blocked grocery",
            ingredients: [{ name: "Flour", amount: 1, unit: "g" }],
        },
        { lookup: async () => null },
    );
    await expect(
        addRecipeToGrocery({
            recipes,
            grocery,
            settings,
            foods,
            householdId: HH,
            recipeId: imported.recipe.id,
            storeId: store.id,
            portionCounts: [1],
            foodsById: new Map(),
            fridgeItems: [],
        }),
    ).rejects.toThrow("That recipe is a draft; save it first.");
});

test("cookRecipe refuses a draft, saying it is a draft", async () => {
    const recipes = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const fridge = createMemoryFridgeStore();
    const stock = createMemoryStockStore();
    const imported = await importRecipeFromText(
        recipes,
        foods,
        {
            householdId: HH,
            creatorId: ALICE,
            text: "x",
            instructions: "",
            name: "Blocked cook",
            ingredients: [{ name: "Flour", amount: 1, unit: "g" }],
        },
        { lookup: async () => null },
    );
    await expect(
        cookRecipe(recipes, fridge, stock, foods, {
            householdId: HH,
            recipeId: imported.recipe.id,
            totalPortions: 1,
            deductStock: false,
        }),
    ).rejects.toBeInstanceOf(RecipeUnverifiedError);
    await expect(
        cookRecipe(recipes, fridge, stock, foods, {
            householdId: HH,
            recipeId: imported.recipe.id,
            totalPortions: 1,
            deductStock: false,
        }),
    ).rejects.toThrow("That recipe is a draft; save it first.");
});

test("recipeCanMakeNow and verification filter ignore unverified recipes", async () => {
    const recipe = {
        id: "r1",
        householdId: HH,
        creatorId: ALICE,
        name: "X",
        yieldPortions: 1,
        instructions: "1. Go",
        sourceUrl: null,
        tags: [],
        notes: null,
        prepMinutes: null,
        cookMinutes: null,
        verification: "unverified" as const,
        updatedAt: "2026-01-01T00:00:00.000Z",
    };
    expect(recipeCanMakeNow(recipe, [], [], new Map())).toBe(false);
    const base = {
        canMakeNow: false,
        safeFor: null,
    };
    expect(
        recipeMatchesFilter(recipe, [], new Map(), [], {
            ...base,
            verification: "verified",
        }),
    ).toBe(false);
    expect(
        recipeMatchesFilter(recipe, [], new Map(), [], {
            ...base,
            verification: "unverified",
        }),
    ).toBe(true);
});

const verifiedRecipeBase = {
    id: "r-filter",
    householdId: HH,
    creatorId: ALICE,
    name: "Filter test",
    yieldPortions: 2,
    instructions: "Go",
    sourceUrl: null,
    tags: [],
    notes: null,
    prepMinutes: null as number | null,
    cookMinutes: null as number | null,
    verification: "verified" as const,
    updatedAt: "2026-01-01T00:00:00.000Z",
};

const emptyMacros = {
    calories: null,
    protein_g: null,
    carbs_g: null,
    fat_g: null,
    fiber_g: null,
    sugar_g: null,
    alcohol_g: null,
    incomplete: true,
    incompleteReasons: [],
    gaps: [],
};

test("recipeTotalMinutes sums prep and cook when both known", () => {
    expect(
        recipeTotalMinutes({
            ...verifiedRecipeBase,
            prepMinutes: 10,
            cookMinutes: 15,
        }),
    ).toBe(25);
    expect(recipeTotalMinutes({ ...verifiedRecipeBase, prepMinutes: 5 })).toBe(
        null,
    );
    expect(
        recipeTotalMinutes({ ...verifiedRecipeBase, cookMinutes: 20 }),
    ).toBeNull();
    expect(recipeTotalMinutes(verifiedRecipeBase)).toBeNull();
});

test("recipeHighProtein uses 25% kcal from protein boundary", () => {
    expect(
        recipeHighProtein({ ...emptyMacros, calories: 400, protein_g: 25 }),
    ).toBe(true);
    expect(
        recipeHighProtein({ ...emptyMacros, calories: 400, protein_g: 24.9 }),
    ).toBe(false);
    expect(
        recipeHighProtein({ ...emptyMacros, calories: null, protein_g: 30 }),
    ).toBe(false);
    expect(
        recipeHighProtein({ ...emptyMacros, calories: 400, protein_g: null }),
    ).toBe(false);
});

test("recipeFilters cookable, quick, and missing count", () => {
    const flour = recipeIngredientFromRow({
        id: "i1",
        household_id: HH,
        recipe_id: verifiedRecipeBase.id,
        kind: "food",
        display_name: "Flour",
        amount: 200,
        unit: "g",
        sort_order: 0,
        food_id: "f-flour",
    });
    const eggs = recipeIngredientFromRow({
        id: "i2",
        household_id: HH,
        recipe_id: verifiedRecipeBase.id,
        kind: "food",
        display_name: "Eggs",
        amount: 2,
        unit: "each",
        sort_order: 1,
        food_id: "f-eggs",
    });
    const stock = [{ quantity: { amount: 500, unit: "g" }, foodId: "f-flour" }];
    const foods = new Map([
        [
            "f-flour",
            {
                id: "f-flour",
                name: "Flour",
                grams_per_each: null,
                grams_per_ml: null,
            },
        ],
        [
            "f-eggs",
            {
                id: "f-eggs",
                name: "Eggs",
                grams_per_each: 50,
                grams_per_ml: null,
            },
        ],
    ] as const);
    const [flags] = recipeFilters(
        [
            {
                recipe: {
                    ...verifiedRecipeBase,
                    prepMinutes: 10,
                    cookMinutes: 15,
                },
                ingredients: [flour, eggs],
                macrosPerPortion: {
                    ...emptyMacros,
                    calories: 200,
                    protein_g: 10,
                    incomplete: false,
                },
            },
        ],
        stock,
        foods as never,
    );
    expect(flags?.cookable).toBe(false);
    expect(flags?.missingCount).toBe(1);
    expect(flags?.quick).toBe(true);
    expect(flags?.highProtein).toBe(false);

    const [cookable] = recipeFilters(
        [
            {
                recipe: {
                    ...verifiedRecipeBase,
                    prepMinutes: 45,
                    cookMinutes: null,
                },
                ingredients: [flour],
                macrosPerPortion: {
                    ...emptyMacros,
                    calories: 100,
                    protein_g: 30,
                    incomplete: false,
                },
            },
        ],
        stock,
        foods as never,
    );
    expect(cookable?.cookable).toBe(true);
    expect(cookable?.missingCount).toBe(0);
    expect(cookable?.quick).toBe(false);

    const [partialTime] = recipeFilters(
        [
            {
                recipe: {
                    ...verifiedRecipeBase,
                    prepMinutes: 10,
                    cookMinutes: null,
                },
                ingredients: [flour],
                macrosPerPortion: emptyMacros,
            },
        ],
        stock,
        foods as never,
    );
    expect(partialTime?.quick).toBe(false);
    expect(cookable?.quick).toBe(false);
    expect(cookable?.highProtein).toBe(true);
});

describe("deleteRecipe notifications", () => {
    const CAROL = "carol";

    /** A household of three, each recipient's `recipe_changes` preference as given. */
    async function household(recipientsOn: string[]) {
        const notifications = createMemoryNotificationsStore();
        for (const userId of recipientsOn) {
            await notifications.upsertPref({
                householdId: HH,
                userId,
                kind: "recipe_changes",
                enabled: true,
                updatedAt: "2026-11-22T10:00:00.000Z",
            });
        }
        const deps = {
            store: notifications,
            listMembers: async () => [
                { userId: ALICE, role: "owner" as const },
                { userId: BOB, role: "member" as const },
                { userId: CAROL, role: "member" as const },
            ],
            log: () => {},
        };
        return { notifications, deps };
    }

    async function soup(store: ReturnType<typeof createMemoryRecipesStore>) {
        return createRecipe(store, {
            householdId: HH,
            creatorId: BOB,
            name: "Beef chili",
            yieldPortions: 4,
        });
    }

    test("removing a recipe tells the others who have it on, never the person who removed it", async () => {
        const { notifications, deps } = await household([ALICE, BOB]);
        const store = createMemoryRecipesStore();
        const recipe = await soup(store);
        const deleted = await deleteRecipe(
            store,
            HH,
            recipe.id,
            { userId: ALICE, isOwner: true },
            { notify: notifierFor(deps, HH, ALICE) },
        );
        expect(deleted).toBe(true);
        const rows = await notifications.listForHousehold(HH);
        // Alice has the kind on too, but she is the one who acted; Carol has
        // not turned it on.
        expect(rows.map((r) => r.recipientUserId)).toEqual([BOB]);
        expect(rows[0]).toMatchObject({
            kind: "recipe_changes",
            actorUserId: ALICE,
            subjectKind: "recipe",
            subjectId: recipe.id,
            payload: { recipeName: "Beef chili" },
        });
    });

    test("the payload carries the recipe's name as it stood when it was removed", async () => {
        const { notifications, deps } = await household([BOB]);
        const store = createMemoryRecipesStore();
        const recipe = await soup(store);
        await updateRecipe(store, HH, recipe.id, { name: "Chili" });
        await deleteRecipe(
            store,
            HH,
            recipe.id,
            { userId: ALICE, isOwner: true },
            { notify: notifierFor(deps, HH, ALICE) },
        );
        const [row] = await notifications.listForHousehold(HH);
        expect(row?.payload).toEqual({ recipeName: "Chili" });
    });

    test("members who have the kind off get nothing", async () => {
        const { notifications, deps } = await household([]);
        const store = createMemoryRecipesStore();
        const recipe = await soup(store);
        await deleteRecipe(
            store,
            HH,
            recipe.id,
            { userId: ALICE, isOwner: true },
            { notify: notifierFor(deps, HH, ALICE) },
        );
        expect(await notifications.listForHousehold(HH)).toEqual([]);
    });

    test("a delete that is refused, finds no recipe or fails writes nothing", async () => {
        const { notifications, deps } = await household([ALICE, BOB]);
        const store = createMemoryRecipesStore();
        const recipe = await soup(store);
        const notify = notifierFor(deps, HH, CAROL);
        await expect(
            deleteRecipe(
                store,
                HH,
                recipe.id,
                { userId: CAROL, isOwner: false },
                { notify },
            ),
        ).rejects.toBeInstanceOf(RecipeForbiddenError);
        expect(
            await deleteRecipe(
                store,
                HH,
                "no-such-recipe",
                { userId: ALICE, isOwner: true },
                { notify },
            ),
        ).toBe(false);
        const failing = {
            ...store,
            deleteRecipe: async () => {
                throw new Error("database is down");
            },
        };
        await expect(
            deleteRecipe(
                failing,
                HH,
                recipe.id,
                { userId: ALICE, isOwner: true },
                { notify },
            ),
        ).rejects.toThrow("database is down");
        expect(await notifications.listForHousehold(HH)).toEqual([]);
    });

    test("a delete with no notify dep is the delete it always was", async () => {
        const store = createMemoryRecipesStore();
        const recipe = await soup(store);
        expect(
            await deleteRecipe(store, HH, recipe.id, {
                userId: BOB,
                isOwner: false,
            }),
        ).toBe(true);
    });
});

test("addRecipeToGrocery totals each member's version at their portion count", async () => {
    const recipes = createMemoryRecipesStore();
    const grocery = createMemoryGroceryStore();
    const settings = createMemorySettingsStore();
    const foods = createMemoryFoodsStore();
    const variants = createMemoryVariantsStore();
    const recipe = await createRecipe(recipes, {
        householdId: HH,
        creatorId: ALICE,
        name: "Mac",
        yieldPortions: 4,
    });
    const pasta = await addRecipeManualIngredient(recipes, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Pasta",
        amount: 400,
        unit: "g",
    });
    const cheese = await addRecipeManualIngredient(recipes, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Cheese",
        amount: 200,
        unit: "g",
    });
    const store = await createGroceryStore(settings, HH, "Shop");
    await setRecipeVariant(recipes, foods, variants, {
        householdId: HH,
        recipeId: recipe.id,
        userId: ALICE,
        action: "remove",
        ingredientId: cheese.id,
    });
    await setRecipeVariant(recipes, foods, variants, {
        householdId: HH,
        recipeId: recipe.id,
        userId: BOB,
        action: "amount",
        ingredientId: pasta.id,
        amount: 800,
        unit: "g",
    });
    const result = await addRecipeToGrocery({
        recipes,
        grocery,
        settings,
        foods,
        fridgeItems: [],
        householdId: HH,
        recipeId: recipe.id,
        storeId: store.id,
        portionCounts: [1, 2],
        members: [
            { userId: ALICE, portions: 1 },
            { userId: BOB, portions: 2 },
        ],
        variants,
    });
    expect(result.totalPortions).toBe(3);
    const amounts = Object.fromEntries(
        result.added.map((line) => [line.displayName, line.quantity]),
    );
    // Alice 1/4 x 400 + Bob 2/4 x 800; cheese only for Bob, 2/4 x 200.
    expect(amounts).toEqual({
        Pasta: { amount: 500, unit: "g" },
        Cheese: { amount: 100, unit: "g" },
    });
});

test("addRecipeToGrocery without members shops the base even when versions exist", async () => {
    const recipes = createMemoryRecipesStore();
    const grocery = createMemoryGroceryStore();
    const settings = createMemorySettingsStore();
    const foods = createMemoryFoodsStore();
    const variants = createMemoryVariantsStore();
    const recipe = await createRecipe(recipes, {
        householdId: HH,
        creatorId: ALICE,
        name: "Mac",
        yieldPortions: 4,
    });
    const cheese = await addRecipeManualIngredient(recipes, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Cheese",
        amount: 200,
        unit: "g",
    });
    const store = await createGroceryStore(settings, HH, "Shop");
    await setRecipeVariant(recipes, foods, variants, {
        householdId: HH,
        recipeId: recipe.id,
        userId: ALICE,
        action: "remove",
        ingredientId: cheese.id,
    });
    const result = await addRecipeToGrocery({
        recipes,
        grocery,
        settings,
        foods,
        fridgeItems: [],
        householdId: HH,
        recipeId: recipe.id,
        storeId: store.id,
        portionCounts: [],
        totalPortions: 2,
        variants,
    });
    expect(result.added.map((line) => line.quantity)).toEqual([
        { amount: 100, unit: "g" },
    ]);
});

test("getRecipeView shows the member's own version, and the base to anyone without one", async () => {
    const recipes = createMemoryRecipesStore();
    const foods = createMemoryFoodsStore();
    const variants = createMemoryVariantsStore();
    const recipe = await createRecipe(recipes, {
        householdId: HH,
        creatorId: ALICE,
        name: "Mac",
        yieldPortions: 4,
    });
    const pasta = await addRecipeManualIngredient(recipes, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Pasta",
        amount: 400,
        unit: "g",
    });
    const cheese = await addRecipeManualIngredient(recipes, foods, {
        householdId: HH,
        recipeId: recipe.id,
        name: "Cheese",
        amount: 200,
        unit: "g",
    });
    await setPersonPortion(recipes, {
        householdId: HH,
        recipeId: recipe.id,
        userId: ALICE,
        portionCount: 2,
    });
    await setRecipeVariant(recipes, foods, variants, {
        householdId: HH,
        recipeId: recipe.id,
        userId: ALICE,
        action: "amount",
        ingredientId: pasta.id,
        amount: 800,
        unit: "g",
    });
    await setRecipeVariant(recipes, foods, variants, {
        householdId: HH,
        recipeId: recipe.id,
        userId: ALICE,
        action: "remove",
        ingredientId: cheese.id,
    });
    const alice = await getRecipeView(recipes, HH, recipe.id, ALICE, variants);
    expect(alice.ingredients.map((row) => row.displayName)).toEqual(["Pasta"]);
    expect(alice.ingredients[0]).toMatchObject({
        perPortionAmount: 200,
        personAmount: 400,
        change: "amount",
    });
    expect(alice.variant).toMatchObject({ overrideCount: 2 });
    expect(alice.variant?.removed.map((row) => row.displayName)).toEqual([
        "Cheese",
    ]);
    const bob = await getRecipeView(recipes, HH, recipe.id, BOB, variants);
    expect(bob.ingredients.map((row) => row.displayName)).toEqual([
        "Pasta",
        "Cheese",
    ]);
    expect(bob.ingredients[0]?.personAmount).toBe(100);
    expect(bob.variant).toBeNull();
    const base = await getRecipeView(recipes, HH, recipe.id, ALICE);
    expect(base.ingredients).toHaveLength(2);
    expect(base.variant).toBeNull();
});

describe("drafts", () => {
    async function importDraft(
        recipes: ReturnType<typeof createMemoryRecipesStore>,
        foods: ReturnType<typeof createMemoryFoodsStore>,
        name = "Imported soup",
    ) {
        return (
            await importRecipeFromText(
                recipes,
                foods,
                {
                    householdId: HH,
                    creatorId: ALICE,
                    text: "pasted",
                    instructions: "1. Simmer",
                    name,
                    ingredients: [{ name: "Leek", amount: 1, unit: "g" }],
                },
                { lookup: async () => null },
            )
        ).recipe;
    }

    test("a draft is in no list but its own; getRecipe still finds it", async () => {
        const recipes = createMemoryRecipesStore();
        const foods = createMemoryFoodsStore();
        const saved = await createRecipe(recipes, {
            householdId: HH,
            creatorId: ALICE,
            name: "Hand-made",
            yieldPortions: 1,
        });
        expect(saved.draftExpiresAt).toBeNull();
        const draft = await importDraft(recipes, foods);
        expect(draft.verification).toBe("unverified");
        expect((await listRecipes(recipes, HH)).map((r) => r.id)).toEqual([
            saved.id,
        ]);
        expect((await recipes.listDraftRecipes(HH)).map((r) => r.id)).toEqual([
            draft.id,
        ]);
        expect((await recipes.getRecipe(HH, draft.id))?.id).toBe(draft.id);
        const filtered = (filter: Parameters<typeof listRecipesFiltered>[4]) =>
            listRecipesFiltered(recipes, HH, new Map(), [], filter).then(
                (rows) => rows.map((r) => r.id),
            );
        expect(await filtered({})).toEqual([saved.id]);
        expect(await filtered({ query: "soup" })).toEqual([]);
        expect(await filtered({ filters: ["quick"] })).not.toContain(draft.id);
        expect(await filtered({ verification: "unverified" })).toEqual([
            draft.id,
        ]);
        expect(await filtered({ verification: "verified" })).toEqual([
            saved.id,
        ]);
    });

    test("Save refuses a failing check with what is left, and passes it once fixed", async () => {
        const recipes = createMemoryRecipesStore();
        const foods = createMemoryFoodsStore();
        const draft = await importDraft(recipes, foods);
        await updateRecipe(recipes, HH, draft.id, { instructions: "" });
        const refused = await saveRecipeDraft(recipes, HH, draft.id);
        expect(refused.saved).toBe(false);
        expect(refused.problems.map((p) => p.message)).toEqual([
            "Add the steps.",
        ]);
        expect((await recipes.getRecipe(HH, draft.id))?.verification).toBe(
            "unverified",
        );
        await updateRecipe(recipes, HH, draft.id, {
            instructions: "1. Simmer",
        });
        expect((await saveRecipeDraft(recipes, HH, draft.id)).saved).toBe(true);
        expect((await listRecipes(recipes, HH)).map((r) => r.id)).toEqual([
            draft.id,
        ]);
        expect(await recipes.listDraftRecipes(HH)).toEqual([]);
    });

    test("an edit that would break a saved recipe is refused on every base edit path", async () => {
        const recipes = createMemoryRecipesStore();
        const foods = createMemoryFoodsStore();
        const draft = await importDraft(recipes, foods, "Saved soup");
        await saveRecipeDraft(recipes, HH, draft.id);
        const [leek] = await recipes.listIngredients(HH, draft.id);
        const onion = await findOrCreateManualFood(foods, HH, "food", "Onion");
        const refused = async (edit: Promise<unknown>) => {
            const err = await edit.catch((e: unknown) => e);
            expect(err).toBeInstanceOf(RecipeEditBreaksCheckError);
            return err as RecipeEditBreaksCheckError;
        };
        // Clearing the steps.
        const steps = await refused(
            updateRecipe(recipes, HH, draft.id, { instructions: "" }),
        );
        expect(steps.problems.map((p) => p.code)).toEqual(["no_instructions"]);
        expect(steps.message).toContain("Add the steps.");
        // An amount taken away with a note that is not "to taste".
        await refused(
            updateRecipeIngredient(recipes, HH, draft.id, leek!.id, {
                amount: null,
                note: "sliced",
            }),
        );
        // A new line with no amount.
        await refused(
            addRecipeIngredientById(recipes, foods, {
                householdId: HH,
                recipeId: draft.id,
                foodId: onion.id,
                amount: null,
                note: "chopped",
            }),
        );
        // Taking out the last ingredient.
        await refused(removeRecipeIngredient(recipes, HH, draft.id, leek!.id));
        // Nothing was written.
        const after = await recipes.getRecipe(HH, draft.id);
        expect(after?.instructions).toBe("1. Simmer");
        expect(after?.verification).toBe("verified");
        expect(await recipes.listIngredients(HH, draft.id)).toEqual([leek!]);
        // An edit that adds no problem goes through.
        await swapRecipeIngredientFood(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek!.id,
            foodId: onion.id,
            amount: 2,
            unit: "g",
        });
        expect(
            (await recipes.listIngredients(HH, draft.id))[0]?.displayName,
        ).toBe("Onion");
    });

    test("problems a saved recipe already has never block other edits", async () => {
        const recipes = createMemoryRecipesStore();
        // Hand-made with no steps and no ingredients: two problems already.
        const recipe = await createRecipe(recipes, {
            householdId: HH,
            creatorId: ALICE,
            name: "Sketch",
            yieldPortions: 1,
        });
        const renamed = await updateRecipe(recipes, HH, recipe.id, {
            name: "Sketch 2",
        });
        expect(renamed.name).toBe("Sketch 2");
    });

    test("a draft is never refused: an edit records its problems instead", async () => {
        const recipes = createMemoryRecipesStore();
        const foods = createMemoryFoodsStore();
        const draft = await importDraft(recipes, foods);
        await updateRecipe(recipes, HH, draft.id, { instructions: "" });
        expect(
            (await recipes.getImport(HH, draft.id))?.problems.map(
                (p) => p.code,
            ),
        ).toEqual(["no_instructions"]);
    });
});

describe("editing a recipe's lines from the app", () => {
    async function draftWithLeek(unresolved: string[] = []) {
        const recipes = createMemoryRecipesStore();
        const foods = createMemoryFoodsStore();
        const draft = (
            await importRecipeFromText(
                recipes,
                foods,
                {
                    householdId: HH,
                    creatorId: ALICE,
                    text: "pasted",
                    instructions: "1. Simmer",
                    name: "Soup",
                    ingredients: [{ name: "Leek", amount: 1, unit: "g" }],
                },
                { lookup: async () => null },
            )
        ).recipe;
        const importRow = (await recipes.getImport(HH, draft.id))!;
        await recipes.upsertImport({
            ...importRow,
            unresolvedLines: unresolved,
        });
        const [leek] = await recipes.listIngredients(HH, draft.id);
        return { recipes, foods, draft, leek: leek! };
    }

    test("an amount, unit and note change on a draft, and an amount of none is to taste", async () => {
        const { recipes, foods, draft, leek } = await draftWithLeek();
        const edited = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            amount: 3,
            unit: "oz",
            note: "sliced",
        });
        expect(edited.quantity).toEqual({ amount: 3, unit: "oz" });
        expect(edited.note).toBe("sliced");
        const taste = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            amount: null,
            unit: "oz",
            note: null,
        });
        expect(taste.quantity).toBeNull();
        expect(taste.note).toBe("to taste");
    });

    test("naming another food moves the line to it with the new amount; the line's own name changes only the amounts", async () => {
        const { recipes, foods, draft, leek } = await draftWithLeek();
        const same = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            amount: 2,
            unit: "g",
            food: { name: "leek" },
        });
        expect(same.foodId).toBe(leek.foodId);
        const onion = await findOrCreateManualFood(foods, HH, "food", "Onion");
        const byId = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            amount: 4,
            unit: "g",
            note: "diced",
            food: { foodId: onion.id },
        });
        expect(byId).toMatchObject({
            foodId: onion.id,
            displayName: "Onion",
            quantity: { amount: 4, unit: "g" },
            note: "diced",
        });
        const byName = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            amount: 1,
            unit: "g",
            note: null,
            food: { name: "Shallot" },
        });
        expect(byName.displayName).toBe("Shallot");
        expect(byName.foodId).not.toBe(onion.id);
        expect(await recipes.listIngredients(HH, draft.id)).toHaveLength(1);
    });

    test("a new name that looks like a food in the catalog asks which one, and writes nothing", async () => {
        const { recipes, foods, draft, leek } = await draftWithLeek();
        await findOrCreateManualFood(foods, HH, "food", "Red onion");
        const asked = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            amount: 1,
            unit: "g",
            food: { name: "Onion", onSimilar: "ask" },
        }).catch((e: unknown) => e);
        expect(asked).toBeInstanceOf(SimilarFoodsError);
        expect(await recipes.listIngredients(HH, draft.id)).toEqual([leek]);
    });

    test("a saved recipe refuses an edit that would break it and keeps the line as it was", async () => {
        const { recipes, foods, draft, leek } = await draftWithLeek();
        await saveRecipeDraft(recipes, HH, draft.id);
        const err = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            amount: null,
            unit: "g",
            note: "sliced",
        }).catch((e: unknown) => e);
        expect(err).toBeInstanceOf(RecipeEditBreaksCheckError);
        expect(await recipes.listIngredients(HH, draft.id)).toEqual([leek]);
    });

    test("toTasteNote keeps the person's words and adds to taste unless the note already says it is not measured", () => {
        expect(toTasteNote(null)).toBe("to taste");
        expect(toTasteNote("  ")).toBe("to taste");
        expect(toTasteNote("finely chopped")).toBe("finely chopped, to taste");
        expect(toTasteNote(" sliced ")).toBe("sliced, to taste");
        expect(toTasteNote("to taste")).toBe("to taste");
        expect(toTasteNote("a pinch, optional")).toBe("a pinch, optional");
    });

    test("measuredNote takes the added to taste back off once the line has an amount", () => {
        expect(measuredNote("to taste")).toBeNull();
        expect(measuredNote(" To taste ")).toBeNull();
        expect(measuredNote("finely chopped, to taste")).toBe("finely chopped");
        expect(measuredNote("sliced")).toBe("sliced");
        expect(measuredNote("")).toBeNull();
        expect(measuredNote(null)).toBeNull();
        // Only a trailing "to taste" is the one the sheet added.
        expect(measuredNote("to taste, then more")).toBe("to taste, then more");
    });

    test("a swap takes the note with it in one write, so a saved recipe checks the note it will have", async () => {
        const { recipes, foods, draft, leek } = await draftWithLeek();
        await saveRecipeDraft(recipes, HH, draft.id);
        const onion = await findOrCreateManualFood(foods, HH, "food", "Onion");
        // The old note alone ("none") would pass; the new one with no amount and
        // no not-measured phrase must not slip through.
        const refused = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            amount: null,
            note: "diced",
            food: { foodId: onion.id },
        }).catch((e: unknown) => e);
        expect(refused).toBeInstanceOf(RecipeEditBreaksCheckError);
        expect(await recipes.listIngredients(HH, draft.id)).toEqual([leek]);
        const taste = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            amount: null,
            note: toTasteNote("diced"),
            food: { foodId: onion.id },
        });
        expect(taste).toMatchObject({
            id: leek.id,
            foodId: onion.id,
            quantity: null,
            note: "diced, to taste",
        });
    });

    test("a swap with no amount given keeps the line's amount and unit; one given replaces them", async () => {
        const { recipes, foods, draft, leek } = await draftWithLeek();
        const onion = await findOrCreateManualFood(foods, HH, "food", "Onion");
        const kept = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            food: { foodId: onion.id },
        });
        expect(kept).toMatchObject({
            foodId: onion.id,
            displayName: "Onion",
            quantity: { amount: 1, unit: "g" },
        });
        const garlic = await findOrCreateManualFood(
            foods,
            HH,
            "food",
            "Garlic",
        );
        const replaced = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            amount: 3,
            unit: "oz",
            food: { foodId: garlic.id },
        });
        expect(replaced).toMatchObject({
            foodId: garlic.id,
            quantity: { amount: 3, unit: "oz" },
        });
        // No food: the same patch as update_recipe_ingredient.
        const patched = await editRecipeIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            ingredientId: leek.id,
            note: "peeled",
        });
        expect(patched).toMatchObject({
            quantity: { amount: 3, unit: "oz" },
            note: "peeled",
        });
    });

    test("an unreadable line becomes an ingredient: it is added, then cleared from the draft's lines", async () => {
        const { recipes, foods, draft } = await draftWithLeek([
            "a pinch of love",
            "something else",
        ]);
        const onion = await findOrCreateManualFood(foods, HH, "food", "Onion");
        const added = await resolveLineAsIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            line: "a pinch of love",
            food: { foodId: onion.id },
            amount: 2,
            unit: "g",
        });
        expect(added).toMatchObject({
            displayName: "Onion",
            quantity: { amount: 2, unit: "g" },
        });
        expect(
            (await recipes.getImport(HH, draft.id))?.unresolvedLines,
        ).toEqual(["something else"]);
        expect(await recipes.listIngredients(HH, draft.id)).toHaveLength(2);
        const byName = await resolveLineAsIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            line: "something else",
            food: { name: "Chives" },
            amount: null,
        });
        expect(byName.displayName).toBe("Chives");
        expect(byName.note).toBe("to taste");
        expect(
            (await recipes.getImport(HH, draft.id))?.unresolvedLines,
        ).toEqual([]);
    });

    test("a line that is no longer unresolved is refused before anything is added", async () => {
        const { recipes, foods, draft } = await draftWithLeek(["only line"]);
        const err = await resolveLineAsIngredient(recipes, foods, {
            householdId: HH,
            recipeId: draft.id,
            line: "another line",
            food: { name: "Chives" },
        }).catch((e: unknown) => e);
        expect(err).toBeInstanceOf(RecipeInputError);
        expect((err as Error).message).toBe("That line is already handled.");
        expect(await recipes.listIngredients(HH, draft.id)).toHaveLength(1);
    });
});
