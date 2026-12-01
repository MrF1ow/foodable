import { now as clockNow } from "../domain/clock.js";
import { isWeightUnit, type WeightUnit } from "../domain/units.js";
import { isDrinkUnit, type DrinkUnit } from "../alcohol.js";
import { definedColumns, maybeOne, one, run } from "./sql.js";

// ---------- Profiles ----------

export interface Profile {
    user_id: string;
    // null means "never set with set_timezone" — the column has no default
    // to fall back on that would be distinguishable from a deliberate
    // choice, so every reader must coalesce this explicitly (see
    // timezoneFromProfile / getUserTimezone below). Do not read this
    // directly to decide whether a timezone is "configured" outside those
    // two: that was #99 — a row can exist (any set_* tool creates one) with
    // this still null.
    timezone: string | null;
    preferred_weight_unit: WeightUnit | null;
    widgets_enabled: boolean;
    alcohol_tracking_enabled: boolean;
    preferred_drink_unit: DrinkUnit | null;
    // Optional nutrients this member has switched off (Settings › Nutrients
    // shown). Optional on the type so a Profile built without it stays valid;
    // a missing value means none are hidden. Read through
    // hiddenNutrientsFromProfile.
    hidden_nutrients?: string[];
    theme: "light" | "dark" | null;
    created_at: string;
    updated_at: string;
}

const PROFILES = "profiles";

function patchKeys(keys: string[]): [string, ...string[]] {
    return keys as [string, ...string[]];
}

function profileError(context: string, err: unknown): Error {
    const message = err instanceof Error ? err.message : String(err);
    return new Error(`Failed to ${context}: ${message}`);
}

export async function getProfile(userId: string): Promise<Profile | null> {
    return run(async (tx) => {
        try {
            return await maybeOne<Profile>(
                tx,
                tx`
                    select *
                    from ${tx.unsafe(PROFILES)}
                    where user_id = ${userId}
                `,
                "get profile",
            );
        } catch (err) {
            throw profileError("get profile", err);
        }
    });
}

// Returns the timezone the user actually chose with set_timezone, or null if
// they never have — regardless of whether a profile row exists. Callers that
// need to know whether the timezone is *configured* (as opposed to what to
// display) must use this, not `profile !== null`.
export function timezoneFromProfile(
    profile: Profile | null | undefined,
): string | null {
    return profile?.timezone ?? null;
}

export async function getUserTimezone(userId: string): Promise<string> {
    return timezoneFromProfile(await getProfile(userId)) ?? "UTC";
}

// Returns the user's saved weight-unit preference, or null if they have never
// chosen one. Write paths use null to refuse guessing; display paths coalesce
// to "kg". Mirrors timezoneFromProfile — a caller that
// already has a fetched profile (get_profile needs all five preferences at
// once) should use this instead of the *FromProfile-less
// getPreferredWeightUnit, which was the one preference without a pure
// derivation until this existed.
export function preferredWeightUnitFromProfile(
    profile: Profile | null | undefined,
): WeightUnit | null {
    const unit = profile?.preferred_weight_unit;
    return isWeightUnit(unit) ? unit : null;
}

export async function getPreferredWeightUnit(
    userId: string,
): Promise<WeightUnit | null> {
    return preferredWeightUnitFromProfile(await getProfile(userId));
}

// The three display preferences below come in two halves: a pure
// *FromProfile derivation over an already-fetched row, and a thin fetching
// wrapper kept for existing call sites. A caller that needs more than one of
// them (buildMcpServer needs all three) should call getProfile once and derive
// locally — each wrapper is its own `select * from profiles` round trip, so
// chaining them multiplies an identical query by the number of preferences
// read.

// Whether in-chat widgets should be shown for this user. Defaults to true when
// no profile exists yet, or (for backward compatibility) when the column is
// absent — widgets are on for everyone until a user explicitly opts out.
export function widgetsEnabledFromProfile(
    profile: Profile | null | undefined,
): boolean {
    return profile?.widgets_enabled ?? true;
}

export async function getWidgetsEnabled(userId: string): Promise<boolean> {
    return widgetsEnabledFromProfile(await getProfile(userId));
}

// Whether alcohol should be surfaced for this user. Defaults to false when no
// profile exists yet, or when the column is absent — alcohol tracking is opt-in,
// so the fallback must be "off". Storage is unaffected: alcohol explicitly
// passed is always persisted, this only gates display.
//
// The `?? false` is not a stylistic default: flipping it turns the opt-in into
// an opt-out and starts surfacing alcohol — including the trace alcohol that
// third-party recipe exports carry — to users who never asked to see it, which
// is the documented harm this toggle exists to prevent.
export function alcoholTrackingEnabledFromProfile(
    profile: Profile | null | undefined,
): boolean {
    return profile?.alcohol_tracking_enabled ?? false;
}

export async function getAlcoholTrackingEnabled(
    userId: string,
): Promise<boolean> {
    return alcoholTrackingEnabledFromProfile(await getProfile(userId));
}

// Returns the user's saved drink-unit preference, or null if they have never
// chosen one. Display paths coalesce null to "us"; storage stays in grams of
// ethanol either way. The isDrinkUnit guard is load-bearing: the column is
// free-form text to the client, so anything unrecognised must degrade to "no
// preference" rather than flow into a Record<DrinkUnit, …> lookup as undefined.
export function preferredDrinkUnitFromProfile(
    profile: Profile | null | undefined,
): DrinkUnit | null {
    const unit = profile?.preferred_drink_unit;
    return isDrinkUnit(unit) ? unit : null;
}

export async function getPreferredDrinkUnit(
    userId: string,
): Promise<DrinkUnit | null> {
    return preferredDrinkUnitFromProfile(await getProfile(userId));
}

// The nutrients a member can hide. Alcohol is not one of them: it has its own
// opt-in, alcohol_tracking_enabled. The database check allows exactly these.
export const HIDEABLE_NUTRIENTS = ["fiber", "sugar", "caffeine"] as const;
export type HideableNutrient = (typeof HIDEABLE_NUTRIENTS)[number];

export function isHideableNutrient(value: unknown): value is HideableNutrient {
    return (
        typeof value === "string" &&
        (HIDEABLE_NUTRIENTS as readonly string[]).includes(value)
    );
}

// The nutrients this member has switched off, in canonical order. A missing
// row, a missing column and an unrecognised stored value all read as "not
// hidden": hiding is the opt-out, so a doubt must keep the nutrient visible.
export function hiddenNutrientsFromProfile(
    profile: Profile | null | undefined,
): HideableNutrient[] {
    const stored = profile?.hidden_nutrients;
    if (!Array.isArray(stored)) return [];
    return HIDEABLE_NUTRIENTS.filter((n) => stored.includes(n));
}

export async function getHiddenNutrients(
    userId: string,
): Promise<HideableNutrient[]> {
    return hiddenNutrientsFromProfile(await getProfile(userId));
}

// Upsert the fields provided in `patch`, leaving other columns untouched. On
// first insert, an omitted column falls back to its DB default where one
// exists (widgets_enabled: true, alcohol_tracking_enabled: false); timezone,
// preferred_weight_unit and preferred_drink_unit have none and land as NULL,
// meaning "never chosen".
export async function upsertProfile(
    userId: string,
    patch: {
        timezone?: string;
        preferred_weight_unit?: WeightUnit | null;
        widgets_enabled?: boolean;
        alcohol_tracking_enabled?: boolean;
        preferred_drink_unit?: DrinkUnit | null;
        hidden_nutrients?: readonly string[];
        theme?: "light" | "dark" | null;
    },
): Promise<Profile> {
    const payload: Record<string, unknown> = {
        user_id: userId,
        updated_at: clockNow().toISOString(),
    };
    if (patch.timezone !== undefined) payload.timezone = patch.timezone;
    // null is meaningful here (clears the preference), so only skip `undefined`.
    if (patch.preferred_weight_unit !== undefined)
        payload.preferred_weight_unit = patch.preferred_weight_unit;
    if (patch.widgets_enabled !== undefined)
        payload.widgets_enabled = patch.widgets_enabled;
    if (patch.alcohol_tracking_enabled !== undefined)
        payload.alcohol_tracking_enabled = patch.alcohol_tracking_enabled;
    // null is meaningful here too (clears the preference).
    if (patch.preferred_drink_unit !== undefined)
        payload.preferred_drink_unit = patch.preferred_drink_unit;
    if (patch.theme !== undefined) payload.theme = patch.theme;

    return run(async (tx) => {
        // Bound as a text[] here, inside the transaction, because the array
        // binder lives on it. An unknown value is refused by the column's
        // check constraint, not filtered, so a bad write fails loudly.
        if (patch.hidden_nutrients !== undefined)
            payload.hidden_nutrients = tx.array(
                [...patch.hidden_nutrients],
                "text",
            );
        const { row, keys } = definedColumns(payload);
        const updateKeys = keys.filter((k) => k !== "user_id");
        const setClause = updateKeys
            .map((k) => `${k} = excluded.${k}`)
            .join(", ");
        try {
            return await one<Profile>(
                tx,
                tx`
                    insert into ${tx.unsafe(PROFILES)} ${tx(row, ...patchKeys(keys))}
                    on conflict (user_id) do update set ${tx.unsafe(setClause)}
                    returning *
                `,
                "save profile",
            );
        } catch (err) {
            throw profileError("save profile", err);
        }
    });
}

// Switch one nutrient's display off (hidden) or back on, in one statement so
// two switches flipped at once, from two forms or two devices, cannot overwrite
// each other: the list is edited where it is stored, not read, changed and
// written back. A member with no profile row gets one. The result is sorted
// and has no duplicates, so repeating a request changes nothing.
export async function setNutrientHidden(
    userId: string,
    nutrient: HideableNutrient,
    hidden: boolean,
): Promise<Profile> {
    return run(async (tx) => {
        try {
            return await one<Profile>(
                tx,
                tx`
                    insert into ${tx.unsafe(PROFILES)} (user_id, hidden_nutrients, updated_at)
                    values (
                        ${userId},
                        case when ${hidden}::boolean
                            then array[${nutrient}::text]
                            else '{}'::text[]
                        end,
                        now()
                    )
                    on conflict (user_id) do update set
                        hidden_nutrients = case when ${hidden}::boolean
                            then array(
                                select distinct n
                                from unnest(
                                    profiles.hidden_nutrients || ${nutrient}::text
                                ) as n
                                order by n
                            )
                            else array_remove(profiles.hidden_nutrients, ${nutrient}::text)
                        end,
                        updated_at = now()
                    returning *
                `,
                "save hidden nutrients",
            );
        } catch (err) {
            throw profileError("save hidden nutrients", err);
        }
    });
}
