import type { ApiSchemas } from "@foodable/contract";
import type {
    Meal,
    NutritionGoals,
    WaterEntry,
} from "../view/lib/nutrition.js";
import {
    buildDailyBuckets,
    goalsResolver,
    loggingStreakFromDates,
    type GoalDayOverride,
} from "../view/lib/insights.js";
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
};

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
 * week strip, the streak and the copy-yesterday hints. `readOnly` is a peer's
 * day: no hints.
 */
export function todayViewOf(
    rows: TodayRows,
    input: {
        notices: readonly Notice[];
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
    const dots = weekDots(weekDayInputs, forDate, today);
    const bounds = adjacentWeekStarts(weekStart);
    const week = {
        ...annotateWeekDays(weekDates(weekStart), today, targetDate, bounds),
        dots,
    };

    const streak = loggingStreakFromDates(new Set(rows.logged_dates), today);

    const yesterdayCopy = yesterdayCopyHints(
        wantsCopyHint,
        dayMeals,
        yesterdayMeals,
    );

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
    };
}
