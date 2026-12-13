import { Hono, type Context } from "hono";
import type { ApiSchemas } from "@foodable/contract";
import type { FoodResult } from "../../view/lib/food-result.js";
import type { Meal } from "../../view/lib/nutrition.js";
import {
    catalogNutritionFromOff,
    matchFoodsByWords,
    servingFromOff,
    type Food,
} from "../../view/lib/foods.js";
import { listFridge } from "../../view/lib/fridge.js";
import {
    getRecipeView,
    listRecipes,
    macrosForPerson,
    type RecipeReads,
} from "../../view/lib/recipes.js";
import {
    householdLogSearchCount,
    mergeLogResults,
    type LogSearchGroupKind,
    type LogSearchResult,
    type LogSearchSourceItem,
    type LogSearchSources,
} from "../../view/lib/log-search.js";
import {
    MealItemsError,
    recentLogDistinctKey,
    type MealItemSpec,
} from "../../view/lib/meals.js";
import { now as clockNow } from "../../view/lib/clock.js";
import { dateInTz, formatLocalDateTime } from "../../view/lib/tz.js";
import { nutritionScaleAmount } from "../../view/lib/food-quantity.js";
import { resolvePortion } from "../../view/lib/log-macro-format.js";
import { foodLogFactors, unitHintsForLog } from "../../view/lib/log-search.js";
import {
    foodDisplayScore,
    offHitDisplayScore,
} from "../../view/lib/product-screen.js";
import type { ScoreWeights } from "../../view/lib/product-score.js";
import { MAX_CALORIES, MAX_MACRO_G } from "../../view/lib/nutrition.js";
import {
    formatWeight,
    fromGrams,
    isPlausibleWeightGrams,
    isWeightUnit,
    pickWriteUnit,
    toGrams as weightToGrams,
    type WeightUnit,
} from "../../view/lib/units.js";
import {
    ApiCallError,
    firstErrorMessage,
    refusedRequestField,
    unwrap,
    webApi,
} from "../api.js";
import {
    formAmount,
    formOptionalNumber,
    formText,
    waterAmountOf,
} from "../form.js";
import { redirectWithToast } from "../components/toast.js";
import { renderDashboardPage } from "../loaders.js";
import {
    FD_LOG_POST,
    FD_LOG_QUICK_POST,
    FD_LOG_WATER_POST,
    FD_LOG_WEIGHT_POST,
    type LogAmountPrefill,
    type QuickCaloriesPrefill,
    type WeighInPrefill,
} from "../pages/v2/log-sheet.js";
import { safeReturnPath } from "../usual-products-path.js";
import { viewerFlagsFor } from "../attention.js";
import { apiProfile } from "../settings-api.js";
import { requireMember, siteMember } from "../middleware.js";
import { rowId } from "../kitchen-api.js";
import { copyYesterdaySlot } from "./log-relog.js";
import { catalogOf, fridgeOf, scoreSettingsOf } from "../../view/kitchen.js";
import {
    foodsReader,
    fridgeReader,
    recipeSetOf,
    recipesReader,
} from "../../view/recipes.js";

export const logRoutes = new Hono();

const DEFAULT_LIMIT = 20;
const MAX_LIMIT = 50;

type LogSearchPage = ApiSchemas["LogSearchPage"];
type ApiMeal = ApiSchemas["MealRow"] | ApiSchemas["MealOut"];

/** An api meal as the pure log functions read it. */
function mealOf(row: ApiMeal): Meal {
    return row as unknown as Meal;
}

function parseLimit(raw: string | undefined): number {
    const n = Number.parseInt(raw ?? "", 10);
    if (!Number.isFinite(n) || n < 1) return DEFAULT_LIMIT;
    return Math.min(n, MAX_LIMIT);
}

function trimSources(result: LogSearchResult, limit: number): LogSearchResult {
    let remaining = limit;
    const groups = [];
    for (const group of result.groups) {
        if (remaining <= 0) break;
        const items = group.items.slice(0, remaining);
        remaining -= items.length;
        if (items.length > 0) groups.push({ kind: group.kind, items });
    }
    return { groups };
}

function historyItemFromMeal(
    meal: Meal,
    foodsById: Map<string, Food>,
    weights: ScoreWeights,
): LogSearchSourceItem {
    const items = meal.items ?? [];
    const base: LogSearchSourceItem = {
        kind: "history",
        id: meal.id,
        meal_id: meal.id,
        name: meal.description,
        source: "meal",
        logged_at: meal.logged_at,
        meal_kcal: meal.calories,
    };
    if (items.length !== 1) {
        return base;
    }
    const line = items[0]!;
    if (line.recipe_id) {
        return {
            ...base,
            recipe_id: line.recipe_id,
            amount: line.amount,
            unit: line.unit,
            grams_per_each: null,
            grams_per_ml: null,
            kcal_per_portion: line.calories ?? null,
            protein_g_per_portion: line.protein_g ?? null,
            carbs_g_per_portion: line.carbs_g ?? null,
            fat_g_per_portion: line.fat_g ?? null,
        };
    }
    if (line.food_id) {
        const food = foodsById.get(line.food_id);
        const score = food ? foodDisplayScore(food, weights) : null;
        return {
            ...base,
            food_id: line.food_id,
            amount: line.amount,
            unit: line.unit,
            ...foodLogFactors(food),
            kcal_per_100g: food?.calories ?? null,
            protein_per_100g: food?.proteinG ?? null,
            carbs_per_100g: food?.carbsG ?? null,
            fat_per_100g: food?.fatG ?? null,
            ...(score != null ? { product_score: score } : {}),
        };
    }
    return base;
}

/** A recipe line's figures for one portion, from the base recipe (as TS read it). */
async function enrichHistoryItem(
    item: LogSearchSourceItem,
    householdId: string,
    userId: string,
    foodsById: Map<string, Food>,
    recipes: RecipeReads,
): Promise<LogSearchSourceItem> {
    if (item.recipe_id) {
        try {
            const view = await getRecipeView(
                recipes,
                householdId,
                item.recipe_id,
                userId,
            );
            const macros = macrosForPerson(
                view.ingredients,
                view.yieldPortions,
                1,
                foodsById,
            );
            return {
                ...item,
                kcal_per_portion: macros?.calories ?? null,
                protein_g_per_portion: macros?.protein_g ?? null,
                carbs_g_per_portion: macros?.carbs_g ?? null,
                fat_g_per_portion: macros?.fat_g ?? null,
            };
        } catch {
            return item;
        }
    }
    return item;
}

/**
 * `recentLogs` over the recent window the api read: newest first, one meal per
 * distinct food set (or text), `limit` of them.
 */
function recentDistinct(meals: readonly Meal[], limit: number): Meal[] {
    const sorted = meals
        .slice()
        .sort((a, b) => b.logged_at.localeCompare(a.logged_at));
    const seen = new Set<string>();
    const out: Meal[] = [];
    for (const meal of sorted) {
        const key = recentLogDistinctKey(meal);
        if (seen.has(key)) continue;
        seen.add(key);
        out.push(meal);
        if (out.length >= limit) break;
    }
    return out;
}

function offToSource(
    hit: FoodResult,
    weights: ScoreWeights,
): LogSearchSourceItem {
    const per100 = catalogNutritionFromOff(hit);
    const score = offHitDisplayScore(hit, weights);
    return {
        kind: "off",
        id: hit.source,
        name: hit.name,
        brand: hit.brand,
        barcode: hit.barcode,
        source: hit.source,
        // Only fresh hits carry per-100 values and say what they are per.
        ...(hit.per_100 != null && hit.nutrition_basis === "100ml"
            ? { basis: "100ml" as const }
            : {}),
        ...(servingFromOff(hit) ? { serving: servingFromOff(hit)! } : {}),
        kcal_per_100g: per100.calories,
        protein_per_100g: per100.proteinG,
        carbs_per_100g: per100.carbsG,
        fat_per_100g: per100.fatG,
        ...(score != null ? { product_score: score } : {}),
    };
}

/**
 * An OFF product whose barcode is already on a household food is that food:
 * the hit is dropped, and the food's id is returned so the caller can list the
 * household food even when its name did not match the query. A barcode on an
 * archived food (not in `activeFoodIds`) does not count: the household hid
 * that food, so the product is offered from Open Food Facts again.
 */
function splitOffByHouseholdBarcode(
    barcodeToFoodId: Readonly<Record<string, string>>,
    offHits: FoodResult[],
    activeFoodIds: ReadonlySet<string>,
): { kept: FoodResult[]; householdFoodIds: string[] } {
    const kept: FoodResult[] = [];
    const householdFoodIds: string[] = [];
    for (const hit of offHits) {
        const foodId = barcodeToFoodId[hit.barcode];
        if (foodId && activeFoodIds.has(foodId)) {
            if (!householdFoodIds.includes(foodId))
                householdFoodIds.push(foodId);
        } else {
            kept.push(hit);
        }
    }
    return { kept, householdFoodIds };
}

function foodToSource(row: Food, weights: ScoreWeights): LogSearchSourceItem {
    const score = foodDisplayScore(row, weights);
    return {
        kind: "food",
        id: row.id,
        name: row.name,
        food_id: row.id,
        brand: row.brand,
        source: "household",
        ...foodLogFactors(row),
        kcal_per_100g: row.calories,
        protein_per_100g: row.proteinG,
        carbs_per_100g: row.carbsG,
        fat_per_100g: row.fatG,
        ...(score != null ? { product_score: score } : {}),
    };
}

/**
 * The log search's groups (`buildLogSearchSources`) over the rows the api
 * read: history, the household's foods matching the words, its saved recipes
 * (one portion of the base recipe each) and what is in the fridge.
 */
export async function logSearchSourcesOf(input: {
    page: LogSearchPage;
    householdId: string;
    userId: string;
    query: string;
    limit: number;
}): Promise<{
    sources: LogSearchSources;
    foodsById: Map<string, Food>;
    /** The viewer's weights: every score badge in these results uses them. */
    weights: ScoreWeights;
}> {
    const { page, householdId, userId, query } = input;
    const { weights } = scoreSettingsOf(page.score);
    const catalog = catalogOf(page.foods);
    const listed = catalog.foods;
    const foodsById = new Map(listed.map((row) => [row.id, row]));
    const recipes = recipesReader(recipeSetOf(page.recipes));
    const meals = page.history.map(mealOf);
    const picked = page.recent ? recentDistinct(meals, input.limit) : meals;
    const history = await Promise.all(
        picked
            .map((meal) => historyItemFromMeal(meal, foodsById, weights))
            .map((item) =>
                enrichHistoryItem(
                    item,
                    householdId,
                    userId,
                    foodsById,
                    recipes,
                ),
            ),
    );
    // An empty query shows recent meals only: nothing else to load.
    if (!query.trim()) {
        return { sources: { history }, foodsById, weights };
    }

    const aliasMap = await foodsReader(catalog).listAllAliases(householdId);
    const food = matchFoodsByWords(query, listed, aliasMap).map((row) =>
        foodToSource(row, weights),
    );

    const saved = await listRecipes(recipes, householdId);
    const recipe: LogSearchSourceItem[] = [];
    for (const row of saved) {
        const view = await getRecipeView(recipes, householdId, row.id, userId);
        const macros = view
            ? macrosForPerson(
                  view.ingredients,
                  view.yieldPortions,
                  1,
                  foodsById,
              )
            : null;
        recipe.push({
            kind: "recipe",
            id: row.id,
            recipe_id: row.id,
            name: row.name,
            source: "recipe",
            verification: row.verification,
            kcal_per_portion: macros?.calories ?? null,
            protein_g_per_portion: macros?.protein_g ?? null,
            carbs_g_per_portion: macros?.carbs_g ?? null,
            fat_g_per_portion: macros?.fat_g ?? null,
        });
    }

    const fridge = await listFridge(
        fridgeReader(fridgeOf(page.fridge)),
        householdId,
    );
    const stock: LogSearchSourceItem[] = [];
    for (const item of fridge.items) {
        const foodRow = item.foodId
            ? (foodsById.get(item.foodId) ?? null)
            : null;
        const score = foodRow ? foodDisplayScore(foodRow, weights) : null;
        stock.push({
            kind: "stock",
            id: item.id,
            name: foodRow?.name ?? item.displayName,
            food_id: item.foodId,
            brand: foodRow?.brand ?? null,
            source: "fridge",
            ...foodLogFactors(foodRow),
            kcal_per_100g: foodRow?.calories ?? null,
            protein_per_100g: foodRow?.proteinG ?? null,
            carbs_per_100g: foodRow?.carbsG ?? null,
            fat_per_100g: foodRow?.fatG ?? null,
            stock_amount: item.quantity.amount,
            stock_unit: item.quantity.unit,
            ...(score != null ? { product_score: score } : {}),
        });
    }

    return { sources: { food, recipe, history, stock }, foodsById, weights };
}

function countHouseholdHits(sources: LogSearchSources, query: string): number {
    return householdLogSearchCount(mergeLogResults(sources, query));
}

/** The limit an api 429 named ("Rate limit exceeded (30 requests …"). */
function limitOfRefusal(detail: string | null | undefined): string | null {
    const m = /\((\d+) requests per minute\)/.exec(detail ?? "");
    return m ? m[1]! : null;
}

logRoutes.get("/api/log/search", requireMember, async (c) => {
    const member = siteMember(c);
    // Postgres text cannot hold NUL; a typed-in one would fail the query.
    const q = (c.req.query("q") ?? "").replaceAll("\u0000", "");
    const limit = parseLimit(c.req.query("limit"));
    const online = c.req.query("online") === "1";

    let page: LogSearchPage | null;
    try {
        const view = await unwrap(
            webApi(c).GET("/api/v1/views/log-pages/search", {
                params: { query: { q, limit } },
            }),
        );
        page = view.page ?? null;
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 429) {
            const limitText = limitOfRefusal(err.detail);
            if (limitText) c.header("X-RateLimit-Limit", limitText);
            c.header("X-RateLimit-Remaining", "0");
            c.header("Retry-After", err.retryAfter ?? "60");
            return c.json(
                { error: "rate_limited", error_description: err.detail },
                429,
            );
        }
        throw err;
    }
    if (!page) return c.json({ groups: [] });
    c.header("X-RateLimit-Limit", String(page.rate_limit));
    c.header("X-RateLimit-Remaining", String(page.rate_remaining));

    const flags = await viewerFlagsFor(member);
    const offLookups = flags.offLookups === true;

    const built = await logSearchSourcesOf({
        page,
        householdId: member.householdId,
        userId: member.userId,
        query: q,
        limit,
    });
    let { sources } = built;

    let offHits: FoodResult[] = [];
    let barcodeFoodIds: Record<string, string> = {};
    if (offLookups && q.trim()) {
        const householdHits = countHouseholdHits(sources, q);
        if (online || householdHits < 5) {
            try {
                const off = await unwrap(
                    webApi(c).GET("/api/v1/views/log-pages/search/off", {
                        params: { query: { q: q.trim() } },
                    }),
                );
                offHits = off.hits as unknown as FoodResult[];
                barcodeFoodIds = off.barcode_food_ids;
            } catch {
                offHits = [];
            }
        }
    }

    if (offHits.length > 0) {
        const { kept, householdFoodIds } = splitOffByHouseholdBarcode(
            barcodeFoodIds,
            offHits,
            new Set(built.foodsById.keys()),
        );
        const food = [...(sources.food ?? [])];
        const listed = new Set(food.map((item) => item.food_id));
        for (const id of householdFoodIds) {
            const row = built.foodsById.get(id);
            if (row && !listed.has(id)) {
                food.push(foodToSource(row, built.weights));
            }
        }
        sources = { ...sources, food };
        if (kept.length > 0)
            sources.off = kept.map((hit) => offToSource(hit, built.weights));
    }

    const merged = mergeLogResults(sources, q);
    return c.json(trimSources(merged, limit));
});

/** The rows a log prefill or a past meal's row reads: catalog, recipes, score. */
async function logRows(c: Context) {
    const api = webApi(c);
    const [foods, recipes, score] = await Promise.all([
        unwrap(api.GET("/api/v1/foods/food-rows")),
        unwrap(api.GET("/api/v1/recipes/recipe-rows")),
        unwrap(api.GET("/api/v1/foods/score-settings/me")),
    ]);
    const catalog = catalogOf(foods);
    return {
        foodsById: new Map(catalog.foods.map((row) => [row.id, row])),
        recipes: recipesReader(recipeSetOf(recipes)),
        weights: scoreSettingsOf(score).weights,
    };
}

/**
 * One past meal as a search row, for `/?log=meal:<id>`: the log form opens
 * prefilled from it exactly as it would from a history result. An id that is
 * no uuid names no meal; a meal that is not the viewer's own is not found.
 */
logRoutes.get("/api/log/meal/:id", requireMember, async (c) => {
    const member = siteMember(c);
    const id = c.req.param("id");
    let meal: Meal;
    try {
        meal = mealOf(
            await unwrap(
                webApi(c).GET("/api/v1/nutrition/meals/{meal_id}", {
                    params: { path: { meal_id: rowId(id) } },
                }),
            ),
        );
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 404) {
            return c.json({ error: "not_found" }, 404);
        }
        throw err;
    }
    const rows = await logRows(c);
    const item = await enrichHistoryItem(
        historyItemFromMeal(meal, rows.foodsById, rows.weights),
        member.householdId,
        member.userId,
        rows.foodsById,
        rows.recipes,
    );
    return c.json(
        mergeLogResults({ history: [item] }, "").groups[0]!.items[0]!,
    );
});

export function logSearchGroupKinds(
    result: LogSearchResult,
): LogSearchGroupKind[] {
    return result.groups.map((g) => g.kind);
}

function parseMealType(
    raw: string,
): "breakfast" | "lunch" | "dinner" | "snack" {
    const t = raw.trim().toLowerCase();
    switch (t) {
        case "breakfast":
        case "lunch":
        case "dinner":
        case "snack":
            return t;
        default:
            throw new MealItemsError("Choose a meal type.");
    }
}

const AMOUNT_MAX_GRAM = 5000;
const AMOUNT_MAX_EACH = 50;
const AMOUNT_MAX_PORTION = 50;

function assertLogAmount(amount: number, unit: string): void {
    if (unit === "portion" && amount > AMOUNT_MAX_PORTION) {
        throw new MealItemsError(
            `Keep portions at ${AMOUNT_MAX_PORTION} or less.`,
        );
    }
    if (unit === "each" && amount > AMOUNT_MAX_EACH) {
        throw new MealItemsError(`Keep each at ${AMOUNT_MAX_EACH} or less.`);
    }
    if ((unit === "g" || unit === "ml") && amount > AMOUNT_MAX_GRAM) {
        throw new MealItemsError(`Keep ${unit} at ${AMOUNT_MAX_GRAM} or less.`);
    }
}

async function enrichAmountPrefill(
    c: Context,
    householdId: string,
    userId: string,
    prefill: LogAmountPrefill,
): Promise<LogAmountPrefill> {
    if (!prefill.recipe_id && !prefill.food_id?.trim()) return prefill;
    const rows = await logRows(c);
    if (prefill.recipe_id) {
        let view: Awaited<ReturnType<typeof getRecipeView>> | null = null;
        try {
            view = await getRecipeView(
                rows.recipes,
                householdId,
                prefill.recipe_id,
                userId,
            );
        } catch {
            view = null;
        }
        const macros = view
            ? macrosForPerson(
                  view.ingredients,
                  view.yieldPortions,
                  1,
                  rows.foodsById,
              )
            : null;
        return {
            ...prefill,
            name: view?.name ?? prefill.name,
            unit_hints: ["portion"],
            kcal_per_100g: macros?.calories ?? null,
            protein_per_100g: macros?.protein_g ?? null,
            carbs_per_100g: macros?.carbs_g ?? null,
            fat_per_100g: macros?.fat_g ?? null,
        };
    }
    const food = rows.foodsById.get(prefill.food_id!.trim());
    if (food) {
        return {
            ...prefill,
            name: food.name,
            unit_hints: unitHintsForLog(foodLogFactors(food)),
            kcal_per_100g: food.calories,
            protein_per_100g: food.proteinG,
            carbs_per_100g: food.carbsG,
            fat_per_100g: food.fatG,
            grams_per_ml: food.gramsPerMl,
            grams_per_each: food.gramsPerEach,
            basis: food.nutritionBasis === "100ml" ? "100ml" : null,
            serving: food.serving,
        };
    }
    return prefill;
}

type LogSheetRerender = Omit<
    import("../pages/v2/log-sheet.js").RenderLogSheetsOpts,
    "timezone"
>;

async function logSheetErrorPage(
    c: Context,
    sheet: LogSheetRerender,
): Promise<Response> {
    const page = await renderDashboardPage(c, undefined, undefined, sheet);
    return new Response(page.html, {
        status: page.status === 200 ? 400 : page.status,
        headers: { "content-type": "text/html; charset=utf-8" },
    });
}

async function logErrorPage(
    c: Context,
    error: string,
    prefill: LogAmountPrefill,
): Promise<Response> {
    // The error shows inside the reopened amount sheet only, not as a second
    // page-level banner too.
    const page = await renderDashboardPage(c, undefined, undefined, {
        amountOpenOnLoad: true,
        amountError: error,
        amount: prefill,
    });
    return new Response(page.html, {
        status: page.status === 200 ? 400 : page.status,
        headers: { "content-type": "text/html; charset=utf-8" },
    });
}

/**
 * The sentence a log sheet shows for a failure: its own words, an api
 * refusal's (409, 422, a lookup that failed), else `fallback`. A field the
 * api's request check refused (`body.description: Text cannot hold a NUL
 * character`) is the api's wording, not a sentence for a person: the sheet
 * says `fallback`. Anything else (401, 403, the api down) goes to the app's
 * handler.
 */
export function logRefusal(err: unknown, fallback: string): string {
    if (err instanceof MealItemsError) return err.message;
    if (err instanceof ApiCallError) {
        if (
            err.status === 404 ||
            err.status === 409 ||
            err.status === 422 ||
            err.code === "lookup_failed"
        ) {
            if (refusedRequestField(err)) return fallback;
            return err.detail ?? firstErrorMessage(err) ?? fallback;
        }
        throw err;
    }
    return err instanceof Error ? err.message : fallback;
}

/**
 * The item the log sheet writes, checked as the sheet checks it: an amount in
 * bounds, a unit the food can be logged in, a pack portion as its serving. A
 * barcode is the household's food for it (made from Open Food Facts when new).
 */
export async function buildLogWriteItem(
    c: Context,
    input: {
        foodId?: string;
        recipeId?: string;
        barcode?: string;
        amount: number;
        unit: string;
    },
): Promise<{ spec: MealItemSpec; name: string }> {
    const unit = input.unit.trim();
    if (!Number.isFinite(input.amount) || input.amount <= 0) {
        throw new MealItemsError("Enter an amount greater than zero.");
    }
    assertLogAmount(input.amount, unit);
    if (input.recipeId?.trim()) {
        if (unit !== "portion") {
            throw new MealItemsError("Recipes are logged in portions.");
        }
        return {
            spec: { recipeId: input.recipeId.trim(), portions: input.amount },
            name: "Recipe",
        };
    }
    let foodId = input.foodId?.trim();
    const barcode = input.barcode?.trim();
    if (!foodId && barcode) {
        const resolved = await unwrap(
            webApi(c).POST("/api/v1/foods/barcode-resolutions", {
                body: { barcode },
            }),
        );
        foodId = resolved.food_id;
    }
    if (!foodId) {
        throw new MealItemsError("Pick a food, recipe, or product to log.");
    }
    const foods = catalogOf(
        await unwrap(webApi(c).GET("/api/v1/foods/food-rows")),
    ).foods;
    const food = foods.find((row) => row.id === foodId);
    const hints = unitHintsForLog(foodLogFactors(food));
    if (!hints.includes(unit)) {
        throw new MealItemsError(
            `Unit “${unit}” is not available for this food.`,
        );
    }
    // A portion is the pack serving: the meal records its amount and unit.
    const logged =
        unit === "portion" && food?.serving
            ? resolvePortion(food.serving, input.amount)
            : { amount: input.amount, unit };
    assertLogAmount(logged.amount, logged.unit);
    const scale = nutritionScaleAmount(logged, food ?? null);
    if (scale == null) {
        throw new MealItemsError(
            `Unit “${unit}” is not available for this food.`,
        );
    }
    return {
        spec: { foodId, amount: logged.amount, unit: logged.unit },
        name: food?.name ?? "Food",
    };
}

/**
 * The When rows of a meal sheet as posted: Day, Through and Time, each as
 * typed, and the person's today when the sheet was drawn (`opened_today`).
 */
export type LogWhenFields = {
    day: string;
    through: string;
    time: string;
    opened_today?: string;
};

/**
 * The Day a meal sheet means. A sheet drawn yesterday and posted after
 * midnight still holds yesterday's today as its Day: left as drawn with no
 * Time, it means now, so it is today. Any Day the person chose stays.
 */
function sheetDay(fields: LogWhenFields, today: string): string {
    const day = fields.day.trim();
    if (day === "") return today;
    const leftAsDrawn =
        fields.time.trim() === "" && day === fields.opened_today?.trim();
    return leftAsDrawn ? today : day;
}

/**
 * What a meal sheet's When rows say to the api. The sheet sends a date and a
 * time (`logged_at`, the person's local wall clock) unless it is plainly now: no
 * Time on today, which the api stamps with its own clock. A Day other than today
 * with no Time keeps the current clock time on that day. Through is the last day
 * of a range, passed on as typed: the api checks the dates, the limits and the
 * length, and its refusal names the field.
 */
export function logWhen(
    fields: LogWhenFields,
    tz: string,
    now: Date = clockNow(),
): { logged_at?: string; through?: string } {
    const today = dateInTz(now, tz);
    const day = sheetDay(fields, today);
    const time = fields.time.trim();
    const through = fields.through.trim();
    return {
        ...(time !== "" || day !== today
            ? {
                  logged_at: `${day}T${time || formatLocalDateTime(now, tz).slice(11, 16)}`,
              }
            : {}),
        ...(through !== "" ? { through } : {}),
    };
}

/** The When rows and submit key a meal sheet posted, read off the form. */
function whenFieldsOf(
    body: Record<string, string | File | (string | File)[]>,
): {
    fields: LogWhenFields;
    submit_key: string | undefined;
} {
    return {
        fields: {
            day: formText(body, "day"),
            through: formText(body, "through"),
            time: formText(body, "time"),
            opened_today: formText(body, "opened_today"),
        },
        submit_key: formText(body, "submit_key") || undefined,
    };
}

/**
 * The meal write's When part. A range carries the sheet's submit key as its
 * idempotency key (the api stores one meal per day under it), so a range posted
 * twice is written once; a one-day log keeps the api's own duplicate check.
 */
async function whenBody(
    c: Context,
    fields: LogWhenFields,
    submit_key: string | undefined,
): Promise<{
    logged_at?: string;
    through?: string;
    idempotency_key?: string;
}> {
    // A profile with no zone yet is read as UTC, as the api's own clock does.
    const when = logWhen(fields, (await apiProfile(c)).timezone ?? "UTC");
    return {
        ...when,
        ...(when.through !== undefined && submit_key !== undefined
            ? { idempotency_key: submit_key }
            : {}),
    };
}

/**
 * Where a meal sheet goes after it logged. The sheets post "/", Today: a log
 * for another day lands on that day (the range's first), so the person sees the
 * meal they just wrote. Any other path the form named stays as it was.
 */
async function loggedReturnTo(
    c: Context,
    returnTo: string,
    fields: LogWhenFields,
): Promise<string> {
    if (returnTo !== "/") return returnTo;
    const tz = (await apiProfile(c)).timezone ?? "UTC";
    const today = dateInTz(clockNow(), tz);
    const day = sheetDay(fields, today);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return returnTo;
    return day === today ? returnTo : `/?date=${day}`;
}

/** A checked item as the api's meal item. */
function itemBody(spec: MealItemSpec): ApiSchemas["MealItemIn"] {
    return spec.recipeId
        ? { recipe_id: spec.recipeId, portions: spec.portions ?? null }
        : {
              food_id: spec.foodId ?? null,
              amount: spec.amount ?? null,
              unit: spec.unit ?? null,
          };
}

logRoutes.post(FD_LOG_POST, requireMember, async (c) => {
    const member = siteMember(c);
    const userId = member.userId;
    const body = await c.req.parseBody();
    const amount = formAmount(body, "amount");
    const unit = formText(body, "unit");
    const when = whenFieldsOf(body);
    const returnTo = safeReturnPath(formText(body, "return_to"), "/");
    const prefill: LogAmountPrefill = {
        name: formText(body, "display_name") || "Food",
        food_id: formText(body, "food_id") || undefined,
        recipe_id: formText(body, "recipe_id") || undefined,
        barcode: formText(body, "barcode") || undefined,
        amount,
        unit,
        meal_type: formText(body, "meal_type"),
        ...when.fields,
        submit_key: when.submit_key,
    };
    try {
        const meal_type = parseMealType(prefill.meal_type ?? "");
        prefill.meal_type = meal_type;
        const { spec, name } = await buildLogWriteItem(c, {
            foodId: prefill.food_id,
            recipeId: prefill.recipe_id,
            barcode: prefill.barcode,
            amount,
            unit,
        });
        prefill.name = name;
        // The api writes the description from the item ("2 each Eggs").
        await unwrap(
            webApi(c).POST("/api/v1/nutrition/meals", {
                body: {
                    meal_type,
                    items: [itemBody(spec)],
                    // The log sheet logs a recipe's base version, as it
                    // always has; the sheet's figures are the base's too.
                    recipe_version: "base",
                    ...(await whenBody(c, when.fields, when.submit_key)),
                },
            }),
        );
        // toast: none
        return c.redirect(await loggedReturnTo(c, returnTo, when.fields), 303);
    } catch (err) {
        const message = logRefusal(err, "Could not log this meal.");
        const filled = await enrichAmountPrefill(
            c,
            member.householdId,
            userId,
            prefill,
        );
        return logErrorPage(c, message, filled);
    }
});

function parseBoundedMacro(
    raw: number | undefined,
    label: string,
): number | undefined {
    if (raw === undefined) return undefined;
    if (!Number.isFinite(raw) || raw < 0) {
        throw new MealItemsError(`Enter ${label} as zero or more.`);
    }
    if (raw > MAX_MACRO_G) {
        throw new MealItemsError(`Keep ${label} at ${MAX_MACRO_G} g or less.`);
    }
    return raw;
}

function parseQuickCalories(raw: number): number {
    if (!Number.isFinite(raw) || raw <= 0) {
        throw new MealItemsError("Enter calories greater than zero.");
    }
    if (raw > MAX_CALORIES) {
        throw new MealItemsError(`Keep calories at ${MAX_CALORIES} or less.`);
    }
    return raw;
}

logRoutes.post(FD_LOG_QUICK_POST, requireMember, async (c) => {
    const body = await c.req.parseBody();
    const calories = formAmount(body, "calories");
    const meal_type = formText(body, "meal_type");
    const description = formText(body, "description") || "Quick calories";
    const when = whenFieldsOf(body);
    const returnTo = safeReturnPath(formText(body, "return_to"), "/");
    const prefill: QuickCaloriesPrefill = {
        calories,
        protein_g: formOptionalNumber(body, "protein_g"),
        carbs_g: formOptionalNumber(body, "carbs_g"),
        fat_g: formOptionalNumber(body, "fat_g"),
        description,
        meal_type,
        ...when.fields,
        submit_key: when.submit_key,
    };
    try {
        const mealType = parseMealType(meal_type);
        const kcal = parseQuickCalories(calories);
        const protein_g = parseBoundedMacro(prefill.protein_g, "protein");
        const carbs_g = parseBoundedMacro(prefill.carbs_g, "carbs");
        const fat_g = parseBoundedMacro(prefill.fat_g, "fat");
        await unwrap(
            webApi(c).POST("/api/v1/nutrition/meals", {
                body: {
                    description,
                    meal_type: mealType,
                    calories: kcal,
                    // No items, so no recipe to pick a version of.
                    recipe_version: "base",
                    ...(protein_g !== undefined ? { protein_g } : {}),
                    ...(carbs_g !== undefined ? { carbs_g } : {}),
                    ...(fat_g !== undefined ? { fat_g } : {}),
                    ...(await whenBody(c, when.fields, when.submit_key)),
                },
            }),
        );
        // toast: none
        return c.redirect(await loggedReturnTo(c, returnTo, when.fields), 303);
    } catch (err) {
        return logSheetErrorPage(c, {
            quickCaloriesOpenOnLoad: true,
            quickCaloriesError: logRefusal(err, "Could not log this meal."),
            quickCalories: prefill,
        });
    }
});

logRoutes.post(FD_LOG_WATER_POST, requireMember, async (c) => {
    const body = await c.req.parseBody();
    const logged_at = formText(body, "logged_at") || undefined;
    const returnTo = safeReturnPath(formText(body, "return_to"), "/");
    try {
        const amountRaw =
            formText(body, "amount_ml") ||
            String(formAmount(body, "amount_ml"));
        const checked = waterAmountOf(amountRaw);
        if (!checked.ok) throw new MealItemsError(checked.error);
        await unwrap(
            webApi(c).POST("/api/v1/water/entries", {
                body: {
                    amount_ml: checked.amount_ml,
                    ...(logged_at !== undefined ? { logged_at } : {}),
                },
            }),
        );
        // toast: none
        return c.redirect(returnTo, 303);
    } catch (err) {
        return logSheetErrorPage(c, {
            searchOpenOnLoad: true,
            searchError: logRefusal(err, "Could not log water."),
        });
    }
});

/** `assertPlausibleWeight`'s words, for a weight the api's schema would refuse. */
function implausibleWeight(grams: number, unit: WeightUnit): string | null {
    if (isPlausibleWeightGrams(grams)) return null;
    const other: WeightUnit = unit === "kg" ? "lb" : "kg";
    const asOther = weightToGrams(fromGrams(grams, unit), other);
    const hint = isPlausibleWeightGrams(asOther)
        ? ` If you meant ${fromGrams(grams, unit)} ${other}, pass unit: '${other}'.`
        : "";
    return `${formatWeight(grams, unit)} is outside the plausible body-weight range (20–500 kg / 44–1102 lb). Double-check the number and unit.${hint}`;
}

logRoutes.post(FD_LOG_WEIGHT_POST, requireMember, async (c) => {
    const body = await c.req.parseBody();
    const weight = formAmount(body, "weight");
    const unitRaw = formText(body, "unit");
    const logged_at = formText(body, "logged_at") || undefined;
    const returnTo = safeReturnPath(formText(body, "return_to"), "/");
    const resolvedUnit: WeightUnit = isWeightUnit(unitRaw)
        ? unitRaw
        : pickWriteUnit(
              undefined,
              (await apiProfile(c)).preferred_weight_unit ?? null,
          );
    // The page lays these over the viewer's last weigh-in.
    const prefill: WeighInPrefill = {
        weight,
        unit: resolvedUnit,
        logged_at,
    };
    try {
        // Zero, a negative or junk never reaches the api's schema: the sheet
        // says what the plausibility check says.
        if (!(weight > 0)) {
            throw new MealItemsError(
                implausibleWeight(
                    weightToGrams(weight, resolvedUnit),
                    resolvedUnit,
                ) ?? "Could not log weight.",
            );
        }
        await unwrap(
            webApi(c).POST("/api/v1/weight/entries", {
                body: {
                    weight,
                    unit: resolvedUnit,
                    ...(logged_at !== undefined ? { logged_at } : {}),
                },
            }),
        );
        // toast: none
        return c.redirect(returnTo, 303);
    } catch (err) {
        return logSheetErrorPage(c, {
            weighInOpenOnLoad: true,
            weighInError: logRefusal(err, "Could not log weight."),
            weighIn: prefill,
        });
    }
});

logRoutes.post("/log/copy-yesterday", requireMember, async (c) => {
    const body = await c.req.parseBody();
    const slot = formText(body, "slot");
    const returnTo = safeReturnPath(formText(body, "return_to"), "/");
    let meal_type: string;
    try {
        meal_type = parseMealType(slot);
    } catch {
        return c.text("Choose a meal type.", 400);
    }
    try {
        // The key names today and the slot: a repeat is the same 303.
        await copyYesterdaySlot(c, meal_type);
        // toast: none (the meal shows in its slot)
        return c.redirect(returnTo, 303);
    } catch (err) {
        // A stale hint (yesterday's slot changed since the page loaded) goes
        // back to the page with a toast rather than a bare error response.
        if (err instanceof ApiCallError && err.status === 404) {
            return redirectWithToast(
                c,
                returnTo,
                "nutrition.meal.copy-yesterday.none",
            );
        }
        // Every other refusal of the write is the plain 400 it always was;
        // an ended session (401) still goes to the app's sign-in handling.
        if (err instanceof ApiCallError && err.status !== 401) {
            return c.text("Could not copy yesterday's meal.", 400);
        }
        throw err;
    }
});
