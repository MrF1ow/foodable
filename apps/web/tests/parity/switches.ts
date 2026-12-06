// The delete switches of Settings › AI connections, set for one recorded call
// or page and put back to the seed's value afterwards (CallSpec.switches in
// scripts/parity/calls.ts). They are plain SQL on purpose: the Python replay
// does the same two statements, and nothing here goes through the server.
//
//   household "off"  households.household_preferences gets
//                    {"agents.destructive_allowed": false}; the seed has the
//                    key unset, which reads as On
//   person "on"      household_members.agents_can_delete = true for the acting
//                    person; the seed has it true for the owner, false for
//                    everyone else
import type { Actor, CallSpec } from "../../../../scripts/parity/calls.js";
import { seedId } from "./spec.js";

/** The slice of Bun's SQL the switches use. */
type Sql = (
    strings: TemplateStringsArray,
    ...values: unknown[]
) => PromiseLike<unknown>;

/** The seed's user number of each actor that is a person. */
const SEED_USER: Partial<Record<Actor, number>> = {
    owner: 1,
    admin: 2,
    member: 3,
    nohome: 4,
};

export type Switches = NonNullable<CallSpec["switches"]>;

/**
 * Sets what `switches` asks for and returns the call that puts the seed back.
 * Run it before the call's first snapshot and the restore after its last, so
 * the switch is never one of the rows the call changed.
 */
export async function applySwitches(
    sql: Sql,
    switches: Switches | undefined,
    as: Actor,
): Promise<() => Promise<void>> {
    const undo: (() => Promise<void>)[] = [];
    if (switches?.household === "off") {
        await sql`
            update public.households
            set household_preferences = jsonb_set(
                coalesce(household_preferences, '{}'::jsonb),
                '{agents.destructive_allowed}', 'false'::jsonb)
        `;
        undo.push(async () => {
            await sql`
                update public.households
                set household_preferences =
                    household_preferences - 'agents.destructive_allowed'
            `;
        });
    }
    if (switches?.person === "on") {
        const n = SEED_USER[as];
        if (n === undefined)
            throw new Error(`${as} has no switch of her own to turn on`);
        const id = seedId("user", n);
        await sql`
            update public.household_members set agents_can_delete = true
            where user_id = ${id}::uuid
        `;
        // The seed has the owner's On and every other person's Off.
        const seed = as === "owner";
        undo.push(async () => {
            await sql`
                update public.household_members set agents_can_delete = ${seed}
                where user_id = ${id}::uuid
            `;
        });
    }
    return async () => {
        for (const step of undo.reverse()) await step();
    };
}
