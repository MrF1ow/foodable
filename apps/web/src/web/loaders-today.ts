import type { ApiSchemas } from "@foodable/contract";
import type {
    Meal,
    NutritionGoals,
    WaterEntry,
} from "../view/lib/nutrition.js";
import {
    activeCalorieGoal,
    buildDailyBuckets,
    goalsResolver,
    loggingStreakFromDates,
    type GoalDayOverride,
} from "../view/lib/insights.js";
import { listExpiring } from "../view/lib/stock.js";
import type { RecipesListPrefetch } from "../view/lib/notices-for.js";
import { recipeTotalMinutes } from "../view/lib/recipes.js";
import {
    recipeRowsFromPrefetch,
    suggestForSlot,
    useSoonFromPrefetch,
    type ExpiringItem,
    type ExpiringUse,
    type MacrosLeft,
    type SlotSuggestion,
} from "../view/lib/suggestions.js";
import {
    adjacentWeekStarts,
    annotateWeekDays,
    mealRows,
    sundayWeekStart,
    todayDayTotals,
    weekDates,
    weekDayTotalsFromBucket,
    weekDots,
    yesterdayCopyHints,
    type MealTypeGroup,
    type MealTypeSlot,
    type TodayDayTotals,
    type WeekDot,
    type WeekStripLayout,
    type YesterdayCopyHint,
} from "../view/lib/today.js";
import { dateInTz, validateTz } from "../view/lib/tz.js";
import type { Notice } from "../view/lib/notices.js";
import { hiddenNutrients, type ApiProfile } from "../view/profile.js";
import { goalsOf } from "./settings-api.js";

/** Today's rows from the api (`GET /api/v1/views/log-pages/today`). */
export type TodayRows = ApiSchemas["TodayPage"];

export type TodayView = {
    date: string;
    /** Household calendar date when the view was built. */
    householdDate: string;
    timezone: string;
    alcoholTrackingEnabled: boolean;
    /** Optional nutrients the member switched off (Settings › Nutrients shown). */
    hiddenNutrients?: readonly string[];
    totals: TodayDayTotals;
    goals: NutritionGoals | null;
    /** Full meal rows for the selected day (edit sheets). */
    editMeals: Meal[];
    meals: MealTypeGroup[];
    week: WeekStripLayout & { dots: WeekDot[] };
    streak: number;
    /** The household's open notices: the shell's chrome reuses them instead of reading them again. */
    notices: Notice[];
    /** Per-slot copy-yesterday hints when today's slot is empty (today view only). */
    yesterdayCopy: Partial<Record<MealTypeSlot, YesterdayCopyHint>>;
    /** Up to two recipes that fit, per empty slot (today view only). */
    slotSuggestions: Partial<Record<MealTypeSlot, SlotSuggestion[]>>;
};

export type UseSoonHighlight = {
    recipeId: string;
    name: string;
    /** How many of the expiring items the recipe uses. */
    itemCount: number;
    /** How many items are expiring. */
    totalItems: number;
    minutes: number | null;
    kcalPerPortion: number | null;
};

function stockFromPrefetch(prefetch: RecipesListPrefetch) {
    return prefetch.fridgeItems.map((item) => ({
        quantity: item.quantity,
        foodId: item.foodId,
    }));
}

/** What is left of the day's targets; null when there is no calorie goal. */
export function macrosLeftFor(
    goals: NutritionGoals | null,
    totals: Pick<
        TodayDayTotals,
        "calories" | "protein_g" | "carbs_g" | "fat_g"
    >,
): MacrosLeft | null {
    const calorieGoal = activeCalorieGoal(goals);
    if (calorieGoal == null) return null;
    const left = (goal: number | null | undefined, eaten: number | null) =>
        goal != null && Number.isFinite(goal) && goal > 0
            ? goal - (eaten ?? 0)
            : null;
    return {
        calories: calorieGoal - (totals.calories ?? 0),
        protein_g: left(goals?.daily_protein_g, totals.protein_g),
        carbs_g: left(goals?.daily_carbs_g, totals.carbs_g),
        fat_g: left(goals?.daily_fat_g, totals.fat_g),
    };
}

/** Suggestions for each empty slot, from the recipes the page already loaded. */
export function slotSuggestionsFor(
    prefetch: RecipesListPrefetch,
    opts: {
        emptySlots: readonly MealTypeSlot[];
        macrosLeft: MacrosLeft | null;
        expiring: readonly ExpiringItem[];
    },
): Partial<Record<MealTypeSlot, SlotSuggestion[]>> {
    if (opts.macrosLeft == null || opts.emptySlots.length === 0) return {};
    const recipes = recipeRowsFromPrefetch(prefetch);
    const stock = stockFromPrefetch(prefetch);
    const out: Partial<Record<MealTypeSlot, SlotSuggestion[]>> = {};
    for (const slot of opts.emptySlots) {
        const picked = suggestForSlot({
            slot,
            recipes,
            stock,
            macrosLeft: opts.macrosLeft,
            expiring: opts.expiring,
            foodsById: prefetch.foodsById,
        });
        if (picked.length > 0) out[slot] = picked;
    }
    return out;
}

/** The recipes that use each expiring item, plus the one using the most. */
export function useSoonFor(
    prefetch: RecipesListPrefetch,
    expiring: readonly ExpiringItem[],
): { uses: ExpiringUse[]; highlight: UseSoonHighlight | null } {
    const { uses, best } = useSoonFromPrefetch(prefetch, expiring);
    if (best == null) return { uses, highlight: null };
    const { row, itemCount } = best;
    return {
        uses,
        highlight: {
            recipeId: row.recipe.id,
            name: row.recipe.name,
            itemCount,
            totalItems: uses.length,
            minutes: recipeTotalMinutes(row.recipe),
            kcalPerPortion: row.macrosPerPortion.incomplete
                ? null
                : row.macrosPerPortion.calories,
        },
    };
}

const MEAL_SLOTS: readonly MealTypeSlot[] = [
    "breakfast",
    "lunch",
    "dinner",
    "snack",
];

function tzFromProfile(profile: ApiProfile): string {
    const raw = profile.timezone?.trim();
    return raw && validateTz(raw) ? raw : "UTC";
}

function sumWaterForDate(
    entries: WaterEntry[],
    date: string,
    tz: string,
): number {
    let total = 0;
    for (const e of entries) {
        if (dateInTz(e.logged_at, tz) === date) total += e.amount_ml;
    }
    return total;
}

/** A meal as the pages read it; the week's meals are read without items. */
function mealOf(row: TodayRows["meals"][number], withItems: boolean): Meal {
    const { items, ...meal } = row;
    return withItems
        ? ({ ...meal, items } as unknown as Meal)
        : (meal as unknown as Meal);
}

/**
 * Today for the member and day the api read: the day's totals and meals, the
 * week strip, the streak, the copy-yesterday hints and the recipe ideas for
 * each empty slot (from `prefetch`, the week view's recipes and fridge).
 * `readOnly` is a peer's day: no hints, no ideas.
 */
export function todayViewOf(
    rows: TodayRows,
    input: {
        notices: readonly Notice[];
        prefetch: RecipesListPrefetch;
        readOnly: boolean;
    },
): TodayView {
    const profile = rows.subject_profile;
    const tz = tzFromProfile(profile);
    const today = rows.today;
    const targetDate = rows.date;
    const weekStart = sundayWeekStart(targetDate);
    const weekEnd = weekDates(weekStart)[6]!;
    const householdDate = rows.household_today;

    const viewingToday = targetDate === today;
    // A peer's day is read-only: no copy hint.
    const wantsCopyHint = viewingToday && input.readOnly !== true;

    const dayMeals = rows.meals.map((m) => mealOf(m, true));
    const yesterdayMeals = wantsCopyHint
        ? rows.yesterday_meals.map((m) => mealOf(m, true))
        : [];
    const weekMeals = rows.week_meals.map((m) => mealOf(m, false));
    const weekWater = rows.week_water as WaterEntry[];
    const defaults: NutritionGoals | null = goalsOf(
        rows.subject_id,
        rows.goals,
    );
    const forDate = goalsResolver(
        defaults,
        rows.goal_days as GoalDayOverride[],
    );

    const waterMl = sumWaterForDate(weekWater, targetDate, tz);
    const totals = todayDayTotals(dayMeals, waterMl);
    const meals = mealRows(dayMeals);
    const goals = forDate(targetDate);

    const weekBuckets = buildDailyBuckets(
        weekMeals,
        weekWater,
        weekStart,
        weekEnd,
        tz,
    );
    const weekDayInputs = weekBuckets.map(weekDayTotalsFromBucket);
    const dots = weekDots(weekDayInputs, forDate);
    const bounds = adjacentWeekStarts(weekStart);
    const week = {
        ...annotateWeekDays(weekDates(weekStart), today, targetDate, bounds),
        dots,
    };

    const streak = loggingStreakFromDates(new Set(rows.logged_dates), today);

    const expiringFridge = listExpiring(
        input.prefetch.fridgeItems,
        householdDate,
        3,
    );

    const yesterdayCopy = yesterdayCopyHints(
        wantsCopyHint,
        dayMeals,
        yesterdayMeals,
    );

    // Suggestions only for the viewer's own today: a past day or a peer's day
    // is not theirs to plan.
    const slotSuggestions = wantsCopyHint
        ? slotSuggestionsFor(input.prefetch, {
              emptySlots: MEAL_SLOTS.filter(
                  (slot) =>
                      !meals.some(
                          (group) =>
                              group.mealType === slot && group.rows.length > 0,
                      ),
              ),
              macrosLeft: macrosLeftFor(goals, totals),
              expiring: expiringFridge,
          })
        : {};

    return {
        date: targetDate,
        householdDate,
        timezone: tz,
        alcoholTrackingEnabled: profile.alcohol_tracking_enabled === true,
        hiddenNutrients: hiddenNutrients(profile),
        totals,
        goals,
        editMeals: dayMeals,
        meals,
        week,
        streak,
        notices: [...input.notices],
        yesterdayCopy,
        slotSuggestions,
    };
}
