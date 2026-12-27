import { matchFoodsByWords, type Food } from "./foods.js";
import type { LogBasis, LogServing } from "./log-macro-format.js";

export type LogSearchGroupKind =
    "food" | "recipe" | "history" | "stock" | "off";

const GROUP_ORDER: LogSearchGroupKind[] = [
    "food",
    "recipe",
    "history",
    "stock",
    "off",
];

export type LogSearchSourceItem = {
    kind: LogSearchGroupKind;
    id: string;
    name: string;
    brand?: string | null;
    food_id?: string | null;
    recipe_id?: string | null;
    kcal_per_100g?: number | null;
    protein_per_100g?: number | null;
    carbs_per_100g?: number | null;
    fat_per_100g?: number | null;
    /** What the per-100 columns are per; null or missing is 100 g. */
    basis?: LogBasis | null;
    /** The pack serving, when the food lists one. */
    serving?: LogServing | null;
    /** The numbers are one serving's (a quick-logged food): only "each" scales them. */
    per_serving?: boolean | null;
    /** Per-portion macros for recipes. */
    kcal_per_portion?: number | null;
    protein_g_per_portion?: number | null;
    carbs_g_per_portion?: number | null;
    fat_g_per_portion?: number | null;
    /** Meal total kcal for history rows (not per 100 g). */
    meal_kcal?: number | null;
    /** History rows: the logged meal, so a multi-item or free-text log can be logged again whole. */
    meal_id?: string | null;
    /** History rows: the food a quick log made, while it is live and still marked. */
    quick_food_id?: string | null;
    /** Fridge quantity on hand, for the row subtitle only (never a log amount). */
    stock_amount?: number | null;
    stock_unit?: string | null;
    amount?: number | null;
    unit?: string | null;
    barcode?: string | null;
    source: string;
    grams_per_each?: number | null;
    grams_per_ml?: number | null;
    logged_at?: string | null;
    /** Household / OFF product score 0–100 when scored. */
    product_score?: number | null;
    /** Recipes only: an unverified recipe cannot be logged. */
    verification?: "verified" | "unverified" | null;
};

export type LogSearchSources = Partial<
    Record<LogSearchGroupKind, LogSearchSourceItem[]>
>;

export type LogSearchResultItem = {
    id: string;
    name: string;
    brand?: string | null;
    food_id?: string | null;
    recipe_id?: string | null;
    kcal_per_100g?: number | null;
    protein_per_100g?: number | null;
    carbs_per_100g?: number | null;
    fat_per_100g?: number | null;
    grams_per_ml?: number | null;
    grams_per_each?: number | null;
    basis?: LogBasis | null;
    serving?: LogServing | null;
    per_serving?: boolean | null;
    /** Per-portion macros for recipes (and history meal totals in kcal). */
    kcal?: number | null;
    protein_g?: number | null;
    carbs_g?: number | null;
    fat_g?: number | null;
    amount?: number | null;
    unit?: string | null;
    unit_hints: string[];
    source: string;
    barcode?: string | null;
    /** Meal total kcal for history row subtitles only. */
    meal_kcal?: number | null;
    /** History rows: the logged meal's id. */
    meal_id?: string | null;
    /** History rows: the food a quick log made, while it is live and still marked. */
    quick_food_id?: string | null;
    /** Fridge quantity on hand, for the row subtitle only (never a log amount). */
    stock_amount?: number | null;
    stock_unit?: string | null;
    product_score?: number | null;
    /** The app path the row opens when it is tapped. */
    open: string;
    /** Whether the row can be logged; a row that cannot has no add button. */
    loggable: boolean;
};

export type LogSearchResult = {
    groups: Array<{
        kind: LogSearchGroupKind;
        items: LogSearchResultItem[];
    }>;
};

/**
 * Recipes and fridge stock arrive as whole lists; they are matched here with
 * the same word matcher as household foods (plurals, word order, a prefix on
 * the last word), and ranked the same way.
 */
const MATCHED_HERE: ReadonlySet<LogSearchGroupKind> = new Set([
    "recipe",
    "stock",
]);

function matchByWords(
    query: string,
    items: LogSearchSourceItem[],
): LogSearchSourceItem[] {
    const byId = new Map(items.map((item) => [item.id, item]));
    const rows = items.map((item) => ({
        id: item.id,
        name: item.name,
        brand: item.brand ?? null,
        archivedAt: null,
    }));
    return matchFoodsByWords(query, rows, new Map()).map((row) =>
        byId.get(row.id)!,
    );
}

/**
 * First local date of the empty-query history window: `days` calendar days
 * before local `today` (YYYY-MM-DD), so the window is the same length on
 * either side of a DST change.
 */
export function recentHistoryStart(today: string, days: number): string {
    const d = new Date(`${today}T00:00:00Z`);
    d.setUTCDate(d.getUTCDate() - days);
    return d.toISOString().slice(0, 10);
}

type LogFactorsFood = Pick<
    Food,
    "gramsPerEach" | "gramsPerMl" | "nutritionBasis" | "serving" | "perServing"
>;

/**
 * What a food's unit chips and per-100 maths depend on. A per-100 g food has
 * no `basis` here (null reads as per 100 g), so its items are unchanged.
 */
export function foodLogFactors(food: LogFactorsFood | null | undefined) {
    // One serving's numbers have no weight, density or pack serving to offer:
    // the mark alone says how the amount reads.
    if (food?.perServing) {
        return {
            grams_per_each: null,
            grams_per_ml: null,
            per_serving: true as const,
        };
    }
    return {
        grams_per_each: food?.gramsPerEach ?? null,
        grams_per_ml: food?.gramsPerMl ?? null,
        ...(food?.nutritionBasis === "100ml"
            ? { basis: "100ml" as const }
            : {}),
        ...(food?.serving ? { serving: food.serving } : {}),
    };
}

export function unitHintsForLog(
    factors: {
        grams_per_each?: number | null;
        grams_per_ml?: number | null;
        basis?: LogBasis | null;
        serving?: LogServing | null;
        per_serving?: boolean | null;
    },
    opts: { recipe?: boolean } = {},
): string[] {
    if (opts.recipe) return ["portion"];
    // One serving's numbers have no weight, so count is the only unit.
    if (factors.per_serving) return ["each"];
    const density = factors.grams_per_ml != null && factors.grams_per_ml > 0;
    const perMl = factors.basis === "100ml";
    // A per-100 ml food is measured in ml whatever its density; a per-100 g
    // one offers ml only when a density turns it into grams.
    // A per-100 ml food is measured in ml whatever its density. Mass and
    // count turn into ml only through its density (grams ÷ grams_per_ml), so
    // g and each are offered only when it has one. A per-100 g food offers
    // ml the other way round, only with a density.
    const hints = perMl ? ["ml"] : ["g"];
    if (perMl && density) hints.push("g");
    if (!perMl && density) hints.push("ml");
    if (
        factors.grams_per_each != null &&
        factors.grams_per_each > 0 &&
        (!perMl || density)
    ) {
        hints.push("each");
    }
    // The pack serving leads, when its unit resolves for this food.
    const serving = factors.serving;
    if (
        serving != null &&
        serving.amount > 0 &&
        (perMl
            ? serving.unit === "ml" || density
            : serving.unit === "g" || density)
    ) {
        hints.unshift("portion");
    }
    return hints;
}

function historyUnitHints(item: LogSearchSourceItem): string[] {
    if (item.recipe_id) return ["portion"];
    if (item.food_id != null && item.amount != null) {
        return unitHintsForLog(item);
    }
    return [];
}

/**
 * Where a row opens and whether it can be logged, by kind. A food, product
 * and recipe open their own page; a past meal opens the log form prefilled
 * from it; a fridge item opens its sheet; an Open Food Facts row opens by
 * barcode. A row is loggable when something can stand behind a meal line: a
 * food, a verified recipe, a past meal, or a barcode.
 */
function openTarget(item: LogSearchSourceItem): {
    open: string;
    loggable: boolean;
} {
    const seg = encodeURIComponent;
    switch (item.kind) {
        case "food":
            return {
                open: `/foods/${seg(item.food_id ?? item.id)}`,
                loggable: true,
            };
        case "recipe":
            return {
                open: `/recipes/${seg(item.recipe_id ?? item.id)}`,
                loggable: item.verification !== "unverified",
            };
        case "history":
            return {
                open: `/?log=meal:${seg(item.meal_id ?? item.id)}`,
                loggable: true,
            };
        case "stock":
            return {
                open: `/kitchen/fridge?item=${seg(item.id)}`,
                loggable: !!item.food_id?.trim(),
            };
        case "off": {
            const code = item.barcode?.trim();
            return code
                ? { open: `/foods/by-barcode/${seg(code)}`, loggable: true }
                : { open: "/foods", loggable: false };
        }
    }
}

function toResultItem(item: LogSearchSourceItem): LogSearchResultItem {
    const unit_hints =
        item.kind === "history"
            ? historyUnitHints(item)
            : unitHintsForLog(item, { recipe: item.kind === "recipe" });
    const out: LogSearchResultItem = {
        id: item.id,
        name: item.name,
        unit_hints,
        source: item.source,
        ...openTarget(item),
    };
    if (item.brand != null) out.brand = item.brand;
    if (item.food_id != null) out.food_id = item.food_id;
    if (item.recipe_id != null) out.recipe_id = item.recipe_id;
    if (item.kcal_per_100g != null) out.kcal_per_100g = item.kcal_per_100g;
    if (item.protein_per_100g != null)
        out.protein_per_100g = item.protein_per_100g;
    if (item.carbs_per_100g != null) out.carbs_per_100g = item.carbs_per_100g;
    if (item.fat_per_100g != null) out.fat_per_100g = item.fat_per_100g;
    if (item.basis != null) out.basis = item.basis;
    if (item.serving != null) out.serving = item.serving;
    if (item.per_serving) out.per_serving = true;
    if (item.grams_per_ml != null) out.grams_per_ml = item.grams_per_ml;
    if (item.grams_per_each != null) out.grams_per_each = item.grams_per_each;
    if (item.kcal_per_portion != null) out.kcal = item.kcal_per_portion;
    if (item.protein_g_per_portion != null)
        out.protein_g = item.protein_g_per_portion;
    if (item.carbs_g_per_portion != null)
        out.carbs_g = item.carbs_g_per_portion;
    if (item.fat_g_per_portion != null) out.fat_g = item.fat_g_per_portion;
    if (item.meal_kcal != null) out.meal_kcal = item.meal_kcal;
    if (item.meal_id != null) out.meal_id = item.meal_id;
    if (item.quick_food_id != null) out.quick_food_id = item.quick_food_id;
    if (item.stock_amount != null) out.stock_amount = item.stock_amount;
    if (item.stock_unit != null) out.stock_unit = item.stock_unit;
    if (item.amount != null) out.amount = item.amount;
    if (item.unit != null) out.unit = item.unit;
    if (item.barcode != null) out.barcode = item.barcode;
    if (item.product_score != null) out.product_score = item.product_score;
    return out;
}

/**
 * A quick-logged food is listed once, as its newest logged row, however often
 * it was logged: the api names the food on each of its meals while that food
 * is live and still marked. Rows of a food with no mark (or no quick log) are
 * all kept, in the order they came.
 */
function newestQuickLogOnly(
    items: LogSearchSourceItem[],
): LogSearchSourceItem[] {
    const newest = new Map<string, LogSearchSourceItem>();
    for (const item of items) {
        const food = item.quick_food_id?.trim();
        if (!food) continue;
        const held = newest.get(food);
        if ((item.logged_at ?? "") > (held?.logged_at ?? "") || !held) {
            newest.set(food, item);
        }
    }
    return items.filter((item) => {
        const food = item.quick_food_id?.trim();
        return !food || newest.get(food) === item;
    });
}

/**
 * Groups come out in `GROUP_ORDER`. Household foods, meal history and Open
 * Food Facts arrive already matched and ranked by their own search (aliases,
 * meal text, OFF), so their order is kept and nothing is dropped; recipes and
 * stock are matched here. When the same `food_id` appears in more than one
 * group, the earliest group keeps it (food before stock, etc.).
 */
export function mergeLogResults(
    sources: LogSearchSources,
    query: string,
): LogSearchResult {
    const trimmed = query.trim();
    const seenFoodIds = new Set<string>();
    const groups: LogSearchResult["groups"] = [];

    if (!trimmed) {
        const history = sources.history ?? [];
        const sorted = [...history].sort((a, b) =>
            (b.logged_at ?? "").localeCompare(a.logged_at ?? ""),
        );
        if (sorted.length > 0) {
            groups.push({
                kind: "history",
                items: newestQuickLogOnly(sorted).map(toResultItem),
            });
        }
        return { groups };
    }

    for (const kind of GROUP_ORDER) {
        const raw = sources[kind];
        if (!raw?.length) continue;
        const items = MATCHED_HERE.has(kind) ? matchByWords(trimmed, raw) : raw;
        if (items.length === 0) continue;
        const kept: LogSearchSourceItem[] = [];
        for (const item of kind === "history"
            ? newestQuickLogOnly(items)
            : items) {
            const fid = item.food_id?.trim();
            if (fid) {
                if (seenFoodIds.has(fid)) continue;
                seenFoodIds.add(fid);
            }
            kept.push(item);
        }
        if (kept.length === 0) continue;
        groups.push({ kind, items: kept.map(toResultItem) });
    }

    return { groups };
}

/** Household hit count across every non-OFF group (for OFF gating). */
export function householdLogSearchCount(result: LogSearchResult): number {
    let n = 0;
    for (const group of result.groups) {
        if (group.kind === "off") continue;
        n += group.items.length;
    }
    return n;
}
