import { test, expect } from "bun:test";
import {
    buildDailyBuckets,
    loggingStreakFromDates,
    type DailyBucket,
    type GoalDayOverride,
} from "./insights.js";
import type { Meal, NutritionGoals } from "./nutrition.js";
// ---------- fiber / sugar / alcohol ----------

function meal(logged_at: string, fields: Partial<Meal> = {}): Meal {
    return {
        id: `m-${logged_at}-${Math.random()}`,
        user_id: "u1",
        logged_at,
        meal_type: "lunch",
        description: "test meal",
        calories: 500,
        protein_g: 30,
        carbs_g: 50,
        fat_g: 20,
        fiber_g: null,
        sugar_g: null,
        alcohol_g: null,
        caffeine_mg: null,
        notes: null,
        idempotency_key: null,
        ...fields,
    };
}

function goals(fields: Partial<NutritionGoals> = {}): NutritionGoals {
    return {
        user_id: "u1",
        daily_calories: null,
        daily_protein_g: null,
        daily_carbs_g: null,
        daily_fat_g: null,
        daily_fiber_g: null,
        daily_sugar_g: null,
        daily_alcohol_g: null,
        daily_caffeine_mg: null,
        daily_water_ml: null,
        target_weight_g: null,
        updated_at: "2026-06-02T00:00:00Z",
        ...fields,
    };
}

/** Two consecutive days, one meal each, with the new nutrients set. */
function twoDayBuckets(
    day1: Partial<Meal>,
    day2: Partial<Meal>,
): DailyBucket[] {
    return buildDailyBuckets(
        [
            meal("2026-06-01T12:00:00Z", day1),
            meal("2026-06-02T12:00:00Z", day2),
        ],
        [],
        "2026-06-01",
        "2026-06-02",
        "UTC",
    );
}

test("buildDailyBuckets sums fiber, sugar and alcohol per day", () => {
    const buckets = buildDailyBuckets(
        [
            meal("2026-06-01T08:00:00Z", {
                fiber_g: 5,
                sugar_g: 10,
                alcohol_g: 0,
            }),
            meal("2026-06-01T19:00:00Z", {
                fiber_g: 3,
                sugar_g: 12,
                alcohol_g: 14,
            }),
            meal("2026-06-02T12:00:00Z", { fiber_g: 7 }), // sugar/alcohol null
        ],
        [],
        "2026-06-01",
        "2026-06-02",
        "UTC",
    );
    expect(buckets[0]!.fiber_g).toBe(8);
    expect(buckets[0]!.sugar_g).toBe(22);
    expect(buckets[0]!.alcohol_g).toBe(14);
    // Nulls contribute 0 rather than NaN.
    expect(buckets[1]!.fiber_g).toBe(7);
    expect(buckets[1]!.sugar_g).toBe(0);
    expect(buckets[1]!.alcohol_g).toBe(0);
});
// ---------- historical NULLs are not zeros ----------
//
// Every meal logged before fiber/sugar/alcohol shipped carries NULL for all
// three. Averaging those days as 0 reported a third of the truth against a
// target, and scored data-less days as days under a limit.

/** `days` consecutive days, one meal each, with `withData` days of nutrient
 * data at the END of the window (the shape of a mid-window deploy). */
function windowBuckets(
    days: number,
    withData: number,
    fields: Partial<Meal>,
): DailyBucket[] {
    const start = new Date("2026-06-01T00:00:00Z");
    const meals: Meal[] = [];
    for (let i = 0; i < days; i++) {
        const d = new Date(start);
        d.setUTCDate(d.getUTCDate() + i);
        const date = d.toISOString().slice(0, 10);
        meals.push(
            meal(`${date}T12:00:00Z`, i >= days - withData ? fields : {}),
        );
    }
    const end = new Date(start);
    end.setUTCDate(end.getUTCDate() + days - 1);
    return buildDailyBuckets(
        meals,
        [],
        "2026-06-01",
        end.toISOString().slice(0, 10),
        "UTC",
    );
}
// ---------- caffeine ----------
//
// The partial-nutrient problem in its sharpest form: caffeine shipped long after
// the meals table, so every historical row is NULL and most future rows will be
// too. It is also the one nutrient here that carries no energy — it must never
// reach a calorie figure — and the one with no per-user opt-in flag, so the
// data-driven suppression below is the entire gate on rendering it.

test("buildDailyBuckets sums caffeine per day in mg without touching calories", () => {
    const buckets = buildDailyBuckets(
        [
            meal("2026-06-01T08:00:00Z", { caffeine_mg: 95 }),
            meal("2026-06-01T14:00:00Z", { caffeine_mg: 63 }),
            meal("2026-06-02T12:00:00Z"), // caffeine null
        ],
        [],
        "2026-06-01",
        "2026-06-02",
        "UTC",
    );
    expect(buckets[0]!.caffeine_mg).toBe(158);
    // Nulls contribute 0 rather than NaN, and caffeine adds no kcal to either day.
    expect(buckets[1]!.caffeine_mg).toBe(0);
    expect(buckets[0]!.calories).toBe(1000);
    expect(buckets[1]!.calories).toBe(500);
});
// Every other nutrient here reads to one decimal, and caffeine used to as well
// — so one chat could carry "Caffeine: 165 mg" from get_goal_progress and
// "165.1 mg" from get_trends for the same day, with nothing to reconcile them.
// mcp.ts renders whole milligrams (formatMg); this is the other half of that.
// Three consecutive days whose caffeine figures do not land on a whole number.
function awkwardCaffeineBuckets(): DailyBucket[] {
    return buildDailyBuckets(
        [
            meal("2026-06-01T08:00:00Z", { caffeine_mg: 95.4, fiber_g: 4.44 }),
            meal("2026-06-02T08:00:00Z", { caffeine_mg: 212.3, fiber_g: 7.77 }),
            meal("2026-06-03T08:00:00Z", {
                caffeine_mg: 187.55,
                fiber_g: 2.22,
            }),
        ],
        [],
        "2026-06-01",
        "2026-06-03",
        "UTC",
    );
}
// ---------- the calendar-day denominator is stated (issue #70) ----------
//
// get_trends divides calories/protein/carbs/fat/water by every day in the
// window; get_nutrition_summary divides the same nutrients by logged days.
// Both are right for their own question, so the trends side must say which one
// it answered — otherwise the two figures differ 2x with nothing to reconcile.

/** `days` consecutive days from 2026-06-01 where only the LAST `loggedDays`
 * carry a meal; the rest are genuine gaps (no meals, no water). */
function gappyBuckets(
    days: number,
    loggedDays: number,
    fields: Partial<Meal> = {},
): DailyBucket[] {
    const start = new Date("2026-06-01T00:00:00Z");
    const meals: Meal[] = [];
    for (let i = days - loggedDays; i < days; i++) {
        const d = new Date(start);
        d.setUTCDate(d.getUTCDate() + i);
        meals.push(meal(`${d.toISOString().slice(0, 10)}T12:00:00Z`, fields));
    }
    const end = new Date(start);
    end.setUTCDate(end.getUTCDate() + days - 1);
    return buildDailyBuckets(
        meals,
        [],
        "2026-06-01",
        end.toISOString().slice(0, 10),
        "UTC",
    );
}
// ---------- per-day goal overrides (identity + behaviour) ----------

function goalDayOverride(
    date: string,
    patch: Partial<GoalDayOverride> = {},
): GoalDayOverride {
    return {
        user_id: "u1",
        date,
        updated_at: "2026-01-01T00:00:00Z",
        daily_calories: null,
        daily_protein_g: null,
        daily_carbs_g: null,
        daily_fat_g: null,
        daily_fiber_g: null,
        daily_sugar_g: null,
        daily_alcohol_g: null,
        daily_caffeine_mg: null,
        daily_water_ml: null,
        ...patch,
    };
}
test("loggingStreakFromDates ends yesterday when today is empty", () => {
    const dates = new Set(["2026-03-01", "2026-03-02", "2026-03-03"]);
    expect(loggingStreakFromDates(dates, "2026-03-04")).toBe(3);
    dates.add("2026-03-04");
    expect(loggingStreakFromDates(dates, "2026-03-04")).toBe(4);
});
