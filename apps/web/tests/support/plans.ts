// The week plan's rows for the web's database tests: one-off plans and repeats
// written as plain SQL, and the entries a date range shows read back the way
// the TS store listed them (d3bb0311 `expandRules` / `planEntries`), so a
// test checks what the api wrote against that reference, not against itself.
import type { SQL } from "bun";
import { PLAN_SLOTS, ruleEntryId } from "../../src/view/lib/plan.js";

export type PlanEntry = {
    id: string;
    ruleId?: string;
    householdId: string;
    recipeId: string;
    date: string;
    slot: string;
    servings: number;
    memberIds: string[];
    createdBy: string | null;
    createdAt: string;
};

const DAY_MS = 86_400_000;
const dayNumber = (date: string) =>
    Math.round(Date.parse(`${date}T00:00:00Z`) / DAY_MS);
const dateOfDayNumber = (day: number) =>
    new Date(day * DAY_MS).toISOString().slice(0, 10);
const weekday = (day: number) => new Date(day * DAY_MS).getUTCDay();

/** `date` moved by `days` calendar days. */
export function shiftDate(date: string, days: number): string {
    return dateOfDayNumber(dayNumber(date) + days);
}

/** Today in a household with no time zone set (UTC), as the api counts it. */
export function utcToday(): string {
    return new Date().toISOString().slice(0, 10);
}

type RuleRow = {
    id: string;
    household_id: string;
    recipe_id: string;
    meal: string;
    servings: number;
    starts_on: string;
    rule: string;
    days: number[];
    ends_on: string | null;
    skipped_on: string[];
    member_ids: string[];
    created_by: string | null;
    created_at: string;
};

function covers(rule: RuleRow, day: number): boolean {
    switch (rule.rule) {
        case "once":
            return day === dayNumber(rule.starts_on);
        case "daily":
            return true;
        case "weekly":
            return weekday(day) === weekday(dayNumber(rule.starts_on));
        case "weekdays":
            return weekday(day) >= 1 && weekday(day) <= 5;
        case "days":
            return rule.days.includes(weekday(day));
        default:
            throw new Error(`plan_rules row ${rule.id} has rule ${rule.rule}`);
    }
}

const slotRank = (slot: string) =>
    (PLAN_SLOTS as readonly string[]).indexOf(slot);

/** The household's one-off plans and repeat days from `from` to `to`, both included. */
export async function listPlans(
    sql: SQL,
    householdId: string,
    from: string,
    to: string,
): Promise<PlanEntry[]> {
    const oneOffs = await sql`
        select id::text as id, household_id::text as household_id,
            recipe_id::text as recipe_id, date::text as date, slot,
            servings::float8 as servings, member_ids::text[] as member_ids,
            created_by::text as created_by, created_at::text as created_at
        from public.recipe_plans
        where household_id = ${householdId} and date between ${from} and ${to}
    `;
    const rules = (await sql`
        select id::text as id, household_id::text as household_id,
            recipe_id::text as recipe_id, meal, servings::float8 as servings,
            starts_on::text as starts_on, rule, days::int[] as days,
            ends_on::text as ends_on, skipped_on::text[] as skipped_on,
            member_ids::text[] as member_ids, created_by::text as created_by,
            created_at::text as created_at
        from public.plan_rules
        where household_id = ${householdId}
    `) as RuleRow[];
    const entries: PlanEntry[] = oneOffs.map((row: any) => ({
        id: row.id,
        householdId: row.household_id,
        recipeId: row.recipe_id,
        date: row.date,
        slot: row.slot,
        servings: Number(row.servings),
        memberIds: row.member_ids ?? [],
        createdBy: row.created_by,
        createdAt: row.created_at,
    }));
    const first = dayNumber(from);
    const last = dayNumber(to);
    for (const rule of rules) {
        const start = Math.max(first, dayNumber(rule.starts_on));
        const end = Math.min(
            last,
            rule.ends_on === null ? last : dayNumber(rule.ends_on),
        );
        for (let day = start; day <= end; day++) {
            const date = dateOfDayNumber(day);
            if (!covers(rule, day) || (rule.skipped_on ?? []).includes(date))
                continue;
            entries.push({
                id: ruleEntryId(rule.id, date),
                ruleId: rule.id,
                householdId: rule.household_id,
                recipeId: rule.recipe_id,
                date,
                slot: rule.meal,
                servings: Number(rule.servings),
                memberIds: rule.member_ids ?? [],
                createdBy: rule.created_by,
                createdAt: rule.created_at,
            });
        }
    }
    return entries.sort(
        (a, b) =>
            a.date.localeCompare(b.date) ||
            slotRank(a.slot) - slotRank(b.slot) ||
            a.createdAt.localeCompare(b.createdAt) ||
            a.id.localeCompare(b.id),
    );
}

/** A one-off plan row. */
export async function addPlan(
    sql: SQL,
    plan: {
        householdId: string;
        recipeId: string;
        date: string;
        slot: string;
        servings?: number;
        createdBy?: string | null;
    },
): Promise<{ id: string }> {
    const [row] = await sql`
        insert into public.recipe_plans (household_id, recipe_id, date, slot, servings, created_by)
        values (
            ${plan.householdId}, ${plan.recipeId}, ${plan.date}, ${plan.slot},
            ${plan.servings ?? 1}, ${plan.createdBy ?? null}
        )
        returning id::text as id
    `;
    return { id: row.id as string };
}

/** A repeat row. */
export async function addRule(
    sql: SQL,
    rule: {
        householdId: string;
        recipeId: string;
        slot: string;
        servings?: number;
        startsOn: string;
        repeat: string;
        days?: number[];
        endsOn?: string | null;
        createdBy?: string | null;
    },
): Promise<{ id: string }> {
    const [row] = await sql`
        insert into public.plan_rules (
            household_id, recipe_id, meal, servings, starts_on, rule, days,
            ends_on, created_by
        )
        values (
            ${rule.householdId}, ${rule.recipeId}, ${rule.slot}, ${rule.servings ?? 1},
            ${rule.startsOn}, ${rule.repeat}, ${sql.array(rule.days ?? [], "int2")},
            ${rule.endsOn ?? null}, ${rule.createdBy ?? null}
        )
        returning id::text as id
    `;
    return { id: row.id as string };
}

/** The repeat ends the day before `date`. */
export async function endRuleBefore(
    sql: SQL,
    ruleId: string,
    date: string,
): Promise<void> {
    await sql`
        update public.plan_rules set ends_on = ${shiftDate(date, -1)}
        where id = ${ruleId}
    `;
}

/** One day of a repeat skipped (`<rule id>:<date>` entry id). */
export async function skipRuleDay(
    sql: SQL,
    ruleId: string,
    date: string,
): Promise<void> {
    await sql`
        update public.plan_rules
        set skipped_on = array_append(skipped_on, ${date}::date)
        where id = ${ruleId}
    `;
}
