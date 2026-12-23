import { now as clockNow } from "./clock.js";
import { newId } from "./ids.js";
import { type FoodResult, type NutritionBasis } from "./food-result.js";
import { additiveRisk, type AdditiveRisk } from "./additive-risk.js";
import { resolveFactors, type ConversionFoodRow } from "./unit-conversion.js";
import { dismissalKeyString, lookupDismissalKey } from "./notice-dismissals.js";
export type FoodKind = "food" | "supply";

export type NutritionSource =
    "openfoodfacts" | "manual" | "estimate" | "recipe";

export type UsualAmount = { amount: number; unit: string };

/** How often a usual is bought again; null on the food means no schedule. */
export const RESTOCK_SCHEDULES = [
    "weekly",
    "every_n_weeks",
    "monthly",
] as const;
export type RestockSchedule = (typeof RESTOCK_SCHEDULES)[number];

/** The largest N a household can enter for "every N weeks" (two years). */
export const RESTOCK_MAX_EVERY_WEEKS = 104;

/** Open Food Facts' own low, moderate or high for one nutrient. */
export type NutrientLevel = "low" | "moderate" | "high";

const OFF_NUTRIENT_LEVELS = new Set<NutrientLevel>(["low", "moderate", "high"]);

export function parseOffNutrientLevel(raw: string): NutrientLevel | null {
    const level = raw.trim().toLowerCase();
    return OFF_NUTRIENT_LEVELS.has(level as NutrientLevel)
        ? (level as NutrientLevel)
        : null;
}

export type FoodQuality = {
    nutriscoreGrade: "a" | "b" | "c" | "d" | "e" | null;
    novaGroup: 1 | 2 | 3 | 4 | null;
    ecoscoreGrade: "a-plus" | "a" | "b" | "c" | "d" | "e" | "f" | null;
    additives: { tag: string; risk: AdditiveRisk | null }[] | null;
    allergensTags: string[] | null;
    tracesTags: string[] | null;
    ingredientsAnalysisTags: string[] | null;
    labelsTags: string[] | null;
    fetchedAt: string;
};

/** The serving a packaged food lists: its label as on the pack, and its size. */
export type FoodServing = {
    label: string;
    amount: number;
    unit: "g" | "ml";
};

export type { NutritionBasis };

export type Food = {
    id: string;
    householdId: string;
    kind: FoodKind;
    name: string;
    normalizedName: string;
    brand: string | null;
    defaultUnit: string;
    gramsPerEach: number | null;
    gramsPerMl: number | null;
    /** The listed serving (OFF barcode foods); null when unknown. */
    serving: FoodServing | null;
    /**
     * A label for what the per-100 columns below are per (100 g or 100 ml),
     * as Open Food Facts reported them. Null is unknown and reads as per
     * 100 g. It does not switch how anything reads them: meals and recipes
     * still read the columns per 100 g, so a liquid's per-100 ml figures are
     * read as per 100 g, as they were before the label was stored.
     */
    nutritionBasis: NutritionBasis | null;
    calories: number | null;
    proteinG: number | null;
    carbsG: number | null;
    fatG: number | null;
    fiberG: number | null;
    sugarG: number | null;
    saturatedFatG: number | null;
    alcoholG: number | null;
    caffeineMg: number | null;
    nutritionSource: NutritionSource | null;
    offNutrientLevels: Record<string, NutrientLevel> | null;
    allergens: string[];
    offSourceId: string | null;
    genericFoodId: string | null;
    usualProductId: string | null;
    usualStoreId: string | null;
    usualAmount: UsualAmount | null;
    /** The usual's restock schedule; lives on the plain food, never on a product. */
    restockSchedule: RestockSchedule | null;
    /** N for `every_n_weeks` (required exactly then), null otherwise. */
    restockEveryWeeks: number | null;
    restockPaused: boolean;
    /** Add the usual to the list when its stock is below the low level. */
    restockWhenLow: boolean;
    /** In the usual amount's unit; null means a quarter of the usual amount. */
    restockLowLevel: number | null;
    /** `YYYY-MM-DD` of the last put-away or tick-off, in the household's day. */
    lastRestockedOn: string | null;
    /**
     * When a plain food was added to Usuals by hand. A plain food is a usual
     * when it has live products or this is set; null keeps the old rule.
     */
    usualAddedAt: string | null;
    offQuality: FoodQuality | null;
    /**
     * The api's badge for the viewer: 0 to 100, or null when there is none to
     * show. A plain food carries its usual product's. Absent on a row the api
     * did not score; an absent score draws no badge.
     */
    score?: number | null;
    /** The api's machine label for `score` (`good`, `middling`, `poor`, `not_enough_data`). */
    scoreLabel?: string | null;
    createdBy: string | null;
    archivedAt: string | null;
    createdAt: string;
    updatedAt: string;
};

export type UsualScheduleKey =
    | "restockSchedule"
    | "restockEveryWeeks"
    | "restockPaused"
    | "restockWhenLow"
    | "restockLowLevel"
    | "lastRestockedOn";

/** The six schedule fields of a usual, as stored on the plain food. */
export type UsualScheduleFields = Pick<Food, UsualScheduleKey>;

/** A usual with no schedule, never paused, not added when low, never restocked. */
export const NO_USUAL_SCHEDULE: Readonly<UsualScheduleFields> = Object.freeze({
    restockSchedule: null,
    restockEveryWeeks: null,
    restockPaused: false,
    restockWhenLow: false,
    restockLowLevel: null,
    lastRestockedOn: null,
});
/** The catalog reads the pure functions here make: the web answers them from the api's rows (`view/recipes.ts`), never from a database. */
export type FoodReads = {
    listFoods(householdId: string): Promise<Food[]>;
    getFoodsByIds(
        householdId: string,
        ids: readonly string[],
    ): Promise<Map<string, Food>>;
    /** Every alias in the household, grouped by food id, in `listAliases` order. */
    listAllAliases(householdId: string): Promise<Map<string, string[]>>;
};

export class FoodsInputError extends Error {
    readonly code = "foods_input" as const;

    constructor(message: string) {
        super(message);
        this.name = "FoodsInputError";
    }
}
export function normalizeFoodName(raw: string): string {
    return raw.trim().replace(/\s+/g, " ").toLowerCase();
}
export function catalogNutritionFromOff(food: FoodResult): {
    calories: number | null;
    proteinG: number | null;
    carbsG: number | null;
    fatG: number | null;
    fiberG: number | null;
    sugarG: number | null;
    saturatedFatG: number | null;
    alcoholG: number | null;
} {
    // Fresh hits carry OFF's per-100 values whatever their top-level fields
    // are per, so a per-serving product still gets per-100 nutrition. Older
    // hits fall back to the top-level fields, usable only when per 100 g.
    const per100 = food.per_100;
    if (per100 != null) {
        return {
            calories: nonNegative(per100.calories),
            proteinG: nonNegative(per100.protein_g),
            carbsG: nonNegative(per100.carbs_g),
            fatG: nonNegative(per100.fat_g),
            fiberG: nonNegative(per100.fiber_g),
            sugarG: nonNegative(per100.sugar_g),
            saturatedFatG: nonNegative(per100.saturated_fat_g),
            alcoholG: nonNegative(per100.alcohol_g),
        };
    }
    const serving = (food.serving ?? "")
        .trim()
        .toLowerCase()
        .replace(/\s+/g, "");
    if (serving === "100g") {
        return {
            calories: food.calories,
            proteinG: food.protein_g,
            carbsG: food.carbs_g,
            fatG: food.fat_g,
            fiberG: food.fiber_g,
            sugarG: food.sugar_g,
            saturatedFatG: nonNegative(food.saturated_fat_g ?? null),
            alcoholG: food.alcohol_g,
        };
    }
    return {
        calories: null,
        proteinG: null,
        carbsG: null,
        fatG: null,
        fiberG: null,
        sugarG: null,
        saturatedFatG: null,
        alcoholG: null,
    };
}

// OFF occasionally carries a negative value; that is bad data, and the
// columns refuse it.
function nonNegative(value: number | null): number | null {
    return value != null && value < 0 ? null : value;
}

/**
 * The serving a hit lists: the label as on the pack, its amount, and g or ml.
 * Null when there is no label, no positive amount, or the unit is anything
 * else. Never converts between g and ml: that would need a density.
 */
export function servingFromOff(food: {
    serving_size?: string | null;
    serving_quantity?: number | null;
    serving_quantity_unit?: string | null;
}): FoodServing | null {
    const label = (food.serving_size ?? "").trim();
    if (!label) return null;
    const amount = food.serving_quantity;
    if (amount == null || !Number.isFinite(amount) || !(amount > 0)) {
        return null;
    }
    const raw = (food.serving_quantity_unit ?? "").trim().toLowerCase();
    let unit: "g" | "ml";
    if (raw === "g" || raw === "gr" || raw === "gram" || raw === "grams") {
        unit = "g";
    } else if (raw === "ml") {
        unit = "ml";
    } else {
        return null;
    }
    return { label, amount, unit };
}

/** The nutrition of one serving, derived from the per-100 columns. */
export type FoodServingNutrition = {
    calories: number | null;
    proteinG: number | null;
    carbsG: number | null;
    fatG: number | null;
    fiberG: number | null;
    sugarG: number | null;
    saturatedFatG: number | null;
    alcoholG: number | null;
};

/**
 * Per-serving nutrition for a food, for display: each per-100 value times
 * amount / 100, only when the serving's unit is the basis unit (g with per 100 g, ml with
 * per 100 ml). Anything else is null: turning ml into g needs a density the
 * data does not have. A null value stays null. This reads the basis label
 * only to pick the matching serving unit; logging does not use it.
 */
export function perServingFromFood(
    food: Pick<
        Food,
        | "serving"
        | "nutritionBasis"
        | "calories"
        | "proteinG"
        | "carbsG"
        | "fatG"
        | "fiberG"
        | "sugarG"
        | "saturatedFatG"
        | "alcoholG"
    >,
): FoodServingNutrition | null {
    const serving = food.serving;
    if (serving == null) return null;
    const basisUnit = (food.nutritionBasis ?? "100g") === "100ml" ? "ml" : "g";
    if (serving.unit !== basisUnit) return null;
    const scale = (value: number | null): number | null =>
        value == null ? null : Math.round(value * serving.amount) / 100;
    return {
        calories: scale(food.calories),
        proteinG: scale(food.proteinG),
        carbsG: scale(food.carbsG),
        fatG: scale(food.fatG),
        fiberG: scale(food.fiberG),
        sugarG: scale(food.sugarG),
        saturatedFatG: scale(food.saturatedFatG),
        alcoholG: scale(food.alcoholG),
    };
}
/** Keep only OFF low/moderate/high values; empty or invalid input → null. */
function offNutrientLevelsFromRow(
    raw: unknown,
): Record<string, NutrientLevel> | null {
    if (raw == null || typeof raw !== "object" || Array.isArray(raw)) {
        return null;
    }
    const out: Record<string, NutrientLevel> = {};
    for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
        if (typeof value !== "string") continue;
        const level = parseOffNutrientLevel(value);
        if (level) out[key] = level;
    }
    return Object.keys(out).length > 0 ? out : null;
}
function copyQuality(q: FoodQuality): FoodQuality {
    return {
        nutriscoreGrade: q.nutriscoreGrade,
        novaGroup: q.novaGroup,
        ecoscoreGrade: q.ecoscoreGrade,
        additives:
            q.additives == null
                ? null
                : q.additives.map((a) => ({ tag: a.tag, risk: a.risk })),
        allergensTags: q.allergensTags == null ? null : [...q.allergensTags],
        tracesTags: q.tracesTags == null ? null : [...q.tracesTags],
        ingredientsAnalysisTags:
            q.ingredientsAnalysisTags == null
                ? null
                : [...q.ingredientsAnalysisTags],
        labelsTags: q.labelsTags == null ? null : [...q.labelsTags],
        fetchedAt: q.fetchedAt,
    };
}

function copyFood(row: Food): Food {
    return {
        ...row,
        allergens: [...row.allergens],
        serving: row.serving == null ? null : { ...row.serving },
        usualAmount:
            row.usualAmount == null
                ? null
                : {
                      amount: row.usualAmount.amount,
                      unit: row.usualAmount.unit,
                  },
        offQuality: row.offQuality == null ? null : copyQuality(row.offQuality),
        offNutrientLevels:
            row.offNutrientLevels == null ? null : { ...row.offNutrientLevels },
    };
}
function nowIso(): string {
    return clockNow().toISOString();
}

export function newFood(input: {
    householdId: string;
    kind: FoodKind;
    name: string;
    brand?: string | null;
    defaultUnit?: string;
    gramsPerEach?: number | null;
    gramsPerMl?: number | null;
    serving?: FoodServing | null;
    nutritionBasis?: NutritionBasis | null;
    calories?: number | null;
    proteinG?: number | null;
    carbsG?: number | null;
    fatG?: number | null;
    fiberG?: number | null;
    sugarG?: number | null;
    saturatedFatG?: number | null;
    alcoholG?: number | null;
    caffeineMg?: number | null;
    nutritionSource?: NutritionSource | null;
    offNutrientLevels?: Record<string, NutrientLevel> | null;
    allergens?: string[];
    offSourceId?: string | null;
    genericFoodId?: string | null;
    usualProductId?: string | null;
    usualStoreId?: string | null;
    usualAmount?: UsualAmount | null;
    restockSchedule?: RestockSchedule | null;
    restockEveryWeeks?: number | null;
    restockPaused?: boolean;
    restockWhenLow?: boolean;
    restockLowLevel?: number | null;
    lastRestockedOn?: string | null;
    usualAddedAt?: string | null;
    offQuality?: FoodQuality | null;
    createdBy?: string | null;
}): Food {
    const name = input.name.trim();
    const stamp = nowIso();
    return {
        id: newId(),
        householdId: input.householdId,
        kind: input.kind,
        name,
        normalizedName: normalizeFoodName(name),
        brand: input.brand?.trim() ? input.brand.trim() : null,
        defaultUnit: input.defaultUnit ?? "g",
        gramsPerEach: input.gramsPerEach ?? null,
        gramsPerMl: input.gramsPerMl ?? null,
        serving: input.serving == null ? null : { ...input.serving },
        nutritionBasis: input.nutritionBasis ?? null,
        calories: input.calories ?? null,
        proteinG: input.proteinG ?? null,
        carbsG: input.carbsG ?? null,
        fatG: input.fatG ?? null,
        fiberG: input.fiberG ?? null,
        sugarG: input.sugarG ?? null,
        saturatedFatG: input.saturatedFatG ?? null,
        alcoholG: input.alcoholG ?? null,
        caffeineMg: input.caffeineMg ?? null,
        nutritionSource: input.nutritionSource ?? null,
        offNutrientLevels:
            input.offNutrientLevels == null
                ? null
                : { ...input.offNutrientLevels },
        allergens: [...(input.allergens ?? [])],
        offSourceId: input.offSourceId ?? null,
        genericFoodId: input.genericFoodId ?? null,
        usualProductId: input.usualProductId ?? null,
        usualStoreId: input.usualStoreId ?? null,
        usualAmount:
            input.usualAmount == null ? null : { ...input.usualAmount },
        restockSchedule: input.restockSchedule ?? null,
        restockEveryWeeks: input.restockEveryWeeks ?? null,
        restockPaused: input.restockPaused ?? false,
        restockWhenLow: input.restockWhenLow ?? false,
        restockLowLevel: input.restockLowLevel ?? null,
        lastRestockedOn: input.lastRestockedOn ?? null,
        usualAddedAt: input.usualAddedAt ?? null,
        offQuality:
            input.offQuality == null ? null : copyQuality(input.offQuality),
        createdBy: input.createdBy ?? null,
        archivedAt: null,
        createdAt: stamp,
        updatedAt: stamp,
    };
}
export async function foodsByIds(
    store: FoodReads,
    householdId: string,
    ids: Iterable<string | null | undefined>,
): Promise<Map<string, Food>> {
    const unique = [
        ...new Set(
            [...ids].filter((id): id is string => Boolean(id && id.trim())),
        ),
    ];
    if (unique.length === 0) return new Map();
    return store.getFoodsByIds(householdId, unique);
}

export type FoodProductRef = { id: string; name: string; brand: string | null };
export type EffectiveFood = Food & { product: FoodProductRef | null };

export const NUTRITION_BLOCK_KEYS = [
    "calories",
    "proteinG",
    "carbsG",
    "fatG",
    "fiberG",
    "sugarG",
    "alcoholG",
    "caffeineMg",
] as const;

export function familyOf(food: Pick<Food, "id" | "genericFoodId">): string {
    return food.genericFoodId ?? food.id;
}

export function usualHasAnyNutrient(food: Food): boolean {
    return NUTRITION_BLOCK_KEYS.some((key) => food[key] != null);
}

export function mergeAllergens(plain: string[], usual: string[]): string[] {
    const out = [...plain];
    const seen = new Set(plain);
    for (const code of usual) {
        if (!seen.has(code)) {
            seen.add(code);
            out.push(code);
        }
    }
    return out;
}

type NutritionBlockPick = Pick<
    Food,
    | (typeof NUTRITION_BLOCK_KEYS)[number]
    | "nutritionSource"
    | "saturatedFatG"
    | "nutritionBasis"
>;

/** What a food's per-100 nutrition is per; null reads as per 100 g. */
function basisOf(food: Pick<Food, "nutritionBasis">): NutritionBasis {
    return food.nutritionBasis ?? "100g";
}

function nutritionBlockFrom(source: Food): NutritionBlockPick {
    return {
        calories: source.calories,
        proteinG: source.proteinG,
        carbsG: source.carbsG,
        fatG: source.fatG,
        fiberG: source.fiberG,
        sugarG: source.sugarG,
        saturatedFatG: source.saturatedFatG,
        alcoholG: source.alcoholG,
        caffeineMg: source.caffeineMg,
        nutritionSource: source.nutritionSource,
        nutritionBasis: source.nutritionBasis,
    };
}

function mergeTagArray(
    keep: string[] | null,
    drop: string[] | null,
): string[] | null {
    if (keep !== null) return [...keep];
    if (drop !== null) return [...drop];
    return null;
}

function mergeOffQuality(
    keep: FoodQuality | null,
    drop: FoodQuality | null,
): FoodQuality | null {
    if (keep == null && drop == null) return null;
    if (keep == null) return copyQuality(drop!);
    if (drop == null) return copyQuality(keep);
    return {
        nutriscoreGrade: keep.nutriscoreGrade ?? drop.nutriscoreGrade,
        novaGroup: keep.novaGroup ?? drop.novaGroup,
        ecoscoreGrade: keep.ecoscoreGrade ?? drop.ecoscoreGrade,
        additives:
            keep.additives !== null
                ? keep.additives.map((a) => ({ tag: a.tag, risk: a.risk }))
                : drop.additives !== null
                  ? drop.additives.map((a) => ({ tag: a.tag, risk: a.risk }))
                  : null,
        allergensTags: mergeTagArray(keep.allergensTags, drop.allergensTags),
        tracesTags: mergeTagArray(keep.tracesTags, drop.tracesTags),
        ingredientsAnalysisTags: mergeTagArray(
            keep.ingredientsAnalysisTags,
            drop.ingredientsAnalysisTags,
        ),
        labelsTags: mergeTagArray(keep.labelsTags, drop.labelsTags),
        fetchedAt: keep.fetchedAt,
    };
}

/** Unknown fields on `keep` are filled from `drop` for merge; see `mergeFoods`. */
export type MergedFoodFieldPick = Pick<
    Food,
    | (typeof NUTRITION_BLOCK_KEYS)[number]
    | "nutritionSource"
    | "saturatedFatG"
    | "nutritionBasis"
    | "serving"
    | "gramsPerEach"
    | "gramsPerMl"
    | "defaultUnit"
    | "allergens"
    | "usualStoreId"
    | "usualAmount"
    | "usualAddedAt"
    | UsualScheduleKey
    | "offQuality"
    | "offNutrientLevels"
>;

export function mergedFoodFields(keep: Food, drop: Food): MergedFoodFieldPick {
    const blockFood =
        !usualHasAnyNutrient(keep) && usualHasAnyNutrient(drop) ? drop : keep;
    const nutritionBlock = nutritionBlockFrom(blockFood);

    // The nutrition block moves together with its basis. Saturated fat is
    // filled from either side only where it is per the block's own basis.
    const blockBasis = basisOf(nutritionBlock);
    const saturatedFatG =
        (basisOf(keep) === blockBasis ? keep.saturatedFatG : null) ??
        (basisOf(drop) === blockBasis ? drop.saturatedFatG : null) ??
        null;
    // The serving goes with the nutrition it was printed beside, and only
    // where its unit is what the block is per: a gram serving on a per-100 ml
    // block would derive nothing and mislead.
    const blockUnit = blockBasis === "100ml" ? "ml" : "g";
    const serving = [blockFood.serving, keep.serving, drop.serving].find(
        (candidate) => candidate != null && candidate.unit === blockUnit,
    );

    return {
        ...nutritionBlock,
        saturatedFatG,
        serving: serving == null ? null : { ...serving },
        gramsPerEach: keep.gramsPerEach ?? drop.gramsPerEach,
        gramsPerMl: keep.gramsPerMl ?? drop.gramsPerMl,
        defaultUnit: keep.defaultUnit.trim()
            ? keep.defaultUnit
            : drop.defaultUnit,
        allergens: mergeAllergens(keep.allergens, drop.allergens),
        usualStoreId: keep.usualStoreId ?? drop.usualStoreId,
        usualAmount:
            keep.usualAmount != null
                ? { ...keep.usualAmount }
                : drop.usualAmount != null
                  ? { ...drop.usualAmount }
                  : null,
        ...mergedUsualSchedule(keep, drop),
        usualAddedAt: keep.usualAddedAt ?? drop.usualAddedAt,
        offQuality: mergeOffQuality(keep.offQuality, drop.offQuality),
        offNutrientLevels: keep.offNutrientLevels ?? drop.offNutrientLevels,
    };
}

type UsualRow = Pick<
    Food,
    "genericFoodId" | "usualProductId" | "archivedAt"
> & { usualAddedAt?: string | null };

/**
 * Whether a grocery line is the household's usual product for its food: the
 * line's food is the usual product itself, or a generic whose effective
 * product is, or a plain food that is a usual with no product (typed in, or
 * scanned as itself: `usualAddedAt`). The usual lives on the generic food. An archived row (the line's
 * food or its generic) records no usual, so an archived generic never makes a
 * line usual.
 */
export function isUsualGroceryLine(input: {
    lineFoodId: string | null;
    /** The effective product of the line's food (`EffectiveFood.product`). */
    effectiveProductId: string | null | undefined;
    /** The row of the line's food. */
    food: UsualRow | null | undefined;
    /** Looks up the generic food of a product row. */
    genericOf: (id: string) => UsualRow | null | undefined;
}): boolean {
    const live = (row: UsualRow | null | undefined) =>
        row && !row.archivedAt ? row : null;
    const food = live(input.food);
    const generic = food?.genericFoodId
        ? live(input.genericOf(food.genericFoodId))
        : food;
    if (food && !food.genericFoodId && food.usualAddedAt != null) return true;
    const usualProductId = generic?.usualProductId ?? null;
    return (
        usualProductId != null &&
        (input.lineFoodId === usualProductId ||
            input.effectiveProductId === usualProductId)
    );
}

function conversionRow(row: Food): ConversionFoodRow {
    return {
        id: row.id,
        name: row.name,
        gramsPerMl: row.gramsPerMl,
        gramsPerEach: row.gramsPerEach,
        serving: row.serving,
    };
}

/**
 * The food as recipes, stock, groceries and logs see it: the usual product's
 * nutrition where it has any, and the conversion factors from
 * `resolveFactors` (the product's stored or label-stated factor first, then
 * the plain food's).
 */
export function effectiveFood(
    food: Food,
    catalog: ReadonlyMap<string, Food>,
): EffectiveFood {
    const eff = effectiveFoodNutrition(food, catalog);
    const usual = eff.product ? (catalog.get(eff.product.id) ?? null) : null;
    const factors = resolveFactors(
        conversionRow(food),
        usual ? conversionRow(usual) : null,
    );
    eff.gramsPerMl = factors.gramsPerMl?.value ?? null;
    eff.gramsPerEach = factors.gramsPerEach?.value ?? null;
    return eff;
}

function effectiveFoodNutrition(
    food: Food,
    catalog: ReadonlyMap<string, Food>,
): EffectiveFood {
    if (food.genericFoodId) {
        return { ...copyFood(food), product: null };
    }
    const usualId = food.usualProductId;
    if (!usualId) {
        return { ...copyFood(food), product: null };
    }
    const u = catalog.get(usualId);
    if (!u || u.archivedAt || u.genericFoodId !== food.id) {
        return { ...copyFood(food), product: null };
    }
    const base = copyFood(food);
    const product: FoodProductRef = {
        id: u.id,
        name: u.name,
        brand: u.brand,
    };
    const nutritionFrom = usualHasAnyNutrient(u) ? u : food;
    const block = nutritionBlockFrom(nutritionFrom);
    // Saturated fat falls back across the pair only where it is per the same
    // thing as the block it joins.
    const blockBasis = basisOf(block);
    const saturatedFatG =
        block.saturatedFatG ??
        (basisOf(u) === blockBasis ? u.saturatedFatG : null) ??
        (basisOf(food) === blockBasis ? food.saturatedFatG : null) ??
        null;
    const usualStoreId = u.usualStoreId ?? food.usualStoreId;
    const usualAmount =
        u.usualAmount != null
            ? { ...u.usualAmount }
            : food.usualAmount != null
              ? { ...food.usualAmount }
              : null;
    return {
        ...base,
        ...block,
        saturatedFatG,
        gramsPerEach: u.gramsPerEach ?? food.gramsPerEach,
        gramsPerMl: u.gramsPerMl ?? food.gramsPerMl,
        allergens: mergeAllergens(food.allergens, u.allergens),
        usualStoreId,
        usualAmount,
        product,
    };
}

function singularizeNameToken(token: string): string {
    if (token.length > 3 && token.endsWith("s")) {
        return token.slice(0, -1);
    }
    return token;
}

function prepareFoodNameForTokens(text: string): string {
    return normalizeFoodName(text).replace(/'/g, "").replace(/&/g, " and ");
}

export function looseFoodKey(name: string): string {
    return prepareFoodNameForTokens(name)
        .replace(/[^a-z0-9]+/g, " ")
        .trim();
}

/** Singular mass nouns whose "-es" is not a plural ending (see `(ss)es` rule). */
const PLURAL_FREE_SS_ES_SINGULAR = new Set(["molasses"]);

/**
 * One name word with a regular English plural ending removed, for a key that
 * makes two foods one. Stricter than `singularizeNameToken`, which only feeds
 * suggestions. The result is a key, not a word: where a singular and its
 * plural differ by more than an "s", both are cut to the stem they share.
 * - words ending in "ss" or "us" are left alone ("glass", "hummus");
 * - "-ies" and a consonant before "-y" meet at "…i"
 *   ("berry"/"berries", "cookie"/"cookies"); "-ie" drops the trailing "e"
 *   to join "-ies" ("cookie"/"cookies"); "pie"/"pies" share "pie";
 * - after ch, sh, x, z, ss or o, "-es" and "-e" both come off
 *   ("peach"/"peaches", "quiche"/"quiches", "glass"/"glasses",
 *   "tomato"/"tomatoes", "sloe"/"sloes");
 * - otherwise one trailing "s" comes off ("eggs", "dates", "greens").
 * Irregular plurals ("leaves", "loaves") stay apart from their singulars.
 */
function pluralFreeNameToken(token: string): string {
    if (/(ss|us)$/.test(token)) return token;
    if (PLURAL_FREE_SS_ES_SINGULAR.has(token)) return token;
    if (token.endsWith("ies") && token.length > 4) {
        return token.slice(0, -3) + "i";
    }
    if (token.length > 3 && token.endsWith("ie")) return token.slice(0, -1);
    if (/[^aeiou]y$/.test(token)) return token.slice(0, -1) + "i";
    if (/(ch|sh|x|z|ss|o)es$/.test(token)) return token.slice(0, -2);
    if (/(ch|sh|x|z|ss|o)e$/.test(token)) return token.slice(0, -1);
    if (token.length <= 3) return token;
    const single = singularizeNameToken(token);
    return single === token ? token : pluralFreeNameToken(single);
}

/**
 * `looseFoodKey` with each word's plural ending removed, so "Eggs" and "egg"
 * share a key. Name resolution and the merge job use it only when the
 * household treats singular and plural as the same food.
 */
export function pluralFreeFoodKey(name: string): string {
    const loose = looseFoodKey(name);
    if (!loose) return "";
    return loose.split(" ").map(pluralFreeNameToken).join(" ");
}
export function foodNameTokens(text: string): string[] {
    return prepareFoodNameForTokens(text)
        .split(/[^a-z0-9]+/)
        .filter(Boolean)
        .map(singularizeNameToken);
}

/** The fields word matching reads; recipes and stock rows can be matched too. */
export type WordMatchable = Pick<Food, "id" | "name" | "brand" | "archivedAt">;

function foodSearchTokenSet(
    food: WordMatchable,
    aliases: readonly string[],
): { set: Set<string>; list: string[] } {
    const parts = [food.name, food.brand ?? "", ...aliases];
    const list: string[] = [];
    for (const part of parts) {
        list.push(...foodNameTokens(part));
    }
    return { set: new Set(list), list };
}

function queryTokensMatchFood(
    queryTokens: readonly string[],
    foodTokens: { set: Set<string>; list: string[] },
): boolean {
    if (queryTokens.length === 0) return false;
    for (let i = 0; i < queryTokens.length - 1; i++) {
        if (!foodTokens.set.has(queryTokens[i]!)) return false;
    }
    const last = queryTokens[queryTokens.length - 1]!;
    if (foodTokens.set.has(last)) return true;
    return foodTokens.list.some((token) => token.startsWith(last));
}

export function matchFoodsByWords<T extends WordMatchable = Food>(
    query: string,
    foods: readonly T[],
    aliasesByFoodId: ReadonlyMap<string, string[]>,
): T[] {
    const queryTokens = foodNameTokens(query);
    if (queryTokens.length === 0) return [];
    const queryNorm = normalizeFoodName(query);
    const queryLoose = looseFoodKey(query);
    const queryTokenSet = new Set(queryTokens);
    const hits: T[] = [];
    // A food every query word names outright ranks ahead of one reached only
    // by the last word's prefix, so "eggs" puts Duck eggs before Eggplant.
    const needsPrefix = new Map<string, number>();
    for (const food of foods) {
        if (food.archivedAt) continue;
        const aliases = aliasesByFoodId.get(food.id) ?? [];
        const tokens = foodSearchTokenSet(food, aliases);
        if (!queryTokensMatchFood(queryTokens, tokens)) continue;
        hits.push(food);
        needsPrefix.set(
            food.id,
            queryTokens.every((token) => tokens.set.has(token)) ? 0 : 1,
        );
    }
    const nameTokens = (food: T) => foodNameTokens(food.name);
    const extraNameTokens = (food: T) =>
        nameTokens(food).filter((token) => !queryTokenSet.has(token)).length;
    const exactRank = (food: T) => {
        if (normalizeFoodName(food.name) === queryNorm) return 0;
        if (looseFoodKey(food.name) === queryLoose) return 0;
        return 1;
    };
    hits.sort((a, b) => {
        const exact = exactRank(a) - exactRank(b);
        if (exact !== 0) return exact;
        const prefix =
            (needsPrefix.get(a.id) ?? 1) - (needsPrefix.get(b.id) ?? 1);
        if (prefix !== 0) return prefix;
        const extra = extraNameTokens(a) - extraNameTokens(b);
        if (extra !== 0) return extra;
        if (a.name.length !== b.name.length) {
            return a.name.length - b.name.length;
        }
        const byName = a.name.localeCompare(b.name);
        if (byName !== 0) return byName;
        return a.id.localeCompare(b.id);
    });
    return hits;
}

export type SimilarFoodWhy = "same_words" | "contains_words" | "word_match";
export type SimilarFoodCandidate = { food: Food; why: SimilarFoodWhy };
export type SimilarFoodsEntry = {
    name: string;
    candidates: SimilarFoodCandidate[];
};
export type OnSimilar = "ask" | "create";

export const SIMILAR_FOODS_LIMIT = 3;

function foodNameTokenSetEqual(
    a: readonly string[],
    b: readonly string[],
): boolean {
    if (a.length !== b.length) return false;
    const setA = new Set(a);
    for (const token of b) {
        if (!setA.has(token)) return false;
    }
    return true;
}

function nameStrictlyContainsTokenSet(
    queryTokens: readonly string[],
    otherTokens: readonly string[],
): boolean {
    if (otherTokens.length === 0) return false;
    if (queryTokens.length <= otherTokens.length) return false;
    const set = new Set(queryTokens);
    return otherTokens.every((token) => set.has(token));
}

function foodResolvesToName(
    name: string,
    food: Food,
    aliases: readonly string[],
): boolean {
    const nameNorm = normalizeFoodName(name);
    const nameLoose = looseFoodKey(name);
    if (
        normalizeFoodName(food.name) === nameNorm ||
        looseFoodKey(food.name) === nameLoose
    ) {
        return true;
    }
    for (const alias of aliases) {
        if (normalizeFoodName(alias) === nameNorm) {
            return true;
        }
    }
    return false;
}

export function similarFoods(
    name: string,
    foods: readonly Food[],
    aliasesByFoodId: ReadonlyMap<string, string[]>,
    opts: {
        kind: FoodKind;
        branded?: boolean;
        /**
         * Keep rows whose name or alias already matches. `upsert_food` asks
         * only after `findUpsertFoodByName` decided to create, and that skips
         * branded rows `findManualFood` would reuse, so for it those rows are
         * the likeliest candidates, not resolved names.
         */
        keepResolved?: boolean;
    },
): SimilarFoodCandidate[] {
    const isResolved = (food: Food, aliases: readonly string[]) =>
        !opts.keepResolved && foodResolvesToName(name, food, aliases);
    const queryTokens = foodNameTokens(name);
    if (queryTokens.length === 0) return [];

    const eligible = foods.filter(
        (food) =>
            food.archivedAt == null &&
            food.kind === opts.kind &&
            food.genericFoodId == null,
    );

    const seen = new Set<string>();
    const result: SimilarFoodCandidate[] = [];

    const push = (food: Food, why: SimilarFoodWhy) => {
        if (seen.has(food.id)) return;
        const aliases = aliasesByFoodId.get(food.id) ?? [];
        if (isResolved(food, aliases)) return;
        seen.add(food.id);
        result.push({ food, why });
    };

    const sortByNameId = (a: { food: Food }, b: { food: Food }): number => {
        const byName = a.food.name.localeCompare(b.food.name);
        if (byName !== 0) return byName;
        return a.food.id.localeCompare(b.food.id);
    };

    const rule1: SimilarFoodCandidate[] = [];
    for (const food of eligible) {
        const aliases = aliasesByFoodId.get(food.id) ?? [];
        if (isResolved(food, aliases)) continue;
        const labels = [food.name, ...aliases];
        for (const label of labels) {
            if (foodNameTokenSetEqual(queryTokens, foodNameTokens(label))) {
                rule1.push({ food, why: "same_words" });
                break;
            }
        }
    }
    rule1.sort(sortByNameId);
    for (const candidate of rule1) {
        push(candidate.food, candidate.why);
        if (result.length >= SIMILAR_FOODS_LIMIT) return result;
    }

    if (!opts.branded) {
        const rule2: SimilarFoodCandidate[] = [];
        for (const food of eligible) {
            const aliases = aliasesByFoodId.get(food.id) ?? [];
            if (isResolved(food, aliases)) continue;
            const labels = [food.name, ...aliases];
            for (const label of labels) {
                const labelTokens = foodNameTokens(label);
                if (labelTokens.length === 0) continue;
                if (nameStrictlyContainsTokenSet(queryTokens, labelTokens)) {
                    rule2.push({ food, why: "contains_words" });
                    break;
                }
            }
        }
        rule2.sort(sortByNameId);
        for (const candidate of rule2) {
            push(candidate.food, candidate.why);
            if (result.length >= SIMILAR_FOODS_LIMIT) return result;
        }
    }

    for (const food of matchFoodsByWords(name, eligible, aliasesByFoodId)) {
        push(food, "word_match");
        if (result.length >= SIMILAR_FOODS_LIMIT) return result;
    }
    return result;
}

export class SimilarFoodsError extends Error {
    readonly entries: SimilarFoodsEntry[];

    constructor(entries: SimilarFoodsEntry[]) {
        const parts = entries.map((entry) => {
            const first = entry.candidates[0];
            return first
                ? `"${entry.name}" may be ${first.food.name}`
                : `"${entry.name}"`;
        });
        super(`Similar foods: ${parts.join("; ")}.`);
        this.name = "SimilarFoodsError";
        this.entries = entries;
    }
}
export type UsualProductRow = {
    food: Food;
    products: Food[];
    usual: Food | null;
};

/**
 * The Usual products page: every live plain food that is a usual, sorted by
 * name, with its usual product when one is set. A plain food is a usual when
 * it has at least one live product or was added to Usuals by hand
 * (`usualAddedAt`); the latter lists with `products: []` and `usual: null`.
 * A household starts with an empty list and adds to it; nothing is listed
 * just because a recipe or grocery line uses it. `addable` is every other
 * live plain food, the choices behind "Add usual product".
 */
export function usualProductRows(input: {
    foods: readonly Food[];
    barcodedFoodIds?: ReadonlySet<string>;
}): {
    rows: UsualProductRow[];
    addable: Food[];
} {
    const barcoded = input.barcodedFoodIds ?? new Set<string>();
    const live = input.foods.filter((row) => !row.archivedAt);
    const plainFoods = live.filter((row) => !row.genericFoodId);
    const productsByPlain = new Map<string, Food[]>();
    for (const row of live) {
        if (!row.genericFoodId) continue;
        const list = productsByPlain.get(row.genericFoodId) ?? [];
        list.push(row);
        productsByPlain.set(row.genericFoodId, list);
    }
    const byName = (a: Food, b: Food) => a.name.localeCompare(b.name);
    const rows: UsualProductRow[] = [];
    const addable: Food[] = [];
    for (const food of plainFoods) {
        const products = (productsByPlain.get(food.id) ?? []).sort(byName);
        if (products.length === 0) {
            if (food.usualAddedAt != null) {
                rows.push({ food, products: [], usual: null });
                continue;
            }
            if (barcoded.has(food.id) || food.offSourceId) continue;
            addable.push(food);
            continue;
        }
        const usual =
            food.usualProductId != null
                ? (products.find((p) => p.id === food.usualProductId) ?? null)
                : null;
        rows.push({ food, products, usual });
    }
    rows.sort((a, b) => byName(a.food, b.food));
    addable.sort(byName);
    return { rows, addable };
}
export async function effectiveFoodsByIds(
    store: FoodReads,
    householdId: string,
    ids: Iterable<string | null | undefined>,
): Promise<Map<string, EffectiveFood>> {
    const loaded = await foodsByIds(store, householdId, ids);
    const extraIds = new Set<string>();
    for (const food of loaded.values()) {
        const usualId = food.usualProductId;
        if (usualId && !loaded.has(usualId)) extraIds.add(usualId);
    }
    const usualMap =
        extraIds.size > 0
            ? await foodsByIds(store, householdId, extraIds)
            : new Map<string, Food>();
    const catalog = new Map([...loaded, ...usualMap]);
    const out = new Map<string, EffectiveFood>();
    for (const [id, food] of loaded) {
        out.set(id, effectiveFood(food, catalog));
    }
    return out;
}
/**
 * The level a usual counts as running low below: the one the household set,
 * else a quarter of the usual amount (computed here, never stored). Pass the
 * effective food so a plain food reads its usual product's amount. Null when
 * there is neither, so nothing is guessed.
 */
export function usualLowLevel(
    food: Pick<Food, "restockLowLevel" | "usualAmount">,
): number | null {
    if (food.restockLowLevel != null) return food.restockLowLevel;
    if (food.usualAmount != null) return food.usualAmount.amount / 4;
    return null;
}

/**
 * Merging two foods keeps the schedule that exists: the kept food's own, else
 * the dropped one's (with its N). Paused and add-when-low come from the side
 * whose schedule wins, so a discarded schedule never pauses the kept one; when
 * neither side has a schedule, either side's "on" stands. The last restock
 * date is the later of the two.
 * A dropped low level comes along only with the dropped usual amount it is
 * measured in.
 */
function mergedUsualSchedule(keep: Food, drop: Food): UsualScheduleFields {
    const takeDrop =
        keep.restockSchedule == null && drop.restockSchedule != null;
    const neitherScheduled =
        keep.restockSchedule == null && drop.restockSchedule == null;
    // Paused and add-when-low belong with the schedule that wins: a discarded
    // schedule must not pause the kept one. With no schedule on either side
    // there is nothing to follow, so an "on" from either side stands.
    const flagSource = neitherScheduled
        ? {
              restockPaused: keep.restockPaused || drop.restockPaused,
              restockWhenLow: keep.restockWhenLow || drop.restockWhenLow,
          }
        : takeDrop
          ? drop
          : keep;
    const later = [keep.lastRestockedOn, drop.lastRestockedOn]
        .filter((day): day is string => day != null)
        .sort()
        .at(-1);
    return {
        restockSchedule: takeDrop ? drop.restockSchedule : keep.restockSchedule,
        restockEveryWeeks: takeDrop
            ? drop.restockEveryWeeks
            : keep.restockEveryWeeks,
        restockPaused: flagSource.restockPaused,
        restockWhenLow: flagSource.restockWhenLow,
        restockLowLevel:
            keep.restockLowLevel ??
            (keep.usualAmount == null ? drop.restockLowLevel : null),
        lastRestockedOn: later ?? null,
    };
}

function usualScheduleFromRow(row: {
    restock_schedule?: unknown;
    restock_every_weeks?: unknown;
    restock_paused?: unknown;
    restock_when_low?: unknown;
    restock_low_level?: unknown;
    last_restocked_on?: unknown;
}): UsualScheduleFields {
    const schedule = (RESTOCK_SCHEDULES as readonly unknown[]).includes(
        row.restock_schedule,
    )
        ? (row.restock_schedule as RestockSchedule)
        : null;
    const everyWeeks =
        row.restock_every_weeks == null
            ? null
            : Number(row.restock_every_weeks);
    const lowLevel =
        row.restock_low_level == null ? null : Number(row.restock_low_level);
    const lastOn = row.last_restocked_on;
    return {
        restockSchedule: schedule,
        restockEveryWeeks:
            everyWeeks != null && Number.isInteger(everyWeeks) && everyWeeks > 0
                ? everyWeeks
                : null,
        restockPaused: row.restock_paused === true,
        restockWhenLow: row.restock_when_low === true,
        restockLowLevel:
            lowLevel != null && Number.isFinite(lowLevel) ? lowLevel : null,
        lastRestockedOn:
            lastOn == null || lastOn === ""
                ? null
                : lastOn instanceof Date
                  ? lastOn.toISOString().slice(0, 10)
                  : String(lastOn).slice(0, 10),
    };
}
/** Same keep ordering as {@link duplicatePairs} (more refs, then older, then id). */
export function compareFoodsForMergeKeep(
    a: Food,
    b: Food,
    refCounts: ReadonlyMap<string, number>,
): number {
    const ra = refCounts.get(a.id) ?? 0;
    const rb = refCounts.get(b.id) ?? 0;
    if (rb !== ra) return rb - ra;
    const byCreated = a.createdAt.localeCompare(b.createdAt);
    if (byCreated !== 0) return byCreated;
    return a.id.localeCompare(b.id);
}

export function defaultMergeKeepId(
    a: Food,
    b: Food,
    refCounts: ReadonlyMap<string, number>,
): string {
    return compareFoodsForMergeKeep(a, b, refCounts) > 0 ? b.id : a.id;
}
export type DuplicateFoodSide = {
    id: string;
    householdId: string;
    kind: FoodKind;
    name: string;
    brand: string | null;
    references: number;
    createdAt: string;
};

export type DuplicateMerge = {
    keep: DuplicateFoodSide;
    drop: DuplicateFoodSide;
    reason: string;
    fieldsFilled: string[];
};

export type DuplicateSkip = {
    keep: DuplicateFoodSide;
    drop: DuplicateFoodSide;
    reason: string;
};

export type DuplicatePairsReport = {
    merges: DuplicateMerge[];
    skipped: DuplicateSkip[];
};

const DUPLICATE_NUTRITION_LABELS: Record<
    (typeof NUTRITION_BLOCK_KEYS)[number],
    string
> = {
    calories: "calories",
    proteinG: "protein",
    carbsG: "carbs",
    fatG: "fat",
    fiberG: "fiber",
    sugarG: "sugar",
    alcoholG: "alcohol",
    caffeineMg: "caffeine",
};

function duplicateBrandKey(brand: string | null | undefined): string | null {
    return brand?.trim() ? brand.trim() : null;
}

function formatNutrientCompareValue(value: number | null): string {
    return value == null ? "unknown" : String(value);
}

function nutritionBlockConflictReason(keep: Food, drop: Food): string | null {
    const keepHas = usualHasAnyNutrient(keep);
    const dropHas = usualHasAnyNutrient(drop);
    if (!keepHas || !dropHas) return null;
    if (basisOf(keep) !== basisOf(drop)) {
        return `nutrition basis differs: per ${basisOf(keep) === "100ml" ? "100 ml" : "100 g"} vs per ${basisOf(drop) === "100ml" ? "100 ml" : "100 g"}`;
    }
    for (const key of NUTRITION_BLOCK_KEYS) {
        if (keep[key] !== drop[key]) {
            const label = DUPLICATE_NUTRITION_LABELS[key];
            return `${label} differ: ${formatNutrientCompareValue(keep[key])} vs ${formatNutrientCompareValue(drop[key])}`;
        }
    }
    return null;
}

function allergenArraysEqual(a: string[], b: string[]): boolean {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) {
        if (a[i] !== b[i]) return false;
    }
    return true;
}

const FIELDS_FILLED_KEY_ORDER: (
    | keyof MergedFoodFieldPick
    | "usualProductId"
    | "usualStoreId"
    | "usualAmount"
)[] = [
    "calories",
    "proteinG",
    "carbsG",
    "fatG",
    "fiberG",
    "sugarG",
    "saturatedFatG",
    "alcoholG",
    "caffeineMg",
    "nutritionSource",
    "gramsPerEach",
    "gramsPerMl",
    "defaultUnit",
    "allergens",
    "usualStoreId",
    "usualAmount",
    "usualProductId",
    "restockSchedule",
];

function fieldsFilledKeys(
    state: Food,
    drop: Food,
    merged: MergedFoodFieldPick,
): string[] {
    const filled: string[] = [];
    for (const key of FIELDS_FILLED_KEY_ORDER) {
        if (key === "usualProductId") {
            if (!state.usualProductId && drop.usualProductId) {
                filled.push("usualProductId");
            }
            continue;
        }
        if (key === "usualAmount") {
            const before = state.usualAmount;
            const after = merged.usualAmount;
            if (before == null && after == null) continue;
            if (before == null || after == null) {
                filled.push("usualAmount");
                continue;
            }
            if (before.amount !== after.amount || before.unit !== after.unit) {
                filled.push("usualAmount");
            }
            continue;
        }
        if (key === "allergens") {
            const nextAllergens = merged.allergens;
            if (!allergenArraysEqual(state.allergens, nextAllergens)) {
                filled.push("allergens");
            }
            continue;
        }
        const before = state[key];
        const after = merged[key];
        if (before !== after) filled.push(key);
    }
    return filled;
}

/** Unit string used by stock/fridge ledger resolution (`defaultUnit || "g"`). */
export function ledgerDefaultUnit(food: Pick<Food, "defaultUnit">): string {
    return food.defaultUnit.trim() || "g";
}

function duplicateMergeReason(
    keep: Food,
    drop: Food,
    refCounts: ReadonlyMap<string, number>,
): string {
    const kr = refCounts.get(keep.id) ?? 0;
    const dr = refCounts.get(drop.id) ?? 0;
    if (kr !== dr) {
        return `more references (${kr} vs ${dr})`;
    }
    if (keep.createdAt !== drop.createdAt) {
        const kDate = keep.createdAt.slice(0, 10);
        const dDate = drop.createdAt.slice(0, 10);
        const shownKeep = kDate !== dDate ? kDate : keep.createdAt;
        const shownDrop = kDate !== dDate ? dDate : drop.createdAt;
        return `same references, older (${shownKeep} vs ${shownDrop})`;
    }
    return "same references and age, lower id";
}

function toDuplicateFoodSide(
    row: Food,
    refCounts: ReadonlyMap<string, number>,
): DuplicateFoodSide {
    return {
        id: row.id,
        householdId: row.householdId,
        kind: row.kind,
        name: row.name,
        brand: duplicateBrandKey(row.brand),
        references: refCounts.get(row.id) ?? 0,
        createdAt: row.createdAt,
    };
}

function aliasOwnersByNormalizedName(
    aliases: ReadonlyMap<string, string[]>,
): Map<string, string> {
    const owners = new Map<string, string>();
    for (const [foodId, texts] of aliases) {
        for (const raw of texts) {
            const norm = normalizeFoodName(raw);
            if (!norm) continue;
            owners.set(norm, foodId);
        }
    }
    return owners;
}

/**
 * Plans duplicate merges for a catalog snapshot and reference counts.
 * Pairing mirrors sequential {@link mergeFoods} with accumulated keep state.
 */
export function duplicatePairs(
    foods: readonly Food[],
    refCounts: ReadonlyMap<string, number>,
    aliases: ReadonlyMap<string, string[]> = new Map(),
    opts: { plurals?: boolean } = {},
): DuplicatePairsReport {
    const groupKeyOf = opts.plurals ? pluralFreeFoodKey : looseFoodKey;
    const catalog = foods;
    const foodsById = new Map(catalog.map((row) => [row.id, row]));
    const aliasOwnerByNorm = aliasOwnersByNormalizedName(aliases);
    // Aliases an earlier accepted merge in this run will write (household + text → keep id).
    const plannedAliasOwner = new Map<string, string>();
    const livePlain = foods.filter(
        (row) => row.archivedAt == null && row.genericFoodId == null,
    );

    const liveRows = catalog.filter((row) => row.archivedAt == null);

    function rowHasProducts(foodId: string): boolean {
        return liveRows.some((row) => row.genericFoodId === foodId);
    }

    type Group = {
        rows: Food[];
        householdId: string;
        kind: FoodKind;
        loose: string;
        brand: string | null;
    };
    const groups: Group[] = [];
    const byKey = new Map<string, Food[]>();

    for (const row of livePlain) {
        const loose = groupKeyOf(row.name);
        if (!loose) continue;
        const brand = duplicateBrandKey(row.brand);
        const key = `${row.householdId}\0${row.kind}\0${loose}\0${brand === null ? "" : brand}`;
        const list = byKey.get(key);
        if (list) list.push(row);
        else byKey.set(key, [row]);
    }

    for (const [, rows] of byKey) {
        if (rows.length < 2) continue;
        const first = rows[0]!;
        groups.push({
            rows,
            householdId: first.householdId,
            kind: first.kind,
            loose: groupKeyOf(first.name),
            brand: duplicateBrandKey(first.brand),
        });
    }

    groups.sort((a, b) => {
        if (a.householdId !== b.householdId) {
            return a.householdId.localeCompare(b.householdId);
        }
        if (a.kind !== b.kind) return a.kind.localeCompare(b.kind);
        if (a.loose !== b.loose) return a.loose.localeCompare(b.loose);
        const aNull = a.brand == null ? 0 : 1;
        const bNull = b.brand == null ? 0 : 1;
        if (aNull !== bNull) return aNull - bNull;
        return (a.brand ?? "").localeCompare(b.brand ?? "");
    });

    const merges: DuplicateMerge[] = [];
    const skipped: DuplicateSkip[] = [];

    for (const group of groups) {
        const sorted = group.rows.slice().sort((a, b) => {
            const ra = refCounts.get(a.id) ?? 0;
            const rb = refCounts.get(b.id) ?? 0;
            if (rb !== ra) return rb - ra;
            const byCreated = a.createdAt.localeCompare(b.createdAt);
            if (byCreated !== 0) return byCreated;
            return a.id.localeCompare(b.id);
        });

        const keepOriginal = sorted[0]!;
        let state = copyFood(keepOriginal);
        const acceptedDropIds: string[] = [];

        for (const drop of sorted.slice(1)) {
            const keepSide = toDuplicateFoodSide(keepOriginal, refCounts);
            const dropSide = toDuplicateFoodSide(drop, refCounts);

            if (state.id === drop.id) {
                skipped.push({
                    keep: keepSide,
                    drop: dropSide,
                    reason: "Pick two different foods to merge.",
                });
                continue;
            }
            if (familyOf(state) === familyOf(drop)) {
                skipped.push({
                    keep: keepSide,
                    drop: dropSide,
                    reason: "Those are already the same food. Use Set usual instead.",
                });
                continue;
            }
            if (state.kind !== drop.kind) {
                skipped.push({
                    keep: keepSide,
                    drop: dropSide,
                    reason: "Foods must be the same kind to merge.",
                });
                continue;
            }

            const keepIdsForProducts = [state.id, ...acceptedDropIds];
            const keepHasProducts = keepIdsForProducts.some((id) =>
                rowHasProducts(id),
            );
            const dropHasProducts = rowHasProducts(drop.id);
            if (keepHasProducts && dropHasProducts) {
                skipped.push({
                    keep: keepSide,
                    drop: dropSide,
                    reason: "both have products",
                });
                continue;
            }
            if (state.usualProductId != null && drop.usualProductId != null) {
                skipped.push({
                    keep: keepSide,
                    drop: dropSide,
                    reason: "both have a usual product",
                });
                continue;
            }

            const dropNameNorm = normalizeFoodName(drop.name);
            const aliasOwnerId =
                aliasOwnerByNorm.get(dropNameNorm) ??
                plannedAliasOwner.get(`${drop.householdId}\0${dropNameNorm}`);
            if (aliasOwnerId !== undefined) {
                const allowedIds = new Set<string>([
                    keepOriginal.id,
                    drop.id,
                    ...acceptedDropIds,
                ]);
                if (!allowedIds.has(aliasOwnerId)) {
                    const owner = foodsById.get(aliasOwnerId);
                    const ownerLabel = owner?.name ?? aliasOwnerId;
                    skipped.push({
                        keep: keepSide,
                        drop: dropSide,
                        reason: `"${drop.name}" is already another name for "${ownerLabel}"`,
                    });
                    continue;
                }
            }

            if (
                state.gramsPerEach != null &&
                drop.gramsPerEach != null &&
                state.gramsPerEach !== drop.gramsPerEach
            ) {
                skipped.push({
                    keep: keepSide,
                    drop: dropSide,
                    reason: `grams per each differ: ${state.gramsPerEach} vs ${drop.gramsPerEach}`,
                });
                continue;
            }
            if (
                state.gramsPerMl != null &&
                drop.gramsPerMl != null &&
                state.gramsPerMl !== drop.gramsPerMl
            ) {
                skipped.push({
                    keep: keepSide,
                    drop: dropSide,
                    reason: `grams per ml differ: ${state.gramsPerMl} vs ${drop.gramsPerMl}`,
                });
                continue;
            }

            const keepLedgerUnit = ledgerDefaultUnit(state);
            const dropLedgerUnit = ledgerDefaultUnit(drop);
            if (keepLedgerUnit !== dropLedgerUnit) {
                skipped.push({
                    keep: keepSide,
                    drop: dropSide,
                    reason: `default unit differs: ${keepLedgerUnit} vs ${dropLedgerUnit}`,
                });
                continue;
            }

            const nutSkip = nutritionBlockConflictReason(state, drop);
            if (nutSkip) {
                skipped.push({
                    keep: keepSide,
                    drop: dropSide,
                    reason: nutSkip,
                });
                continue;
            }

            const mergedFields = mergedFoodFields(state, drop);
            const nextUsual =
                state.usualProductId ?? drop.usualProductId ?? null;
            const nextGeneric =
                state.genericFoodId ?? drop.genericFoodId ?? null;
            const nextState: Food = {
                ...state,
                ...mergedFields,
                usualProductId: nextUsual,
                genericFoodId: nextGeneric,
                usualAddedAt: nextGeneric ? null : mergedFields.usualAddedAt,
            };

            const fieldsFilled = fieldsFilledKeys(state, drop, mergedFields);

            merges.push({
                keep: keepSide,
                drop: dropSide,
                reason: duplicateMergeReason(keepOriginal, drop, refCounts),
                fieldsFilled,
            });

            state = nextState;
            acceptedDropIds.push(drop.id);
            // Record the aliases this merge will write, so a later group in the
            // same run (another brand or kind with the same spelling) sees the
            // text as taken: the alias table is one row per household.
            // Keyed by household, since `foods` may span several.
            if (
                dropNameNorm &&
                dropNameNorm !== keepOriginal.normalizedName &&
                !aliasOwnerByNorm.has(dropNameNorm)
            ) {
                const plannedKey = `${drop.householdId}\0${dropNameNorm}`;
                if (!plannedAliasOwner.has(plannedKey)) {
                    plannedAliasOwner.set(plannedKey, keepOriginal.id);
                }
            }
        }
    }

    return { merges, skipped };
}

/** A food's name with its brand, as lists show it: "Milk (Horizon)". */
export function foodDisplayName(food: Pick<Food, "name" | "brand">): string {
    const brand = food.brand?.trim();
    return brand ? `${food.name} (${brand})` : food.name;
}

export type PossibleDuplicateRule = "same_words" | "contains_words";

export type PossibleDuplicatePair = {
    subject: Food;
    related: Food;
    rule: PossibleDuplicateRule;
};

/** Wire names for merge-pair pick radios (Items-style snake_case). */
export const MERGE_PAIR_PICK_FIELDS = [
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
    "grams_per_each",
    "grams_per_ml",
    "default_unit",
] as const;

export type MergePairPickField = (typeof MERGE_PAIR_PICK_FIELDS)[number];

const MERGE_PICK_TO_FOOD_KEY: Record<
    MergePairPickField,
    keyof Food | "ledgerDefaultUnit"
> = {
    calories: "calories",
    protein_g: "proteinG",
    carbs_g: "carbsG",
    fat_g: "fatG",
    fiber_g: "fiberG",
    sugar_g: "sugarG",
    alcohol_g: "alcoholG",
    caffeine_mg: "caffeineMg",
    grams_per_each: "gramsPerEach",
    grams_per_ml: "gramsPerMl",
    default_unit: "ledgerDefaultUnit",
};
const MERGE_PICK_NUTRITION_WIRES = new Set<MergePairPickField>([
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
]);

function mergePickFieldsConflict(a: Food, b: Food): MergePairPickField[] {
    const out: MergePairPickField[] = [];
    const bothHaveNutrition = usualHasAnyNutrient(a) && usualHasAnyNutrient(b);
    for (const wire of MERGE_PAIR_PICK_FIELDS) {
        if (wire === "default_unit") {
            const ua = ledgerDefaultUnit(a);
            const ub = ledgerDefaultUnit(b);
            if (ua !== ub) out.push(wire);
            continue;
        }
        const key = MERGE_PICK_TO_FOOD_KEY[wire] as keyof Food;
        const va = a[key];
        const vb = b[key];
        if (MERGE_PICK_NUTRITION_WIRES.has(wire)) {
            if (bothHaveNutrition && va !== vb) out.push(wire);
            continue;
        }
        if (va != null && vb != null && va !== vb) out.push(wire);
    }
    return out;
}

export function foodPairMergeConflicts(a: Food, b: Food): MergePairPickField[] {
    return mergePickFieldsConflict(a, b);
}

function brandKeyForDuplicate(brand: string | null | undefined): string | null {
    return brand?.trim() ? brand.trim() : null;
}

function brandsConflict(a: Food, b: Food): boolean {
    const ba = brandKeyForDuplicate(a.brand);
    const bb = brandKeyForDuplicate(b.brand);
    return ba != null && bb != null && ba !== bb;
}

function tokenSetOf(food: Food): Set<string> {
    return new Set(foodNameTokens(food.name));
}

function isStrictSubset(small: Set<string>, large: Set<string>): boolean {
    if (small.size >= large.size) return false;
    for (const t of small) {
        if (!large.has(t)) return false;
    }
    return true;
}

function pairRule(
    a: Food,
    b: Food,
    setA: Set<string>,
    setB: Set<string>,
): PossibleDuplicateRule | null {
    if (setA.size === setB.size && setA.size > 0) {
        for (const t of setA) {
            if (!setB.has(t)) return null;
        }
        return "same_words";
    }
    const largeFood = setA.size > setB.size ? a : b;
    const smallSet = setA.size < setB.size ? setA : setB;
    const largeSet = setA.size < setB.size ? setB : setA;
    if (!isStrictSubset(smallSet, largeSet)) return null;
    if (brandKeyForDuplicate(largeFood.brand) != null) return null;
    return "contains_words";
}

/** Ordered pair key for deduping (`normalizePairIds` order). */
function possibleDuplicatePairKey(idA: string, idB: string): string {
    const { subjectId, relatedKey } =
        idA < idB
            ? { subjectId: idA, relatedKey: idB }
            : { subjectId: idB, relatedKey: idA };
    return `${subjectId}\0${relatedKey}`;
}
/** Pairs the merge job would auto-merge for the given reference counts. */
function jobAutoMergedPairKeys(
    foods: readonly Food[],
    refCounts: ReadonlyMap<string, number>,
    aliases: ReadonlyMap<string, string[]>,
): Set<string> {
    const { merges } = duplicatePairs(foods, refCounts, aliases);
    const parent = new Map<string, string>();
    const find = (id: string): string => {
        let p = parent.get(id) ?? id;
        if (p !== id) {
            p = find(p);
            parent.set(id, p);
        }
        return p;
    };
    const union = (a: string, b: string) => {
        const ra = find(a);
        const rb = find(b);
        if (ra !== rb) parent.set(rb, ra);
    };
    for (const m of merges) {
        union(m.keep.id, m.drop.id);
    }
    const clusterIds = new Map<string, string[]>();
    for (const m of merges) {
        for (const id of [m.keep.id, m.drop.id]) {
            const root = find(id);
            const list = clusterIds.get(root) ?? [];
            if (!list.includes(id)) list.push(id);
            clusterIds.set(root, list);
        }
    }
    const keys = new Set<string>();
    for (const ids of clusterIds.values()) {
        for (let i = 0; i < ids.length; i++) {
            for (let j = i + 1; j < ids.length; j++) {
                keys.add(possibleDuplicatePairKey(ids[i]!, ids[j]!));
            }
        }
    }
    return keys;
}

function pairDismissed(
    idA: string,
    idB: string,
    dismissed: ReadonlySet<string>,
): boolean {
    const key = lookupDismissalKey("food.possible_duplicate", "food", idA, idB);
    return dismissed.has(dismissalKeyString(key));
}

export function possibleDuplicates(
    foods: readonly Food[],
    aliases: ReadonlyMap<string, string[]>,
    barcodedIds: ReadonlySet<string>,
    dismissed: ReadonlySet<string>,
    refCounts: ReadonlyMap<string, number> = new Map(),
): PossibleDuplicatePair[] {
    const jobMerged = jobAutoMergedPairKeys(foods, refCounts, aliases);
    const tokenSets = new Map<string, Set<string>>();
    for (const row of foods) {
        if (row.archivedAt == null) {
            tokenSets.set(row.id, tokenSetOf(row));
        }
    }
    const candidates = foods.filter(
        (row) =>
            row.archivedAt == null &&
            row.genericFoodId == null &&
            !barcodedIds.has(row.id) &&
            !row.offSourceId &&
            (tokenSets.get(row.id)?.size ?? 0) > 0,
    );

    const buckets = new Map<string, Food[]>();
    for (const food of candidates) {
        const tokens = tokenSets.get(food.id)!;
        for (const token of tokens) {
            const key = `${food.householdId}\0${food.kind}\0${token}`;
            const list = buckets.get(key);
            if (list) list.push(food);
            else buckets.set(key, [food]);
        }
    }

    const seen = new Set<string>();
    const pairs: PossibleDuplicatePair[] = [];

    for (const b of candidates) {
        const bTokens = tokenSets.get(b.id)!;
        let rarestToken: string | null = null;
        let rarestSize = Number.POSITIVE_INFINITY;
        for (const token of bTokens) {
            const key = `${b.householdId}\0${b.kind}\0${token}`;
            const size = buckets.get(key)?.length ?? 0;
            if (size < rarestSize) {
                rarestSize = size;
                rarestToken = token;
            }
        }
        if (rarestToken == null) continue;
        const bucket =
            buckets.get(`${b.householdId}\0${b.kind}\0${rarestToken}`) ?? [];
        for (const a of bucket) {
            if (a.id === b.id) continue;
            if (a.kind !== b.kind || a.householdId !== b.householdId) continue;
            const aTokens = tokenSets.get(a.id)!;
            if (![...bTokens].every((t) => aTokens.has(t))) continue;
            const rule = pairRule(a, b, aTokens, bTokens);
            if (!rule) continue;
            if (brandsConflict(a, b)) continue;
            const subjectId = a.id < b.id ? a.id : b.id;
            const relatedId = a.id < b.id ? b.id : a.id;
            const key = possibleDuplicatePairKey(subjectId, relatedId);
            if (seen.has(key)) continue;
            if (jobMerged.has(key)) continue;
            if (pairDismissed(subjectId, relatedId, dismissed)) continue;
            seen.add(key);
            const subject = subjectId === a.id ? a : b;
            const related = relatedId === a.id ? a : b;
            pairs.push({ subject, related, rule });
        }
    }

    pairs.sort((p, q) => {
        const bySub = p.subject.name.localeCompare(q.subject.name);
        if (bySub !== 0) return bySub;
        const byRel = p.related.name.localeCompare(q.related.name);
        if (byRel !== 0) return byRel;
        const byIds = p.subject.id.localeCompare(q.subject.id);
        if (byIds !== 0) return byIds;
        return p.related.id.localeCompare(q.related.id);
    });
    return pairs;
}
function rowTextArray(value: unknown): string[] | null {
    if (value == null) return null;
    if (!Array.isArray(value)) return null;
    return value.map((item) => String(item));
}

function rowQualityTimestamp(value: unknown): string | null {
    if (value == null) return null;
    if (value instanceof Date) return value.toISOString();
    const s = String(value);
    return s.trim() ? s : null;
}

function gradeFromRow(value: unknown): FoodQuality["nutriscoreGrade"] {
    if (value == null) return null;
    const g = String(value).trim().toLowerCase();
    if (g === "a" || g === "b" || g === "c" || g === "d" || g === "e") return g;
    return null;
}

function ecoscoreFromRow(value: unknown): FoodQuality["ecoscoreGrade"] {
    if (value == null) return null;
    const g = String(value).trim().toLowerCase();
    if (
        g === "a-plus" ||
        g === "a" ||
        g === "b" ||
        g === "c" ||
        g === "d" ||
        g === "e" ||
        g === "f"
    ) {
        return g;
    }
    return null;
}

function novaFromRow(value: unknown): FoodQuality["novaGroup"] {
    if (value == null) return null;
    const n = Number(value);
    return n === 1 || n === 2 || n === 3 || n === 4 ? n : null;
}

function offQualityFromRow(row: {
    nutriscore_grade: unknown;
    nova_group: unknown;
    ecoscore_grade: unknown;
    additives_tags: unknown;
    allergens_tags: unknown;
    traces_tags: unknown;
    ingredients_analysis_tags: unknown;
    labels_tags: unknown;
    off_quality_fetched_at: unknown;
}): FoodQuality | null {
    const fetchedAt = rowQualityTimestamp(row.off_quality_fetched_at);
    if (fetchedAt == null) return null;
    const additiveTags = rowTextArray(row.additives_tags);
    return {
        nutriscoreGrade: gradeFromRow(row.nutriscore_grade),
        novaGroup: novaFromRow(row.nova_group),
        ecoscoreGrade: ecoscoreFromRow(row.ecoscore_grade),
        additives:
            additiveTags == null
                ? null
                : additiveTags.map((tag) => ({
                      tag,
                      risk: additiveRisk(tag),
                  })),
        allergensTags: rowTextArray(row.allergens_tags),
        tracesTags: rowTextArray(row.traces_tags),
        ingredientsAnalysisTags: rowTextArray(row.ingredients_analysis_tags),
        labelsTags: rowTextArray(row.labels_tags),
        fetchedAt,
    };
}
function servingFromRow(row: {
    serving_label?: unknown;
    serving_amount?: unknown;
    serving_unit?: unknown;
}): FoodServing | null {
    const amount =
        row.serving_amount == null ? NaN : Number(row.serving_amount);
    const unit = row.serving_unit;
    if (!(amount > 0) || (unit !== "g" && unit !== "ml")) return null;
    const label =
        typeof row.serving_label === "string" && row.serving_label.trim()
            ? row.serving_label
            : `${amount} ${unit}`;
    return { label, amount, unit };
}

function timestampFromRow(value: unknown): string | null {
    if (value instanceof Date) return value.toISOString();
    return typeof value === "string" && value ? value : null;
}

export function foodFromRow(row: {
    id: unknown;
    household_id: unknown;
    kind: unknown;
    name: unknown;
    normalized_name: unknown;
    brand: unknown;
    default_unit: unknown;
    grams_per_each: unknown;
    grams_per_ml: unknown;
    serving_label?: unknown;
    serving_amount?: unknown;
    serving_unit?: unknown;
    nutrition_basis?: unknown;
    calories: unknown;
    protein_g: unknown;
    carbs_g: unknown;
    fat_g: unknown;
    fiber_g: unknown;
    sugar_g: unknown;
    saturated_fat_g?: unknown;
    alcohol_g: unknown;
    caffeine_mg: unknown;
    nutrition_source: unknown;
    off_nutrient_levels?: unknown;
    allergens: unknown;
    off_source_id: unknown;
    generic_food_id: unknown;
    usual_product_id: unknown;
    usual_store_id: unknown;
    usual_amount: unknown;
    usual_unit: unknown;
    restock_schedule?: unknown;
    restock_every_weeks?: unknown;
    restock_paused?: unknown;
    restock_when_low?: unknown;
    restock_low_level?: unknown;
    last_restocked_on?: unknown;
    usual_added_at?: unknown;
    nutriscore_grade?: unknown;
    nova_group?: unknown;
    ecoscore_grade?: unknown;
    additives_tags?: unknown;
    allergens_tags?: unknown;
    traces_tags?: unknown;
    ingredients_analysis_tags?: unknown;
    labels_tags?: unknown;
    off_quality_fetched_at?: unknown;
    created_by: unknown;
    archived_at: unknown;
    created_at: unknown;
    updated_at: unknown;
}): Food {
    const kind = row.kind === "supply" ? "supply" : "food";
    const source = row.nutrition_source;
    const nutritionSource: NutritionSource | null =
        source === "openfoodfacts" ||
        source === "manual" ||
        source === "estimate" ||
        source === "recipe"
            ? source
            : null;
    const usualAmt =
        row.usual_amount != null &&
        row.usual_unit != null &&
        String(row.usual_unit).trim() !== ""
            ? Number(row.usual_amount)
            : null;
    const usualUnit =
        usualAmt != null && Number.isFinite(usualAmt) && usualAmt > 0
            ? String(row.usual_unit).trim()
            : null;
    const usualAmount: UsualAmount | null =
        usualAmt != null &&
        usualUnit != null &&
        Number.isFinite(usualAmt) &&
        usualAmt > 0
            ? { amount: usualAmt, unit: usualUnit }
            : null;
    return {
        id: String(row.id),
        householdId: String(row.household_id),
        kind,
        name: String(row.name),
        normalizedName: String(row.normalized_name),
        brand: typeof row.brand === "string" && row.brand ? row.brand : null,
        defaultUnit: String(row.default_unit ?? "g"),
        gramsPerEach:
            row.grams_per_each == null ? null : Number(row.grams_per_each),
        gramsPerMl: row.grams_per_ml == null ? null : Number(row.grams_per_ml),
        serving: servingFromRow(row),
        nutritionBasis:
            row.nutrition_basis === "100g" || row.nutrition_basis === "100ml"
                ? row.nutrition_basis
                : null,
        calories: row.calories == null ? null : Number(row.calories),
        proteinG: row.protein_g == null ? null : Number(row.protein_g),
        carbsG: row.carbs_g == null ? null : Number(row.carbs_g),
        fatG: row.fat_g == null ? null : Number(row.fat_g),
        fiberG: row.fiber_g == null ? null : Number(row.fiber_g),
        sugarG: row.sugar_g == null ? null : Number(row.sugar_g),
        saturatedFatG:
            row.saturated_fat_g == null ? null : Number(row.saturated_fat_g),
        alcoholG: row.alcohol_g == null ? null : Number(row.alcohol_g),
        caffeineMg: row.caffeine_mg == null ? null : Number(row.caffeine_mg),
        nutritionSource,
        offNutrientLevels: offNutrientLevelsFromRow(row.off_nutrient_levels),
        allergens: Array.isArray(row.allergens)
            ? row.allergens.map((item) => String(item))
            : [],
        offSourceId:
            typeof row.off_source_id === "string" && row.off_source_id
                ? row.off_source_id
                : null,
        genericFoodId:
            typeof row.generic_food_id === "string" && row.generic_food_id
                ? row.generic_food_id
                : null,
        usualProductId:
            typeof row.usual_product_id === "string" && row.usual_product_id
                ? row.usual_product_id
                : null,
        usualStoreId:
            typeof row.usual_store_id === "string" && row.usual_store_id
                ? row.usual_store_id
                : null,
        usualAmount,
        ...usualScheduleFromRow(row),
        usualAddedAt: timestampFromRow(row.usual_added_at),
        offQuality: offQualityFromRow({
            nutriscore_grade: row.nutriscore_grade ?? null,
            nova_group: row.nova_group ?? null,
            ecoscore_grade: row.ecoscore_grade ?? null,
            additives_tags: row.additives_tags ?? null,
            allergens_tags: row.allergens_tags ?? null,
            traces_tags: row.traces_tags ?? null,
            ingredients_analysis_tags: row.ingredients_analysis_tags ?? null,
            labels_tags: row.labels_tags ?? null,
            off_quality_fetched_at: row.off_quality_fetched_at ?? null,
        }),
        createdBy:
            typeof row.created_by === "string" && row.created_by
                ? row.created_by
                : null,
        archivedAt:
            typeof row.archived_at === "string" && row.archived_at
                ? row.archived_at
                : null,
        createdAt: String(row.created_at ?? ""),
        updatedAt: String(row.updated_at ?? ""),
    };
}
// "Did you mean" at web entry: the view model for the question and the
// alias a chosen candidate can remember (CLN-5).

export type DidYouMeanView = {
    name: string;
    heading: string;
    candidates: { foodId: string; label: string }[];
    aliasLabel: string;
    newFoodLabel: string;
    hiddenFields: Record<string, string>;
};

const HIDDEN_OMIT = new Set([
    "food_id",
    "new_food",
    "remember_alias",
    "confirm_allergen",
]);

function candidateLabel(name: string, brand: string | null): string {
    return brand ? `${brand} · ${name}` : name;
}

export function didYouMeanView(
    entry: SimilarFoodsEntry,
    fields: Record<string, string>,
): DidYouMeanView {
    const hiddenFields: Record<string, string> = {};
    for (const [key, value] of Object.entries(fields)) {
        if (HIDDEN_OMIT.has(key) || value === "") continue;
        hiddenFields[key] = value;
    }
    hiddenFields.alias_name = entry.name;

    const candidates = entry.candidates
        .slice(0, SIMILAR_FOODS_LIMIT)
        .map((row) => ({
            foodId: row.food.id,
            label: candidateLabel(row.food.name, row.food.brand),
        }));

    const heading =
        candidates.length === 1
            ? `Did you mean ${candidates[0]!.label}?`
            : "Did you mean one of these?";

    const aliasLabel =
        candidates.length === 1
            ? `Remember ${entry.name} as another name for ${candidates[0]!.label}`
            : `Remember ${entry.name} as another name for the food you pick`;

    const newFoodLabel = `Add ${entry.name} as a new food`;

    return {
        name: entry.name,
        heading,
        candidates,
        aliasLabel,
        newFoodLabel,
        hiddenFields,
    };
}
