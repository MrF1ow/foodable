// Household rows the web renders, in the shapes its pages take them. Types and
// pure checks only: the api reads and writes them.

/** A household invite, as Settings › Household lists it. */
export type HouseholdInvite = {
    id: string;
    householdId: string;
    createdBy: string | null;
    createdAt: string;
    expiresAt: string;
    usedAt: string | null;
    usedBy: string | null;
};

const UUID_RE =
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Whether `id` can name an invite: anything else would fail the uuid cast. */
export function isInviteId(id: string): boolean {
    return UUID_RE.test(id);
}

/** An AI app a member has connected, as Settings › AI connections lists it. */
export interface AiConnection {
    /** Null for tokens issued before clients were recorded. */
    clientId: string | null;
    /** The registered client's name, null when it has none. */
    clientName: string | null;
    firstConnectedAt: Date;
    lastUsedAt: Date | null;
}

// The nutrients a member can hide. Alcohol is not one of them: it has its own
// opt-in, alcohol_tracking_enabled. The database check allows exactly these.
export const HIDEABLE_NUTRIENTS = ["fiber", "sugar", "caffeine"] as const;
export type HideableNutrient = (typeof HIDEABLE_NUTRIENTS)[number];
