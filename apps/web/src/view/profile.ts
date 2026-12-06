// A person's own settings as the api answers them (`GET /api/v1/profile/profiles/me`),
// read the way Settings shows them. Pure: no database, no api.
import type { ApiSchemas } from "@foodable/contract";

export type ApiProfile = ApiSchemas["ProfileOut"];

/** The nutrients a person can hide, in the order Settings lists them. */
export const HIDEABLE_NUTRIENTS = ["fiber", "sugar", "caffeine"] as const;
export type HideableNutrient = (typeof HIDEABLE_NUTRIENTS)[number];

export function isHideableNutrient(value: string): value is HideableNutrient {
    return (HIDEABLE_NUTRIENTS as readonly string[]).includes(value);
}

/** The hidden nutrients, in Settings' order. */
export function hiddenNutrients(profile: ApiProfile): HideableNutrient[] {
    return HIDEABLE_NUTRIENTS.filter((n) =>
        profile.hidden_nutrients.includes(n),
    );
}

/** The drink unit the goals and the log show alcohol in; null with tracking off. */
export function alcoholUnit(profile: ApiProfile): "us" | "uk" | null {
    return profile.alcohol_tracking_enabled
        ? (profile.preferred_drink_unit ?? "us")
        : null;
}

/** The person's zone, UTC when none is set. */
export function profileTimezone(profile: ApiProfile): string {
    return profile.timezone?.trim() || "UTC";
}
