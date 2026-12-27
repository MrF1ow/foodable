import { now as clockNow } from "./clock.js";
import {
    familyOf,
    foodsByIds,
    FoodsInputError,
    type Food,
    type FoodReads,
} from "./foods.js";
import {
    fromGrams,
    toGrams,
    type FoodQuantityFactors,
} from "./food-quantity.js";
import { type FridgeItem, type FridgeReads } from "./fridge.js";
import {
    canonicalUnitText,
    convertQuantity,
    dimensionOf,
    isQuantityUnit,
    type Quantity,
    type QuantityUnit,
} from "./quantity.js";
import {
    RecipeInputError,
    type Recipe,
    type RecipeIngredient,
    type RecipeReads,
} from "./recipes.js";
import {
    assertRecipeVerified,
    RecipeUnverifiedError,
} from "./recipe-import.js";
import {
    recipeNeeds,
    type MemberPortion,
    type VariantReads,
} from "./recipe-variants.js";

export type StockReason = "purchase" | "cook" | "eat" | "discard" | "adjust";

export type StockMovement = {
    id: string;
    householdId: string;
    foodId: string;
    fridgeItemId: string | null;
    delta: number;
    unit: string;
    reason: StockReason;
    groceryLineId: string | null;
    recipeId: string | null;
    mealId: string | null;
    actorUserId: string | null;
    createdAt: string;
};
export type StockShortfall = {
    foodId: string;
    displayName: string;
    amount: number;
    unit: string;
};
export class StockInputError extends Error {
    readonly code = "stock_input" as const;

    constructor(message: string) {
        super(message);
        this.name = "StockInputError";
    }
}
function roundAmount(amount: number): number {
    return Math.round(amount * 10) / 10;
}
export function convertStockAmount(
    amount: number,
    fromUnit: string,
    toUnit: string,
    food: FoodQuantityFactors | null | undefined,
): number | null {
    if (!Number.isFinite(amount)) return null;
    const from = fromUnit.trim();
    const to = toUnit.trim();
    if (!from || !to) return null;
    if (from === to || from.toLowerCase() === to.toLowerCase()) {
        return roundAmount(amount);
    }
    if (!isQuantityUnit(from) || !isQuantityUnit(to)) return null;
    if (dimensionOf(from) === dimensionOf(to)) {
        return convertQuantity(
            { amount, unit: from } as Quantity,
            to as QuantityUnit,
        ).amount;
    }
    const grams = toGrams({ amount, unit: from }, food);
    if (grams == null) return null;
    return fromGrams(grams, to, food);
}
function mergeQuantityFactors(
    row: FoodQuantityFactors | null | undefined,
    need: FoodQuantityFactors | null | undefined,
): FoodQuantityFactors {
    return {
        gramsPerEach: row?.gramsPerEach ?? need?.gramsPerEach ?? null,
        gramsPerMl: row?.gramsPerMl ?? need?.gramsPerMl ?? null,
        // One serving's numbers on either side leave nothing to convert a
        // piece by, whichever of the two is the row.
        ...(row?.perServing || need?.perServing ? { perServing: true } : {}),
    };
}

function quantityFactorsEqual(
    a: FoodQuantityFactors,
    b: FoodQuantityFactors,
): boolean {
    return (
        (a.gramsPerEach ?? null) === (b.gramsPerEach ?? null) &&
        (a.gramsPerMl ?? null) === (b.gramsPerMl ?? null) &&
        Boolean(a.perServing) === Boolean(b.perServing)
    );
}
export type DecrementLedgerLine = {
    foodId: string;
    delta: number;
    unit: string;
    fridgeItemId: string | null;
};

/**
 * The per-item movement for a decrement, written the way `ledgerMatchesStock`
 * reads it back: the change in the item food's default unit, converted with
 * that food's own factors, so before and after round identically on both
 * sides. Falls back to the item's own unit when that conversion is unknown.
 */
function ledgerLineFor(
    item: FridgeItem,
    food: Food | undefined,
    amountBefore: number,
    amountAfter: number,
): { delta: number; unit: string } {
    const unit = item.quantity.unit;
    if (food) {
        const ledgerUnit = food.defaultUnit || "g";
        const before = convertStockAmount(amountBefore, unit, ledgerUnit, food);
        const after =
            amountAfter === 0
                ? 0
                : convertStockAmount(amountAfter, unit, ledgerUnit, food);
        if (before != null && after != null) {
            return { delta: roundAmount(after - before), unit: ledgerUnit };
        }
    }
    return { delta: roundAmount(amountAfter - amountBefore), unit };
}
function expirySortKey(item: FridgeItem): number {
    if (!item.expiresOn) return Number.POSITIVE_INFINITY;
    const ms = Date.parse(item.expiresOn);
    return Number.isFinite(ms) ? ms : Number.POSITIVE_INFINITY;
}

export type FamilyFoodRow = Pick<Food, "id" | "genericFoodId">;

/** Same family match {@link planDecrement} uses when choosing fridge rows to deduct. */
export function fridgeItemMatchesFood(
    itemFoodId: string | null | undefined,
    needFoodId: string,
    familyFoodMap: ReadonlyMap<string, FamilyFoodRow>,
): boolean {
    if (!itemFoodId) return false;
    const needRow = familyFoodMap.get(needFoodId);
    const needFamily = needRow ? familyOf(needRow) : needFoodId;
    const row = familyFoodMap.get(itemFoodId);
    if (!row) return itemFoodId === needFoodId;
    return familyOf(row) === needFamily;
}
/** One fridge item a decrement draws from, with what it holds before and after. */
export type DecrementStep = {
    item: FridgeItem;
    /** Amounts in the item's own unit; `amountAfter` is 0 when the item goes. */
    amountBefore: number;
    amountAfter: number;
    remove: boolean;
    /**
     * False when rounding the leftover back into the item's unit landed on the
     * amount it already had: nothing left the shelf, so nothing counts as taken.
     */
    counted: boolean;
    /** The ledger line this step writes; null when it writes none. */
    ledger: DecrementLedgerLine | null;
};

/** Where a decrement draws from. Pure: nothing is written to build it. */
export type DecrementPlan = {
    steps: DecrementStep[];
    applied: number;
    unit: string;
    shortfall: number;
    /** An item held stock but its unit has no known conversion to the need's. */
    skippedForUnits: boolean;
    /** Id of the item left behind by the last step, null when it was removed. */
    lastItemId: string | null;
    useSingleMovementForm: boolean;
};

/**
 * Decide which items a negative movement draws from, oldest expiry first and
 * never below zero. Reads only what it is handed, so a caller can plan against
 * a snapshot (or a copy it keeps updating) without touching the fridge.
 */
export function planDecrement(
    items: readonly FridgeItem[],
    familyFoodMap: ReadonlyMap<string, Food>,
    needFood: Food,
    effectiveNeed: FoodQuantityFactors,
    input: {
        foodId: string;
        delta: number;
        unit: string;
        fridgeItemId?: string | null;
    },
): DecrementPlan {
    const need = roundAmount(Math.abs(input.delta));
    if (!(need > 0)) {
        throw new StockInputError("Enter an amount greater than zero.");
    }
    const unit = canonicalUnitText(input.unit);
    const rawNeedFactors: FoodQuantityFactors = {
        gramsPerEach: needFood.gramsPerEach ?? null,
        gramsPerMl: needFood.gramsPerMl ?? null,
        ...(needFood.perServing ? { perServing: true } : {}),
    };
    let useSingleMovementForm = true;
    const pool = (
        input.fridgeItemId
            ? items.filter((item) => item.id === input.fridgeItemId)
            : items.filter((item) =>
                  fridgeItemMatchesFood(
                      item.foodId,
                      input.foodId,
                      familyFoodMap,
                  ),
              )
    ).slice();
    if (input.fridgeItemId) {
        const target = pool[0];
        if (!target) throw new StockInputError("Unknown fridge item.");
        if (target.foodId !== input.foodId) {
            throw new StockInputError("That item is a different food.");
        }
    }
    pool.sort((a, b) => {
        const byExpiry = expirySortKey(a) - expirySortKey(b);
        if (byExpiry !== 0) return byExpiry;
        return a.id.localeCompare(b.id);
    });

    let remaining = need;
    let lastItemId: string | null = null;
    let skippedForUnits = false;
    const steps: DecrementStep[] = [];
    for (const item of pool) {
        if (remaining <= 0) break;
        const rowFood = item.foodId
            ? familyFoodMap.get(item.foodId)
            : undefined;
        const factors = mergeQuantityFactors(rowFood, effectiveNeed);
        if (item.foodId !== input.foodId) {
            useSingleMovementForm = false;
        }
        if (!quantityFactorsEqual(factors, rawNeedFactors)) {
            useSingleMovementForm = false;
        }
        const haveInNeed = convertStockAmount(
            item.quantity.amount,
            item.quantity.unit,
            unit,
            factors,
        );
        if (haveInNeed == null) skippedForUnits = true;
        if (haveInNeed == null || haveInNeed <= 0) continue;
        const take = Math.min(haveInNeed, remaining);
        const leaveInNeed = roundAmount(haveInNeed - take);
        const amountBefore = item.quantity.amount;
        let amountAfter = 0;
        let remove = true;
        if (leaveInNeed > 0) {
            const leaveInItem = convertStockAmount(
                leaveInNeed,
                unit,
                item.quantity.unit,
                factors,
            );
            if (leaveInItem != null && leaveInItem > 0) {
                amountAfter = leaveInItem;
                remove = false;
            }
        }
        lastItemId = remove ? null : item.id;
        const counted = remove || amountAfter !== amountBefore;
        let ledger: DecrementLedgerLine | null = null;
        if (counted && item.foodId) {
            const line = ledgerLineFor(
                item,
                rowFood,
                amountBefore,
                amountAfter,
            );
            if (line.delta !== 0) {
                ledger = {
                    ...line,
                    foodId: item.foodId,
                    fridgeItemId: remove ? null : item.id,
                };
            }
        }
        steps.push({
            item,
            amountBefore,
            amountAfter,
            remove,
            counted,
            ledger,
        });
        if (counted) remaining = roundAmount(remaining - take);
    }
    return {
        steps,
        applied: roundAmount(need - Math.max(remaining, 0)),
        unit,
        shortfall: remaining > 0 ? remaining : 0,
        skippedForUnits,
        lastItemId,
        useSingleMovementForm,
    };
}

/** The ledger rows a decrement plan writes, in order: one per touched item,
 * or a single row in the food's own terms when every item matched it exactly. */
export type PlannedMovement = {
    foodId: string;
    fridgeItemId: string | null;
    delta: number;
    unit: string;
};

export function plannedDecrementMovements(
    plan: DecrementPlan,
    food: Pick<Food, "id">,
    fridgeItemId: string | null | undefined,
): PlannedMovement[] {
    if (plan.applied === 0) {
        return [
            {
                foodId: food.id,
                fridgeItemId: fridgeItemId ?? null,
                delta: 0,
                unit: plan.unit,
            },
        ];
    }
    if (plan.useSingleMovementForm) {
        return [
            {
                foodId: food.id,
                fridgeItemId: plan.lastItemId,
                delta: -plan.applied,
                unit: plan.unit,
            },
        ];
    }
    return plan.steps.flatMap((step) =>
        step.ledger
            ? [
                  {
                      foodId: step.ledger.foodId,
                      fridgeItemId: step.ledger.fridgeItemId,
                      delta: step.ledger.delta,
                      unit: step.ledger.unit,
                  },
              ]
            : [],
    );
}
export type ExpiryLevel = "expired" | "high" | "medium" | "low";

/** UTC calendar date; production expiry/notice "today" uses `householdToday` / `householdTodayAt`. */
export function utcTodayFromDate(now = clockNow()): string {
    return new Date(
        Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate()),
    )
        .toISOString()
        .slice(0, 10);
}

function utcDayIndex(isoDate: string): number {
    const [y, m, d] = isoDate.split("-").map(Number);
    return Date.UTC(y!, m! - 1, d!) / 86_400_000;
}

/** Days from `today` until `expiresOn` (0 = expires today). */
export function daysUntilExpiry(today: string, expiresOn: string): number {
    return utcDayIndex(expiresOn) - utcDayIndex(today);
}

export function expiryLevel(
    expiresOn: string | null | undefined,
    today: string,
): ExpiryLevel | null {
    if (!expiresOn) return null;
    const days = daysUntilExpiry(today, expiresOn);
    if (days < 0) return "expired";
    if (days <= 1) return "high";
    if (days <= 3) return "medium";
    if (days <= 7) return "low";
    return null;
}

export function listExpiring(
    items: readonly FridgeItem[],
    today: string,
    days = 3,
): FridgeItem[] {
    const [y, m, d] = today.split("-").map(Number);
    const latest = new Date(Date.UTC(y!, m! - 1, d! + days))
        .toISOString()
        .slice(0, 10);
    return items
        .filter((item) => item.expiresOn && item.expiresOn <= latest)
        .slice()
        .sort((a, b) => {
            const byDate = (a.expiresOn ?? "").localeCompare(b.expiresOn ?? "");
            if (byDate !== 0) return byDate;
            return a.displayName.localeCompare(b.displayName);
        });
}
export function ledgerMatchesStock(
    items: readonly FridgeItem[],
    movements: readonly StockMovement[],
    food: Food,
): boolean {
    const itemTotal = ledgerTotalInUnit(
        items
            .filter((item) => item.foodId === food.id)
            .map((item) => ({
                amount: item.quantity.amount,
                unit: item.quantity.unit,
            })),
        food,
    );
    const ledgerTotal = ledgerTotalInUnit(
        movements
            .filter((row) => row.foodId === food.id)
            .map((row) => ({ amount: row.delta, unit: row.unit })),
        food,
    );
    return roundAmount(itemTotal) === roundAmount(ledgerTotal);
}

/**
 * Sums amounts per unit first, then converts each sum once to the food's
 * ledger unit. Converting row by row rounds each row, so two 15 ml rows on a
 * gram food read 15.5 + 15.5 on one side and 30.9 on the other once a density
 * is known (for example after a merge fills `gramsPerMl`).
 */
function ledgerTotalInUnit(
    rows: readonly { amount: number; unit: string }[],
    food: Food,
): number {
    const byUnit = new Map<string, { unit: string; amount: number }>();
    for (const row of rows) {
        const key = row.unit.trim().toLowerCase();
        const group = byUnit.get(key);
        if (group) group.amount += row.amount;
        else byUnit.set(key, { unit: row.unit, amount: row.amount });
    }
    let total = 0;
    for (const group of byUnit.values()) {
        const converted = convertStockAmount(
            group.amount,
            group.unit,
            food.defaultUnit || "g",
            food,
        );
        if (converted != null) total += converted;
    }
    return total;
}
export type CookRecipeResult = {
    totalPortions: number;
    shortfalls: StockShortfall[];
    unmeasured: { foodId: string | null; displayName: string }[];
    /** Set when `submitKey` named a cook that already ran: nothing was taken. */
    alreadyCooked?: true;
};
/** What one ingredient asks of the fridge when a recipe is cooked. */
export type CookStep =
    | { kind: "unlinked"; shortfall: StockShortfall }
    | {
          kind: "draw";
          displayName: string;
          foodId: string;
          need: number;
          unit: string;
      };

/**
 * Turn a recipe's ingredients into what cooking it asks of the fridge, scaled
 * to `totalPortions`. The one place that decides which ingredients draw stock,
 * which are unmeasured and which have no food to draw from, so the real cook
 * and its preview cannot disagree about them.
 */
export function planCookSteps(
    ingredients: readonly Pick<
        RecipeIngredient,
        "displayName" | "foodId" | "quantity"
    >[],
    yieldPortions: number,
    totalPortions: number,
    deductStock = true,
): { steps: CookStep[]; unmeasured: CookRecipeResult["unmeasured"] } {
    const steps: CookStep[] = [];
    const unmeasured: CookRecipeResult["unmeasured"] = [];
    const scale = totalPortions / yieldPortions;
    for (const ingredient of ingredients) {
        if (ingredient.quantity == null) {
            unmeasured.push({
                foodId: ingredient.foodId,
                displayName: ingredient.displayName,
            });
            continue;
        }
        if (!deductStock) continue;
        const need = roundAmount(ingredient.quantity.amount * scale);
        if (!ingredient.foodId) {
            steps.push({
                kind: "unlinked",
                shortfall: {
                    foodId: "",
                    displayName: ingredient.displayName,
                    amount: need,
                    unit: ingredient.quantity.unit,
                },
            });
            continue;
        }
        if (!(need > 0)) continue;
        steps.push({
            kind: "draw",
            displayName: ingredient.displayName,
            foodId: ingredient.foodId,
            need,
            unit: ingredient.quantity.unit,
        });
    }
    return { steps, unmeasured };
}

/**
 * Who a cook is for, when it is for people with their own versions of the
 * recipe: each member's portions use that member's version, and the rest of
 * `totalPortions` is the base. Without members (or without the store that
 * holds versions) the base recipe is cooked, as it always was.
 */
export type CookVersions = {
    /** The members whose portions are cooked, with how many each. */
    memberPortions?: readonly MemberPortion[];
    variants?: VariantReads;
};

/** What a cook draws from, and the yield it scales by. */
async function cookBasis(
    input: CookVersions & {
        householdId: string;
        totalPortions: number;
    },
    recipe: Recipe,
    ingredients: RecipeIngredient[],
    foods: FoodReads,
): Promise<{
    ingredients: readonly Pick<
        RecipeIngredient,
        "displayName" | "foodId" | "quantity"
    >[];
    yieldPortions: number;
}> {
    const members = input.memberPortions ?? [];
    const overrides =
        input.variants && members.length > 0
            ? await input.variants.listOverrides(input.householdId, recipe.id)
            : [];
    // Always totalled through recipeNeeds, with versions or without: the
    // lines already hold the total each person's version needs, so the scale
    // is one (yield and total are the same number), and an ingredient the
    // recipe lists twice is one need.
    return {
        ingredients: recipeNeeds({
            ingredients,
            yieldPortions: recipe.yieldPortions,
            overrides,
            members,
            totalPortions: input.totalPortions,
            recipeId: recipe.id,
            foodsById: new Map(
                (await foods.listFoods(input.householdId)).map((food) => [
                    food.id,
                    food,
                ]),
            ),
        }),
        yieldPortions: input.totalPortions,
    };
}

async function loadCookableRecipe(
    recipes: RecipeReads,
    foods: FoodReads,
    input: CookVersions & {
        householdId: string;
        recipeId: string;
        totalPortions: number;
    },
): Promise<{
    recipe: Recipe;
    ingredients: readonly Pick<
        RecipeIngredient,
        "displayName" | "foodId" | "quantity"
    >[];
    yieldPortions: number;
}> {
    const recipe = await recipes.getRecipe(input.householdId, input.recipeId);
    if (!recipe) throw new StockInputError("Unknown recipe.");
    if (recipe.verification === "unverified") {
        await assertRecipeVerified(recipes, input.householdId, input.recipeId);
    }
    if (!Number.isFinite(input.totalPortions) || input.totalPortions <= 0) {
        throw new StockInputError("Enter portions greater than zero.");
    }
    const base = await recipes.listIngredients(input.householdId, recipe.id);
    return { recipe, ...(await cookBasis(input, recipe, base, foods)) };
}
/** The fridge and food data a cook preview plans against. */
export type CookStock = {
    items: readonly FridgeItem[];
    /** Every food an item or an ingredient names, by id. */
    foods: ReadonlyMap<string, Food>;
    /** Quantity factors with a usual product's overrides applied, by food id. */
    effective: ReadonlyMap<string, FoodQuantityFactors>;
};

export type CookPreviewLine = {
    /** The food of the fridge item the amount leaves. */
    foodId: string;
    displayName: string;
    fromItemId: string;
    unit: string;
    before: number;
    /** 0 when the item is used up. */
    after: number;
};

export type CookPreviewShortfall = StockShortfall & {
    /** Some stock of this food could not be counted: its unit has no known
     * conversion to the recipe's, so the real shortfall may be smaller. */
    unknownFactor: boolean;
};

export type CookPreview = {
    totalPortions: number;
    lines: CookPreviewLine[];
    /** The ledger rows a real cook records, in order. */
    movements: PlannedMovement[];
    shortfalls: CookPreviewShortfall[];
    unmeasured: CookRecipeResult["unmeasured"];
};

/**
 * Dry run of {@link cookRecipe}: what leaves the fridge for `servings` portions,
 * item by item, without writing. Plans each ingredient with the same
 * {@link planCookSteps} and {@link planDecrement} the real cook runs, against a
 * copy of the stock that earlier ingredients have already drawn down. Plain
 * data in and out, so a widget can render it as is.
 */
export function cookPreview(
    recipe: {
        yieldPortions: number;
        ingredients: readonly Pick<
            RecipeIngredient,
            "displayName" | "foodId" | "quantity"
        >[];
    },
    servings: number,
    stock: CookStock,
): CookPreview {
    if (!Number.isFinite(servings) || servings <= 0) {
        throw new StockInputError("Enter portions greater than zero.");
    }
    const { steps, unmeasured } = planCookSteps(
        recipe.ingredients,
        recipe.yieldPortions,
        servings,
    );
    let items = stock.items.slice();
    const lines: CookPreviewLine[] = [];
    const movements: PlannedMovement[] = [];
    const shortfalls: CookPreviewShortfall[] = [];
    for (const step of steps) {
        if (step.kind === "unlinked") {
            shortfalls.push({ ...step.shortfall, unknownFactor: false });
            continue;
        }
        const food = stock.foods.get(step.foodId);
        if (!food || food.archivedAt) {
            throw new StockInputError("Unknown food.");
        }
        const plan = planDecrement(
            items,
            stock.foods,
            food,
            stock.effective.get(step.foodId) ?? food,
            { foodId: step.foodId, delta: -step.need, unit: step.unit },
        );
        movements.push(...plannedDecrementMovements(plan, food, null));
        const byId = new Map(plan.steps.map((entry) => [entry.item.id, entry]));
        for (const entry of plan.steps) {
            if (!entry.counted) continue;
            lines.push({
                foodId: entry.item.foodId ?? step.foodId,
                displayName: entry.item.displayName,
                fromItemId: entry.item.id,
                unit: entry.item.quantity.unit,
                before: entry.amountBefore,
                after: entry.amountAfter,
            });
        }
        items = items.flatMap((item) => {
            const entry = byId.get(item.id);
            if (!entry) return [item];
            if (entry.remove) return [];
            return [
                {
                    ...item,
                    quantity: {
                        amount: entry.amountAfter,
                        unit: item.quantity.unit,
                    },
                },
            ];
        });
        if (plan.shortfall > 0) {
            shortfalls.push({
                foodId: food.id,
                displayName: food.name,
                amount: plan.shortfall,
                unit: plan.unit,
                unknownFactor: plan.skippedForUnits,
            });
        }
    }
    return {
        totalPortions: servings,
        lines,
        movements,
        shortfalls,
        unmeasured,
    };
}

/**
 * True for the domain errors that mean a recipe cannot be previewed or cooked
 * as it stands (a bad quantity, an unverified or unlinked ingredient, a
 * missing or archived food). Callers show those as "no preview"; anything
 * else is a real failure and must keep propagating.
 */
export function isCookPreviewUnavailable(err: unknown): err is Error {
    return (
        err instanceof StockInputError ||
        err instanceof RecipeInputError ||
        err instanceof RecipeUnverifiedError ||
        err instanceof FoodsInputError
    );
}

/**
 * Load what {@link cookPreview} needs for a stored recipe and run it.
 * `effective` is what the api sent for each food: the quantity factors it
 * reads through its usual product.
 */
export async function previewCookRecipe(
    recipes: RecipeReads,
    fridge: FridgeReads,
    foods: FoodReads,
    effective: ReadonlyMap<string, FoodQuantityFactors>,
    input: CookVersions & {
        householdId: string;
        recipeId: string;
        totalPortions: number;
    },
): Promise<CookPreview> {
    const { ingredients, yieldPortions } = await loadCookableRecipe(
        recipes,
        foods,
        input,
    );
    const items = await fridge.listItems(input.householdId);
    const ids = [
        ...items.map((item) => item.foodId),
        ...ingredients.map((ingredient) => ingredient.foodId),
    ];
    const catalog = await foodsByIds(foods, input.householdId, ids);
    return cookPreview({ yieldPortions, ingredients }, input.totalPortions, {
        items,
        foods: catalog,
        effective,
    });
}
