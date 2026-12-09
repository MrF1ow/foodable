import type { Meal, NutritionGoals, WaterEntry } from "./nutrition.js";
import { dateInTz, shiftLocalDate } from "./tz.js";

export const GOAL_DAY_FIELDS = [
    "daily_calories",
    "daily_protein_g",
    "daily_carbs_g",
    "daily_fat_g",
    "daily_fiber_g",
    "daily_sugar_g",
    "daily_alcohol_g",
    "daily_caffeine_mg",
    "daily_water_ml",
] as const;
export type GoalDayField = (typeof GOAL_DAY_FIELDS)[number];
export type GoalDayOverride = {
    user_id: string;
    date: string;
    updated_at: string;
} & Record<GoalDayField, number | null>;
export type GoalsByDate = (date: string) => NutritionGoals | null;
export function activeCalorieGoal(goals: NutritionGoals | null): number | null {
    const g = goals?.daily_calories;
    if (g == null || !Number.isFinite(g) || g <= 0) return null;
    return g;
}

export function goalsForDate(
    defaults: NutritionGoals | null,
    overrides: readonly GoalDayOverride[],
    date: string,
): NutritionGoals | null {
    const override = overrides.filter((o) => o.date === date).at(-1);
    if (!override) return defaults;

    const resolved = {} as Record<GoalDayField, number | null>;
    let anyDaily = false;
    for (const f of GOAL_DAY_FIELDS) {
        const v = override[f] ?? defaults?.[f] ?? null;
        resolved[f] = v;
        if (v != null) anyDaily = true;
    }
    if (!defaults && !anyDaily) return null;

    return {
        user_id: defaults?.user_id ?? override.user_id,
        daily_calories: resolved.daily_calories,
        daily_protein_g: resolved.daily_protein_g,
        daily_carbs_g: resolved.daily_carbs_g,
        daily_fat_g: resolved.daily_fat_g,
        daily_fiber_g: resolved.daily_fiber_g,
        daily_sugar_g: resolved.daily_sugar_g,
        daily_alcohol_g: resolved.daily_alcohol_g,
        daily_caffeine_mg: resolved.daily_caffeine_mg,
        daily_water_ml: resolved.daily_water_ml,
        target_weight_g: defaults?.target_weight_g ?? null,
        // The name, note and set date describe the standing goals; a per-day
        // override is a tweak to them, not a new goal.
        goal_name: defaults?.goal_name ?? null,
        goal_note: defaults?.goal_note ?? null,
        goals_set_on: defaults?.goals_set_on ?? null,
        updated_at: defaults?.updated_at ?? override.updated_at,
    };
}

/** YYYY-MM-DD that exists on the Gregorian calendar (rejects e.g. 2026-02-31). */
export function isCalendarDate(s: string): boolean {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
    const y = Number(s.slice(0, 4));
    const m = Number(s.slice(5, 7));
    const d = Number(s.slice(8, 10));
    const dt = new Date(Date.UTC(y, m - 1, d));
    return (
        dt.getUTCFullYear() === y &&
        dt.getUTCMonth() === m - 1 &&
        dt.getUTCDate() === d
    );
}

export function goalsResolver(
    defaults: NutritionGoals | null,
    overrides: readonly GoalDayOverride[],
): GoalsByDate {
    const byDate = new Map<string, GoalDayOverride>();
    for (const o of overrides) byDate.set(o.date, o);
    return (date: string) => {
        const o = byDate.get(date);
        if (!o) return defaults;
        return goalsForDate(defaults, [o], date);
    };
}
export interface DailyBucket {
    date: string; // YYYY-MM-DD
    meals: Meal[];
    waterMl: number;
    calories: number;
    protein_g: number;
    carbs_g: number;
    fat_g: number;
    fiber_g: number;
    sugar_g: number;
    alcohol_g: number;
    caffeine_mg: number;
    mealTypes: Set<string>;
}
function addDays(date: string, days: number): string {
    const d = new Date(`${date}T00:00:00Z`);
    d.setUTCDate(d.getUTCDate() + days);
    return d.toISOString().slice(0, 10);
}

/** Whole calendar days from `start` to `end`, both YYYY-MM-DD. Exported so
 * mcp.ts can size a range in calendar days with the same arithmetic that
 * buildDailyBuckets uses to lay them out — the summary and trends must not
 * disagree about how long a window is. */
export function dateDiffDays(start: string, end: string): number {
    const a = new Date(`${start}T00:00:00Z`).getTime();
    const b = new Date(`${end}T00:00:00Z`).getTime();
    return Math.round((b - a) / (1000 * 60 * 60 * 24));
}
/** Build per-day buckets for every date in [startDate, endDate], including days with no logs.
 * Dates are interpreted in the given IANA timezone. */
export function buildDailyBuckets(
    meals: Meal[],
    water: WaterEntry[],
    startDate: string,
    endDate: string,
    tz: string = "UTC",
): DailyBucket[] {
    const buckets = new Map<string, DailyBucket>();
    const totalDays = dateDiffDays(startDate, endDate);
    for (let i = 0; i <= totalDays; i++) {
        const date = addDays(startDate, i);
        buckets.set(date, {
            date,
            meals: [],
            waterMl: 0,
            calories: 0,
            protein_g: 0,
            carbs_g: 0,
            fat_g: 0,
            fiber_g: 0,
            sugar_g: 0,
            alcohol_g: 0,
            caffeine_mg: 0,
            mealTypes: new Set(),
        });
    }

    for (const m of meals) {
        const date = dateInTz(m.logged_at, tz);
        const b = buckets.get(date);
        if (!b) continue;
        b.meals.push(m);
        b.calories += m.calories ?? 0;
        b.protein_g += m.protein_g ?? 0;
        b.carbs_g += m.carbs_g ?? 0;
        b.fat_g += m.fat_g ?? 0;
        b.fiber_g += m.fiber_g ?? 0;
        b.sugar_g += m.sugar_g ?? 0;
        b.alcohol_g += m.alcohol_g ?? 0;
        b.caffeine_mg += m.caffeine_mg ?? 0;
        if (m.meal_type) b.mealTypes.add(m.meal_type);
    }

    for (const w of water) {
        const date = dateInTz(w.logged_at, tz);
        const b = buckets.get(date);
        if (!b) continue;
        b.waterMl += w.amount_ml;
    }

    return [...buckets.values()].sort((a, b) => a.date.localeCompare(b.date));
}

/** The nutrients added after the fact — fiber, sugar and alcohol in one pass,
 * caffeine in a later one. Every meal written before each pass shipped carries
 * NULL for its nutrients, so — unlike calories or protein, where a missing value
 * has always meant zero and users have history built on that — a null here means
 * "not recorded", not "ate none". Summing them as zero over every logged day
 * reported 5 g/day for a user eating 30 g, and scored 25 data-less days as days
 * under a sugar limit. Caffeine is the same story and then some: most meals will
 * legitimately never carry a value. */
export type PartialNutrient =
    "fiber_g" | "sugar_g" | "alcohol_g" | "caffeine_mg";

/** THE RULE, shared with mcp.ts: a day carries a nutrient when at least one of
 * that day's meals has a non-null value for it. Only carrying days count toward
 * an average, a day-count or a std dev — days with no data are excluded from
 * both numerator and denominator, so trends and the summary must agree. */
export function dayCarries(meals: Meal[], nutrient: PartialNutrient): boolean {
    return meals.some((m) => m[nutrient] != null);
}
export function longestStreak<T>(
    buckets: T[],
    predicate: (b: T) => boolean,
): number {
    let best = 0;
    let cur = 0;
    for (const b of buckets) {
        if (predicate(b)) {
            cur++;
            if (cur > best) best = cur;
        } else {
            cur = 0;
        }
    }
    return best;
}

export function currentStreak<T>(
    buckets: T[],
    predicate: (b: T) => boolean,
): number {
    let count = 0;
    for (let i = buckets.length - 1; i >= 0; i--) {
        if (predicate(buckets[i]!)) count++;
        else break;
    }
    return count;
}

/** Consecutive logged local dates ending on `today`, or on yesterday when today is empty. */
export function loggingStreakFromDates(
    loggedDates: ReadonlySet<string>,
    today: string,
): number {
    let end = today;
    if (!loggedDates.has(today)) {
        end = shiftLocalDate(today, -1);
    }
    let count = 0;
    let cur = end;
    while (loggedDates.has(cur)) {
        count++;
        cur = shiftLocalDate(cur, -1);
    }
    return count;
}

export function nonEmpty(b: DailyBucket): boolean {
    return b.meals.length > 0 || b.waterMl > 0;
}
