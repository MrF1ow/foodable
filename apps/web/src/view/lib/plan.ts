// The household's week plan: recipes planned on a day and a meal slot. This
// file is the store seam (types, the input checks both stores share, and an
// in-memory twin of the Postgres adapter); planning logic builds on it.

export const PLAN_SLOTS = ["breakfast", "lunch", "dinner", "snack"] as const;
export type PlanSlot = (typeof PLAN_SLOTS)[number];

export type RecipePlan = {
    id: string;
    householdId: string;
    recipeId: string;
    /** The calendar day as `YYYY-MM-DD`, with no time zone. */
    date: string;
    slot: PlanSlot;
    /**
     * With people named, the sum of their saved portions when the plan was
     * written; readers count their portions as saved now (`countedServings`),
     * never this number.
     */
    servings: number;
    /**
     * The people eating it, whose versions of the recipe the plan's needs are
     * totalled from (each at their saved portion count, and nobody else eats
     * it); empty or absent when nobody is named and the servings count at the
     * base recipe. The stores always fill it in.
     */
    memberIds?: string[];
    /** Who planned it; null once that login is gone. */
    createdBy: string | null;
    createdAt: string;
    /**
     * The repeating plan this entry is a day of; absent on a one-off plan.
     * Such an entry is worked out on read (`expandRules`), not stored: its id
     * is `rule:<rule id>:<day>` (`ruleEntryId`).
     */
    ruleId?: string;
};
export const PLAN_REPEATS = [
    "once",
    "weekly",
    "daily",
    "weekdays",
    "days",
] as const;
export type PlanRepeat = (typeof PLAN_REPEATS)[number];
export class PlanInputError extends Error {
    readonly code = "plan_input" as const;

    constructor(message: string) {
        super(message);
        this.name = "PlanInputError";
    }
}
/** A real calendar day written `YYYY-MM-DD`. */
export function isPlanDate(value: unknown): value is string {
    if (typeof value !== "string") return false;
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
    if (!match) return false;
    const year = Number(match[1]);
    const month = Number(match[2]);
    const day = Number(match[3]);
    if (year < 1) return false;
    const probe = new Date(0);
    probe.setUTCFullYear(year, month - 1, day);
    return (
        probe.getUTCFullYear() === year &&
        probe.getUTCMonth() === month - 1 &&
        probe.getUTCDate() === day
    );
}

export function checkPlanDate(value: unknown): string {
    if (!isPlanDate(value)) {
        throw new PlanInputError("A plan date must be a day like 2026-11-12.");
    }
    return value;
}
/** The id of one day of a repeat: `rule:<rule id>:<yyyy-mm-dd>`. */
export function ruleEntryId(ruleId: string, date: string): string {
    return `rule:${ruleId}:${date}`;
}

const RULE_ENTRY_RE =
    /^rule:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):(\d{4}-\d{2}-\d{2})$/i;

/** The repeat and day a `rule:<id>:<day>` names; null for any other id. */
export function parseRuleEntryId(
    id: string,
): { ruleId: string; date: string } | null {
    const match = RULE_ENTRY_RE.exec(id);
    if (!match || !isPlanDate(match[2])) return null;
    return { ruleId: match[1]!.toLowerCase(), date: match[2]! };
}
/** Position of a slot within the day, for ordering. */
export function planSlotRank(slot: PlanSlot): number {
    return PLAN_SLOTS.indexOf(slot);
}
