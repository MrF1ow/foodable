import { now as clockNow, nowMs } from "./clock.js";
import {
    liveExportArchiveStore,
    type ExportArchiveStore,
} from "../db/exports.js";
import { signExportToken } from "./export-link.js";
import { resolveSessionSigningSecret } from "../site-session.js";
import {
    getAllGoalDays,
    getAllMealItems,
    getAllMeals,
    getAllWater,
    getAllWeight,
    getNutritionGoals,
    type Meal,
    type MealItem,
    type NutritionGoals,
    type WaterEntry,
    type WeightEntry,
} from "../db/nutrition.js";
import { GOAL_DAY_FIELDS, type GoalDayOverride } from "./insights.js";
import {
    getProfile,
    timezoneFromProfile,
    type Profile,
} from "../db/profiles.js";
import { formatLocalDateTime } from "./tz.js";
import { fromGrams, isWeightUnit, type WeightUnit } from "./units.js";
import { buildZip, type ZipEntry } from "../zip.js";

// Signed link lifetime. The cleanup sweep ages files out on the same horizon.
const EXPORT_TTL_SECONDS = 60 * 60; // 60 minutes
const SWEEP_INTERVAL_MS = 10 * 60 * 1000; // every 10 minutes

/**
 * Column order for the export. This list and the positional row builder in
 * `buildMealsCsv` are parallel arrays: adding a column here without adding the
 * matching `csvEscape(...)` at the same index silently shifts every later field
 * in every row. `src/export.test.ts` guards the alignment — keep it that way.
 *
 * Header names deliberately match the importer's column aliases (`protein_g`,
 * `carbs_g`, `fiber_g`, …) so an export can be re-imported without remapping.
 */
const CSV_COLUMNS = [
    "id",
    "logged_at",
    "timezone",
    "meal_type",
    "description",
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    // Milligrams, and the header says so. Every other nutrient column here is
    // grams, so a bare "caffeine" header is exactly how a re-import — ours or
    // anyone else's — turns 180 mg into 180 g.
    "caffeine_mg",
    "notes",
] as const;

/**
 * Quote a CSV field only when it contains a delimiter, quote, or newline.
 *
 * Booleans are in the union for profile.csv's toggles. The `== null` guard is
 * loose about null/undefined only, so `false` renders as the word and not as an
 * empty cell — an empty cell in this file means "never set", which is a
 * different fact from "set to off".
 */
function csvEscape(
    value: string | number | boolean | null | undefined,
): string {
    if (value == null) return "";
    const str = String(value);
    if (/[",\r\n]/.test(str)) {
        return `"${str.replace(/"/g, '""')}"`;
    }
    return str;
}

/**
 * Build a CSV from meals. `logged_at` is rendered in `tz` (the user's timezone,
 * or "UTC" when none is set), and the `timezone` column records which zone the
 * timestamp is expressed in so the file is self-describing.
 */
export function buildMealsCsv(meals: Meal[], tz: string): string {
    const rows = [CSV_COLUMNS.join(",")];
    for (const m of meals) {
        rows.push(
            [
                csvEscape(m.id),
                csvEscape(formatLocalDateTime(m.logged_at, tz)),
                csvEscape(tz),
                csvEscape(m.meal_type),
                csvEscape(m.description),
                csvEscape(m.calories),
                csvEscape(m.protein_g),
                csvEscape(m.carbs_g),
                csvEscape(m.fat_g),
                csvEscape(m.fiber_g),
                csvEscape(m.sugar_g),
                csvEscape(m.alcohol_g),
                csvEscape(m.caffeine_mg),
                csvEscape(m.notes),
            ].join(","),
        );
    }
    return rows.join("\n");
}

const MEAL_ITEM_CSV_COLUMNS = [
    "meal_id",
    "id",
    "logged_at",
    "timezone",
    "food_id",
    "recipe_id",
    "label",
    "amount",
    "unit",
    "grams",
    "portions",
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
    "sort_order",
] as const;

export type MealItemCsvRow = MealItem & { logged_at: string };

/**
 * Build meal_items.csv. Header even with zero rows. Keyed by meal_id, and
 * every timestamp carries a timezone column like the other files. meals.csv
 * stays the import contract and is unchanged.
 */
export function buildMealItemsCsv(items: MealItemCsvRow[], tz: string): string {
    const rows = [MEAL_ITEM_CSV_COLUMNS.join(",")];
    for (const item of items) {
        rows.push(
            [
                csvEscape(item.meal_id),
                csvEscape(item.id),
                csvEscape(formatLocalDateTime(item.logged_at, tz)),
                csvEscape(tz),
                csvEscape(item.food_id),
                csvEscape(item.recipe_id),
                csvEscape(item.label),
                csvEscape(item.amount),
                csvEscape(item.unit),
                csvEscape(item.grams),
                csvEscape(item.portions),
                csvEscape(item.calories),
                csvEscape(item.protein_g),
                csvEscape(item.carbs_g),
                csvEscape(item.fat_g),
                csvEscape(item.fiber_g),
                csvEscape(item.sugar_g),
                csvEscape(item.alcohol_g),
                csvEscape(item.caffeine_mg),
                csvEscape(item.sort_order),
            ].join(","),
        );
    }
    return rows.join("\n");
}

export function mealItemsForCsv(
    items: MealItem[],
    meals: Meal[],
): MealItemCsvRow[] {
    const loggedAt = new Map(meals.map((row) => [row.id, row.logged_at]));
    return items.map((item) => ({
        ...item,
        logged_at: loggedAt.get(item.meal_id) ?? item.created_at,
    }));
}

/**
 * Column order for water.csv. Same parallel-array contract as CSV_COLUMNS
 * above: this list and the positional row builder below must be edited
 * together, or an inserted column silently shifts every later field.
 *
 * The unit rides in the header (`amount_ml`) for the same reason `caffeine_mg`
 * does — a bare "amount" leaves whoever reads this file back guessing between
 * millilitres, litres and ounces.
 */
const WATER_CSV_COLUMNS = [
    "id",
    "logged_at",
    "timezone",
    "amount_ml",
    "notes",
] as const;

/** Build a CSV from water entries, timestamps rendered in `tz`. */
export function buildWaterCsv(entries: WaterEntry[], tz: string): string {
    const rows = [WATER_CSV_COLUMNS.join(",")];
    for (const e of entries) {
        rows.push(
            [
                csvEscape(e.id),
                csvEscape(formatLocalDateTime(e.logged_at, tz)),
                // The zone travels next to the wall clock in every file. An
                // offset-less timestamp with no zone beside it re-resolves
                // against whatever timezone the account has later — #97.
                csvEscape(tz),
                csvEscape(e.amount_ml),
                csvEscape(e.notes),
            ].join(","),
        );
    }
    return rows.join("\n");
}

/**
 * Column order for weight.csv. Parallel array with the row builder below.
 *
 * Three weight columns rather than one: `weight_g` is what the DB actually
 * stores (canonical integer grams), and it is unreadable — nobody keeps a
 * weight log in grams. `weight_display` is the same number through `fromGrams`
 * in the user's preferred unit and `weight_unit` names that unit, so the
 * readable column can never be read as the wrong unit.
 */
const WEIGHT_CSV_COLUMNS = [
    "id",
    "logged_at",
    "timezone",
    "weight_g",
    "weight_display",
    "weight_unit",
    "notes",
] as const;

/**
 * Build a CSV from weight entries. `unit` is the display unit for
 * `weight_display`; callers coalesce a never-chosen preference to "kg" (this is
 * a display path, so guessing is safe here in a way it never is on a write).
 */
export function buildWeightCsv(
    entries: WeightEntry[],
    tz: string,
    unit: WeightUnit,
): string {
    const rows = [WEIGHT_CSV_COLUMNS.join(",")];
    for (const e of entries) {
        rows.push(
            [
                csvEscape(e.id),
                csvEscape(formatLocalDateTime(e.logged_at, tz)),
                csvEscape(tz),
                csvEscape(e.weight_g),
                csvEscape(fromGrams(e.weight_g, unit)),
                csvEscape(unit),
                csvEscape(e.notes),
            ].join(","),
        );
    }
    return rows.join("\n");
}

/**
 * Column order for goals.csv. Parallel array with the row builder below.
 *
 * `daily_caffeine_mg` is milligrams while its neighbours are grams, and
 * `daily_water_ml` millilitres, and `target_weight_g` canonical grams — the
 * unit is in the name at every layer for the same reason it is in meals.csv.
 */
const GOALS_CSV_COLUMNS = [
    "daily_calories",
    "daily_protein_g",
    "daily_carbs_g",
    "daily_fat_g",
    "daily_fiber_g",
    "daily_sugar_g",
    // Emitted unconditionally, NOT gated on the account's
    // alcohol_tracking_enabled preference. That opt-in governs *display* — what
    // the tools and widgets surface — while the export promises to hand back
    // everything that was ever logged. Withholding a goal the user set because
    // they later hid the row would make the archive an incomplete copy of their
    // data, which is the one thing it must not be.
    "daily_alcohol_g",
    "daily_caffeine_mg",
    "daily_water_ml",
    "target_weight_g",
    "goal_name",
    "goal_note",
    "goals_set_on",
    "updated_at",
    "timezone",
] as const;

/**
 * Build goals.csv. A null record still emits the header row: every archive
 * contains all six files with all their headers, so whatever reads it can map
 * columns without first discovering which files happen to exist this time.
 */
export function buildGoalsCsv(
    goals: NutritionGoals | null,
    tz: string,
): string {
    const rows = [GOALS_CSV_COLUMNS.join(",")];
    if (goals) {
        rows.push(
            [
                csvEscape(goals.daily_calories),
                csvEscape(goals.daily_protein_g),
                csvEscape(goals.daily_carbs_g),
                csvEscape(goals.daily_fat_g),
                csvEscape(goals.daily_fiber_g),
                csvEscape(goals.daily_sugar_g),
                csvEscape(goals.daily_alcohol_g),
                csvEscape(goals.daily_caffeine_mg),
                csvEscape(goals.daily_water_ml),
                csvEscape(goals.target_weight_g),
                csvEscape(goals.goal_name),
                csvEscape(goals.goal_note),
                csvEscape(goals.goals_set_on),
                csvEscape(formatLocalDateTime(goals.updated_at, tz)),
                csvEscape(tz),
            ].join(","),
        );
    }
    return rows.join("\n");
}

const GOAL_DAYS_CSV_COLUMNS = ["date", ...GOAL_DAY_FIELDS, "timezone"] as const;

/**
 * Build goal_days.csv — one row per calendar day with a stored override.
 * Header-only when there are none. Dates are calendar days (YYYY-MM-DD); each
 * row carries `timezone` beside them the same way timestamped files do.
 */
export function buildGoalDaysCsv(rows: GoalDayOverride[], tz: string): string {
    const out = [GOAL_DAYS_CSV_COLUMNS.join(",")];
    const sorted = [...rows].sort((a, b) => a.date.localeCompare(b.date));
    for (const row of sorted) {
        out.push(
            [
                csvEscape(row.date),
                ...GOAL_DAY_FIELDS.map((field) => csvEscape(row[field])),
                csvEscape(tz),
            ].join(","),
        );
    }
    return out.join("\n");
}

/**
 * Column order for profile.csv. Parallel array with the row builder below.
 */
const PROFILE_CSV_COLUMNS = [
    "timezone",
    "preferred_weight_unit",
    "preferred_drink_unit",
    "alcohol_tracking_enabled",
    "widgets_enabled",
    "created_at",
    "updated_at",
] as const;

/**
 * Build profile.csv. Header-only when the account has no profile row.
 *
 * The `timezone` column carries `tz` — the zone `created_at`/`updated_at` are
 * rendered in — rather than the raw `profile.timezone` column. The two differ
 * only when the user never ran set_timezone, and in that case "UTC" is both
 * what the timestamps here are expressed in and what every read path in the
 * server already assumes. README.txt is where the archive says whether that UTC
 * was chosen or defaulted; a bare empty cell here would leave the two
 * timestamps beside it with no zone at all.
 */
export function buildProfileCsv(profile: Profile | null, tz: string): string {
    const rows = [PROFILE_CSV_COLUMNS.join(",")];
    if (profile) {
        rows.push(
            [
                csvEscape(tz),
                csvEscape(profile.preferred_weight_unit),
                csvEscape(profile.preferred_drink_unit),
                csvEscape(profile.alcohol_tracking_enabled),
                csvEscape(profile.widgets_enabled),
                csvEscape(formatLocalDateTime(profile.created_at, tz)),
                csvEscape(formatLocalDateTime(profile.updated_at, tz)),
            ].join(","),
        );
    }
    return rows.join("\n");
}

/**
 * The archive's contents, in order. Exported so callers that describe the
 * export to a human — the tool's response text, the site copy and its test —
 * pin their claim to this list instead of restating it and drifting from it.
 */
export const EXPORT_ARCHIVE_FILES = [
    "meals.csv",
    "meal_items.csv",
    "water.csv",
    "weight.csv",
    "goals.csv",
    "goal_days.csv",
    "profile.csv",
    "README.txt",
] as const;

type ExportArchiveFile = (typeof EXPORT_ARCHIVE_FILES)[number];

/**
 * The plain-text README shipped inside the archive. It is the first thing a
 * human opens, so it answers the questions the CSVs cannot: which zone the wall
 * clocks are in and whether that zone was actually chosen, which columns are in
 * milligrams rather than grams, and which of these files can be fed back in.
 */
export function buildExportReadme(opts: {
    generatedAt: Date;
    tz: string;
    tzConfigured: boolean;
    weightUnit: WeightUnit;
    counts: {
        meals: number;
        water: number;
        weight: number;
        meal_items: number;
        goal_days: number;
    };
}): string {
    const { generatedAt, tz, tzConfigured, weightUnit, counts } = opts;
    const rows = (n: number) => `${n} row${n === 1 ? "" : "s"}`;

    // Stated outright rather than left to inference: an unconfigured timezone
    // silently means UTC everywhere in this server, and someone reading their
    // own wall clocks back needs to know whether the times they are looking at
    // are theirs or UTC's before they interpret a single one of them.
    const tzNote = tzConfigured
        ? `Every timestamp in this archive is a local wall clock in ${tz}, the timezone set on your account. Each file repeats it in a "timezone" column so no file has to be read next to this one.`
        : `No timezone has ever been set on this account, so every timestamp in this archive is expressed in UTC (that is also what the server assumes when it buckets your days). Set one with set_timezone and export again if you want your own wall clock. Each file repeats the zone in a "timezone" column.`;

    return [
        "Foodable — full data export",
        "================================",
        "",
        `Generated ${formatLocalDateTime(generatedAt, tz)} (${tz}).`,
        "",
        tzNote,
        "",
        "Files",
        "-----",
        `meals.csv     ${rows(counts.meals)} — every meal you have logged: time, description, calories and macros.`,
        `meal_items.csv ${rows(counts.meal_items)} — foods and recipe portions that make up a meal, keyed by meal_id. Empty (header only) when meals were logged as free text. Not re-imported.`,
        `water.csv     ${rows(counts.water)} — every water entry, in millilitres.`,
        `weight.csv    ${rows(counts.weight)} — every weigh-in, as stored grams and as ${weightUnit}.`,
        "goals.csv     your current daily targets — one row, or a header alone if you have never set goals.",
        `goal_days.csv ${rows(counts.goal_days)} — per-day goal overrides, one row per calendar day; header only when you have none.`,
        "profile.csv   your settings: timezone, preferred units, and display toggles — one row, or a header alone if you have no profile yet.",
        "README.txt    this file.",
        "",
        "Units",
        "-----",
        "The unit is part of every column name, because these columns do not all agree:",
        "  * _g columns are grams; alcohol_g and daily_alcohol_g are grams of pure ethanol, not the volume of the drink.",
        "  * caffeine_mg and daily_caffeine_mg are MILLIGRAMS, unlike every gram column beside them. A cup of coffee is about 95 mg.",
        "  * amount_ml and daily_water_ml are millilitres.",
        `  * weight_g and target_weight_g are grams — the canonical form the server stores. weight.csv also gives weight_display in ${weightUnit}, with weight_unit naming it, so you do not have to divide anything by hand.`,
        "  * calories are kcal.",
        "An empty cell means nothing was ever recorded there. It does not mean zero — a meal logged before caffeine tracking existed has an empty caffeine_mg, not a 0.",
        "",
        "Re-importing",
        "------------",
        "Only meals.csv can be read back in. Hand it to start_meal_import (which parses it in your browser) or to bulk_import_meals; its column names are exactly the ones the importer expects, and re-importing the same file twice is a no-op rather than a set of duplicates.",
        "water.csv, weight.csv, goals.csv, goal_days.csv, profile.csv and meal_items.csv are export-only for now — there is no import path for them, so keep this archive if you want that history back.",
        "",
    ].join("\n");
}

export interface FullExportResult {
    counts: {
        meals: number;
        water: number;
        weight: number;
        meal_items: number;
        goal_days: number;
    };
    goals: boolean;
    profile: boolean;
    /** Absent only when the account has nothing at all to export. */
    url?: string;
    /** Same archive as `url`, without a host — safe to redirect to. */
    downloadPath?: string;
}

/**
 * Build the whole-account archive — every log, the goals and the profile —
 * upsert it into `export_archives` (one row per user, so each export
 * overwrites the previous one), and return a signed download link to
 * `GET /exports/:token`
 * valid for EXPORT_TTL_SECONDS. This is the only export path: a meals-only CSV
 * tool used to sit beside it, and the archive absorbed it, which is why
 * `buildMealsCsv` still emits exactly the columns the importer reads.
 */
export async function exportAllData(
    userId: string,
    store: ExportArchiveStore = liveExportArchiveStore(),
    baseUrl?: string,
): Promise<FullExportResult> {
    // One round of five independent queries rather than five awaited in turn:
    // an account with years of history pages through meals, water and weight,
    // and serialising those pushes the tool past the point where a host gives
    // up on it.
    const [meals, mealItems, water, weight, goals, goalDays, profile] =
        await Promise.all([
            getAllMeals(userId),
            getAllMealItems(userId),
            getAllWater(userId),
            getAllWeight(userId),
            getNutritionGoals(userId),
            getAllGoalDays(userId),
            getProfile(userId),
        ]);

    const counts = {
        meals: meals.length,
        water: water.length,
        weight: weight.length,
        meal_items: mealItems.length,
        goal_days: goalDays.length,
    };

    // Both preferences come off the profile row already in hand. The
    // getUserTimezone / getPreferredWeightUnit wrappers each run their own
    // `select * from profiles` (see src/db/profiles.ts), so calling
    // them here would repeat an identical query twice for no new information.
    const configuredTz = timezoneFromProfile(profile);
    const tz = configuredTz ?? "UTC";
    // Display path: coalesce a never-chosen preference to kg rather than
    // refusing, the way pickWriteUnit does for writes. weight_g is beside it
    // and is unambiguous, so a wrong guess here is cosmetic, not lossy.
    const weightUnit: WeightUnit = isWeightUnit(profile?.preferred_weight_unit)
        ? profile.preferred_weight_unit
        : "kg";

    // Nothing logged, no goals and no profile row at all: hand back empty
    // counts and no link rather than uploading six headers and a README. Any
    // data whatsoever — including a lone profile row — produces the full
    // six-file archive, so the shape never depends on which tables were empty.
    if (
        counts.meals === 0 &&
        counts.water === 0 &&
        counts.weight === 0 &&
        counts.goal_days === 0 &&
        !goals &&
        !profile
    ) {
        return { counts, goals: false, profile: false };
    }

    const generatedAt = clockNow();
    // Keyed by the exported constant, so a file added to the archive without
    // being named in EXPORT_ARCHIVE_FILES (or the reverse) is a type error
    // rather than a README that describes an archive nobody ships.
    const contents: Record<ExportArchiveFile, string> = {
        // The one re-importable file in the archive, and the reason
        // buildMealsCsv is still its own builder: its headers are the
        // importer's column aliases, so a column renamed for the look of it
        // here breaks a re-import silently.
        "meals.csv": buildMealsCsv(meals, tz),
        "meal_items.csv": buildMealItemsCsv(
            mealItemsForCsv(mealItems, meals),
            tz,
        ),
        "water.csv": buildWaterCsv(water, tz),
        "weight.csv": buildWeightCsv(weight, tz, weightUnit),
        "goals.csv": buildGoalsCsv(goals, tz),
        "goal_days.csv": buildGoalDaysCsv(goalDays, tz),
        "profile.csv": buildProfileCsv(profile, tz),
        "README.txt": buildExportReadme({
            generatedAt,
            tz,
            tzConfigured: configuredTz !== null,
            weightUnit,
            counts,
        }),
    };
    const entries: ZipEntry[] = EXPORT_ARCHIVE_FILES.map((name) => ({
        name,
        data: contents[name],
    }));
    const archive = buildZip(entries, generatedAt);

    // One row per user in export_archives: each export overwrites the last. The
    // row cascades away when the account is deleted.
    await store.put(userId, archive, EXPORT_TTL_SECONDS);
    const token = signExportToken(
        userId,
        nowMs() + EXPORT_TTL_SECONDS * 1000,
        resolveSessionSigningSecret(),
    );
    const downloadPath = `/exports/${token}`;
    const url = baseUrl ? `${baseUrl}${downloadPath}` : undefined;

    return {
        counts,
        goals: goals !== null,
        profile: profile !== null,
        url,
        downloadPath,
    };
}

/**
 * Delete export files older than the link TTL. Runs as a background sweep so no
 * export file outlives its signed URL by more than one sweep interval, even
 * across server restarts and for users who never export again.
 */
export async function sweepStaleExports(
    store: ExportArchiveStore = liveExportArchiveStore(),
): Promise<void> {
    await store.sweepExpired();
}

// Per instance by design: overlap guard for export archive expiry; deletes are safe concurrently in Postgres.
let sweepRunning = false;

/** Start the periodic export-cleanup sweep. Call once at server startup. */
export function startExportCleanup(): void {
    setInterval(() => {
        if (sweepRunning) return;
        sweepRunning = true;
        sweepStaleExports().finally(() => {
            sweepRunning = false;
        });
    }, SWEEP_INTERVAL_MS);
}
