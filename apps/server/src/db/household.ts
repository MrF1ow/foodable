import {
    addHouseholdMember,
    householdConfigFromRow,
    householdConfigToColumns,
    HouseholdAlreadyExistsError,
    type AddMemberResult,
    type AddMemberRpc,
    type AuthUserAdmin,
    type HouseholdConfig,
    type MemberDraft,
    type MemberRole,
    setSocialReaderEnabled,
} from "../household.js";
import { AlreadyRegisteredError, signUp } from "../domain/auth.js";
import {
    AGENTS_DESTRUCTIVE_ALLOWED_KEY,
    GROCERY_DEFAULT_STORE_KEY,
    GROCERY_USE_USUAL_STORE_KEY,
} from "../domain/settings.js";
import { SCORE_DEFAULT_KEY } from "../domain/score-settings.js";
import { liveAuthStore } from "./users.js";
import { getProfile, type Profile } from "./profiles.js";
import { deleteAllUserData } from "./nutrition.js";
import { runAsSystem } from "./actor.js";
import { maybeOne, rows, run } from "./sql.js";

export type HouseholdMembership = {
    householdId: string;
    userId: string;
    role: MemberRole;
    displayName: string;
};

const HOUSEHOLD_MEMBERS = "household_members";
const HOUSEHOLDS = "households";
const MEMBER_COLS = "household_id, user_id, role, display_name";

export async function getHouseholdMembership(
    userId: string,
    householdId?: string,
): Promise<HouseholdMembership | null> {
    return run(async (tx) => {
        try {
            const data = await maybeOne<{
                household_id: string;
                user_id: string;
                role: MemberRole;
                display_name: string;
            }>(
                tx,
                householdId != null
                    ? tx`
                          select ${tx.unsafe(MEMBER_COLS)}
                          from ${tx.unsafe(HOUSEHOLD_MEMBERS)}
                          where user_id = ${userId}
                            and household_id = ${householdId}
                      `
                    : tx`
                          select ${tx.unsafe(MEMBER_COLS)}
                          from ${tx.unsafe(HOUSEHOLD_MEMBERS)}
                          where user_id = ${userId}
                      `,
                "load household membership",
            );
            if (!data) return null;
            return membershipFromRow(data);
        } catch (err) {
            const message = err instanceof Error ? err.message : String(err);
            throw new Error(`Failed to load household membership: ${message}`);
        }
    });
}

// Whether the deploy has a household at all, for the first-user gate. Asked
// by a signed-in user who may belong to none, and row level security shows
// such a user no household, so it asks as the system. It returns only yes or
// no.
export async function householdExists(): Promise<boolean> {
    return runAsSystem("whether the deploy has a household", () =>
        householdExistsInTx(),
    );
}

async function householdExistsInTx(): Promise<boolean> {
    return run(async (tx) => {
        try {
            const data = await maybeOne<{ id: string }>(
                tx,
                tx`
                    select id
                    from ${tx.unsafe(HOUSEHOLDS)}
                    limit 1
                `,
                "load household",
            );
            return data != null;
        } catch (err) {
            const message = err instanceof Error ? err.message : String(err);
            throw new Error(`Failed to load household: ${message}`);
        }
    });
}

// The security definer functions below take a household id and act on it as
// their owner, so foodable_app may not call them: each runs as the system,
// and every caller checks first that the person may do it (the sign-up policy
// for a new household, the owner or a manager for members, roles, ownership
// and the bot token, the member themselves for their display name).

// `allowAdditional` comes from the deploy's sign-up policy (open only), never
// from the request.
export async function createHouseholdForCaller(
    userId: string,
    name: string,
    displayName: string,
    opts?: { allowAdditional?: boolean },
): Promise<string> {
    const allowAdditional = opts?.allowAdditional === true;
    return runAsSystem("creating a household after the sign-up check", () =>
        createHouseholdInTx(userId, name, displayName, allowAdditional),
    );
}

async function createHouseholdInTx(
    userId: string,
    name: string,
    displayName: string,
    allowAdditional: boolean,
): Promise<string> {
    return run(async (tx) => {
        try {
            const data = await maybeOne<{ id: string }>(
                tx,
                tx`
                    select public.create_household(
                        p_user_id => ${userId}::uuid,
                        p_name => ${name},
                        p_display_name => ${displayName},
                        p_allow_additional => ${allowAdditional}
                    ) as id
                `,
                "create household",
            );
            if (typeof data?.id !== "string" || data.id.length === 0) {
                throw new Error("Could not create the household.");
            }
            return data.id;
        } catch (err) {
            const message = err instanceof Error ? err.message : String(err);
            const lower = message.toLowerCase();
            if (
                lower.includes("household already exists") ||
                lower.includes("already in a household")
            ) {
                throw new HouseholdAlreadyExistsError();
            }
            throw new Error(message);
        }
    });
}

function membershipFromRow(data: {
    household_id: unknown;
    user_id: unknown;
    role: unknown;
    display_name: unknown;
}): HouseholdMembership {
    return {
        householdId: data.household_id as string,
        userId: data.user_id as string,
        role: data.role as MemberRole,
        displayName: data.display_name as string,
    };
}

export async function listHouseholdMembers(
    householdId: string,
): Promise<HouseholdMembership[]> {
    return run(async (tx) => {
        try {
            const data = await rows(
                tx,
                tx`
                    select ${tx.unsafe(MEMBER_COLS)}
                    from ${tx.unsafe(HOUSEHOLD_MEMBERS)}
                    where household_id = ${householdId}
                    order by display_name asc
                `,
            );
            return data.map((row) => membershipFromRow(row as never));
        } catch (err) {
            const message = err instanceof Error ? err.message : String(err);
            throw new Error(`Failed to list household members: ${message}`);
        }
    });
}

export async function getHouseholdOwnerProfile(
    householdId: string,
): Promise<Profile | null> {
    const members = await listHouseholdMembers(householdId);
    // oxlint-disable-next-line foodable/no-raw-role-check -- finds the owner's row; a data lookup, not a permission decision
    const owner = members.find((member) => member.role === "owner");
    if (!owner) return null;
    return getProfile(owner.userId);
}

function alreadyRegistered(message: string): boolean {
    const lower = message.toLowerCase();
    return (
        lower.includes("already been registered") ||
        lower.includes("already registered")
    );
}

function friendlyMemberError(message: string): string {
    const lower = message.toLowerCase();
    if (lower.includes("already in use")) {
        return "That login is already in use.";
    }
    if (lower.includes("not a household member")) {
        return "You must be a household member to add people.";
    }
    return message;
}

// Creating a member's login, and removing it again when adding them fails,
// writes another user's users row. Row level security keeps that row out of
// the acting owner's reach, so it runs as the system; the routes and tools
// that get here already checked the caller manages the household.
function liveAuthAdmin(): AuthUserAdmin {
    const store = liveAuthStore();
    return {
        async createUser({ email, password }) {
            try {
                const userId = await runAsSystem(
                    "creating a household member's login",
                    () => signUp(store, email, password),
                );
                return { ok: true, userId };
            } catch (err) {
                const message =
                    err instanceof Error ? err.message : String(err);
                if (
                    err instanceof AlreadyRegisteredError ||
                    alreadyRegistered(message)
                ) {
                    return {
                        ok: false,
                        alreadyRegistered: true,
                        error: message,
                    };
                }
                return {
                    ok: false,
                    alreadyRegistered: false,
                    error: message,
                };
            }
        },
        async deleteUser(userId) {
            const deleted = await runAsSystem(
                "removing a household member's login after adding them failed",
                () => store.deleteUser(userId),
            );
            if (!deleted) {
                throw new Error("User not found");
            }
        },
    };
}

function liveAddMemberRpc(): AddMemberRpc {
    return {
        async insertMember({ householdId, userId, displayName }) {
            try {
                const data = await runAsSystem(
                    "adding a household member after the manager check",
                    () =>
                        run(async (tx) => {
                            return await maybeOne<{ id: string }>(
                                tx,
                                tx`
                            select public.add_household_member(
                                p_household_id => ${householdId}::uuid,
                                p_auth_user_id => ${userId}::uuid,
                                p_display_name => ${displayName}
                            ) as id
                        `,
                                "add household member",
                            );
                        }),
                );
                if (typeof data?.id !== "string" || data.id.length === 0) {
                    return {
                        ok: false,
                        error: "Could not add the household member.",
                    };
                }
                return { ok: true, userId: data.id };
            } catch (err) {
                const message =
                    err instanceof Error ? err.message : String(err);
                return {
                    ok: false,
                    error: friendlyMemberError(message),
                };
            }
        },
    };
}

export async function addHouseholdMemberForHousehold(
    householdId: string,
    draft: MemberDraft,
    deps?: { auth: AuthUserAdmin; rpc?: AddMemberRpc },
): Promise<AddMemberResult> {
    return addHouseholdMember(
        {
            auth: deps?.auth ?? liveAuthAdmin(),
            rpc: deps?.rpc ?? liveAddMemberRpc(),
        },
        householdId,
        draft,
    );
}

/** Every household's id, for the draft sweep that runs for each in turn. */
export async function listHouseholdsForRecipeSweep(): Promise<
    { id: string }[]
> {
    return run(async (tx) => {
        const data = await rows<{ id: string }>(
            tx,
            tx`
                select id
                from ${tx.unsafe(HOUSEHOLDS)}
            `,
        );
        return data.map((row) => ({ id: String(row.id) }));
    });
}

function pluralsSameFoodFromRow(value: unknown): boolean {
    return value === true;
}

export async function getPluralsSameFood(
    householdId: string,
): Promise<boolean> {
    return run(async (tx) => {
        let data;
        try {
            data = await maybeOne<{ plurals_same_food: unknown }>(
                tx,
                tx`
                    select plurals_same_food
                    from ${tx.unsafe(HOUSEHOLDS)}
                    where id = ${householdId}
                `,
                "load plurals_same_food",
            );
        } catch (err) {
            const message = err instanceof Error ? err.message : String(err);
            throw new Error(`Failed to load plurals_same_food: ${message}`);
        }
        if (!data) {
            throw new Error("Failed to load plurals_same_food");
        }
        return pluralsSameFoodFromRow(data.plurals_same_food);
    });
}

export async function setPluralsSameFood(
    householdId: string,
    enabled: boolean,
): Promise<boolean> {
    return run(async (tx) => {
        let data;
        try {
            data = await maybeOne<{ plurals_same_food: unknown }>(
                tx,
                tx`
                    update ${tx.unsafe(HOUSEHOLDS)}
                    set plurals_same_food = ${enabled}
                    where id = ${householdId}
                    returning plurals_same_food
                `,
                "update plurals_same_food",
            );
        } catch (err) {
            const message = err instanceof Error ? err.message : String(err);
            throw new Error(`Failed to update plurals_same_food: ${message}`);
        }
        if (!data) {
            throw new Error("Failed to update plurals_same_food");
        }
        return pluralsSameFoodFromRow(data.plurals_same_food);
    });
}

export async function getHouseholdConfig(
    householdId: string,
): Promise<HouseholdConfig> {
    return run(async (tx) => {
        let data;
        try {
            data = await maybeOne(
                tx,
                tx`
                    select name, recipe_search_places, household_preferences
                    from ${tx.unsafe(HOUSEHOLDS)}
                    where id = ${householdId}
                `,
                "load household config",
            );
        } catch (err) {
            const message = err instanceof Error ? err.message : String(err);
            throw new Error(`Failed to load household config: ${message}`);
        }
        if (!data) {
            throw new Error("Failed to load household config");
        }
        const parsed = householdConfigFromRow(data as never);
        if (!parsed.ok) throw new Error(parsed.error);
        return parsed.value;
    });
}

export async function updateSocialReaderEnabled(
    householdId: string,
    reader: "tiktok" | "facebook",
    enabled: boolean,
): Promise<HouseholdConfig> {
    return updateHouseholdConfigLocked(householdId, (config) =>
        setSocialReaderEnabled(config, reader, enabled),
    );
}

/**
 * The save path for every household config change that builds on what is
 * stored: read, change and write in one transaction behind a lock on the
 * household row. Two saves at once run one after the other, so the second
 * reads the first's change and both land; without the lock each reads the old
 * config and the later write undoes the earlier one. `for no key update`
 * serialises the saves without blocking inserts into the tables that reference
 * the household (those take a key-share lock on it).
 */
export async function updateHouseholdConfigLocked(
    householdId: string,
    change: (current: HouseholdConfig) => HouseholdConfig,
): Promise<HouseholdConfig> {
    return run(async (tx) => {
        await tx`
            select 1
            from ${tx.unsafe(HOUSEHOLDS)}
            where id = ${householdId}
            for no key update
        `;
        const current = await getHouseholdConfig(householdId);
        return updateHouseholdConfig(householdId, change(current));
    });
}

/**
 * The plain write of a whole config. Writers that build on the stored config
 * save through `updateHouseholdConfigLocked`; call this directly only from
 * there or to seed a test.
 */
export async function updateHouseholdConfig(
    householdId: string,
    config: HouseholdConfig,
): Promise<HouseholdConfig> {
    return run(async (tx) => {
        const columns = householdConfigToColumns(config);
        let data;
        try {
            data = await maybeOne(
                tx,
                tx`
                    update ${tx.unsafe(HOUSEHOLDS)}
                    set
                        name = ${columns.name},
                        recipe_search_places = ${JSON.stringify(
                            columns.recipe_search_places,
                        )}::jsonb,
                        household_preferences = jsonb_set(
                            jsonb_set(
                                ${JSON.stringify(
                                    columns.household_preferences,
                                )}::jsonb,
                                '{restock,lastRunOn}',
                                coalesce(
                                    household_preferences
                                        ->'restock'->'lastRunOn',
                                    'null'::jsonb
                                ),
                                true
                            ),
                            '{restock,lastRunAdded}',
                            coalesce(
                                household_preferences
                                    ->'restock'->'lastRunAdded',
                                'null'::jsonb
                            ),
                            true
                        )
                        -- The grocery, score and agents keys are not part of the typed config; keep them.
                        || jsonb_strip_nulls(jsonb_build_object(
                            ${GROCERY_DEFAULT_STORE_KEY}::text,
                            household_preferences ->
                                ${GROCERY_DEFAULT_STORE_KEY}::text,
                            ${GROCERY_USE_USUAL_STORE_KEY}::text,
                            household_preferences ->
                                ${GROCERY_USE_USUAL_STORE_KEY}::text,
                            ${SCORE_DEFAULT_KEY}::text,
                            household_preferences ->
                                ${SCORE_DEFAULT_KEY}::text,
                            ${AGENTS_DESTRUCTIVE_ALLOWED_KEY}::text,
                            household_preferences ->
                                ${AGENTS_DESTRUCTIVE_ALLOWED_KEY}::text
                        ))
                    where id = ${householdId}
                    returning name, recipe_search_places, household_preferences
                `,
                "update household config",
            );
        } catch (err) {
            const message = err instanceof Error ? err.message : String(err);
            throw new Error(`Failed to update household config: ${message}`);
        }
        if (!data) {
            throw new Error("Failed to update household config");
        }
        const parsed = householdConfigFromRow(data as never);
        if (!parsed.ok) throw new Error(parsed.error);
        return parsed.value;
    });
}

export async function rotateHouseholdMcpToken(args: {
    householdId: string;
    tokenHashHex: string;
    issuedBy: string | null;
}): Promise<string> {
    return runAsSystem(
        "rotating the household token after the owner check",
        () => rotateHouseholdMcpTokenInTx(args),
    );
}

async function rotateHouseholdMcpTokenInTx(args: {
    householdId: string;
    tokenHashHex: string;
    issuedBy: string | null;
}): Promise<string> {
    return run(async (tx) => {
        try {
            const data = await maybeOne<{ issued_at: string }>(
                tx,
                tx`
                    select public.rotate_household_mcp_token(
                        p_household_id => ${args.householdId}::uuid,
                        p_token_hash_hex => ${args.tokenHashHex},
                        p_issued_by => ${args.issuedBy}::uuid
                    ) as issued_at
                `,
                "rotate household mcp token",
            );
            if (
                typeof data?.issued_at !== "string" ||
                data.issued_at.length === 0
            ) {
                throw new Error(
                    "Failed to rotate household token: empty issued_at",
                );
            }
            return data.issued_at;
        } catch (err) {
            const message = err instanceof Error ? err.message : String(err);
            if (
                message === "Failed to rotate household token: empty issued_at"
            ) {
                throw err instanceof Error ? err : new Error(message);
            }
            throw new Error(`Failed to rotate household token: ${message}`);
        }
    });
}

/**
 * Writes one member's "Your agents can delete" switch and returns it, or null
 * when that person is not a member of the household. Runs as the system:
 * nothing in foodable_app writes household_members (a policy that did would
 * let a member change their own role), so the route that calls this only ever
 * names the signed-in member.
 */
export async function setMemberAgentsCanDelete(
    householdId: string,
    userId: string,
    allowed: boolean,
): Promise<boolean | null> {
    return runAsSystem("a member setting their agents' delete switch", () =>
        run(async (tx) => {
            try {
                const data = await maybeOne<{ allowed: unknown }>(
                    tx,
                    tx`
                        update ${tx.unsafe(HOUSEHOLD_MEMBERS)}
                        set agents_can_delete = ${allowed}::boolean
                        where household_id = ${householdId}
                          and user_id = ${userId}
                        returning agents_can_delete as allowed
                    `,
                    "save member agents switch",
                );
                return data ? data.allowed === true : null;
            } catch (err) {
                const message =
                    err instanceof Error ? err.message : String(err);
                throw new Error(`Failed to save agents switch: ${message}`);
            }
        }),
    );
}

export async function updateMemberDisplayName(
    householdId: string,
    userId: string,
    displayName: string,
): Promise<void> {
    return runAsSystem("a member renaming themselves", () =>
        run(async (tx) => {
            try {
                await tx`
                update ${tx.unsafe(HOUSEHOLD_MEMBERS)}
                set display_name = ${displayName}
                where household_id = ${householdId}
                  and user_id = ${userId}
            `;
            } catch (err) {
                const message =
                    err instanceof Error ? err.message : String(err);
                throw new Error(`Failed to update display name: ${message}`);
            }
        }),
    );
}

// Hands the owner role to another member in one transaction. The database
// re-checks that `fromUserId` is the owner and `toUserId` a member, so a stale
// page cannot move ownership it no longer holds.
export async function transferHouseholdOwnership(
    householdId: string,
    fromUserId: string,
    toUserId: string,
): Promise<void> {
    return runAsSystem("an owner handing over ownership", () =>
        run(async (tx) => {
            try {
                await tx`
                select public.transfer_household_ownership(
                    p_household_id => ${householdId}::uuid,
                    p_from_user_id => ${fromUserId}::uuid,
                    p_to_user_id => ${toUserId}::uuid
                )
            `;
            } catch (err) {
                const message =
                    err instanceof Error ? err.message : String(err);
                throw new Error(`Failed to transfer ownership: ${message}`);
            }
        }),
    );
}

// Moves a member between admin and member. The owner row is excluded in the
// query itself, so a stale page cannot demote the owner through this path;
// ownership only moves through transfer_household_ownership.
export async function setHouseholdMemberRole(
    householdId: string,
    userId: string,
    role: "admin" | "member",
): Promise<void> {
    return runAsSystem("an owner changing a member's role", () =>
        run(async (tx) => {
            try {
                const updated = await rows<{ user_id: string }>(
                    tx,
                    tx`
                    update ${tx.unsafe(HOUSEHOLD_MEMBERS)}
                    set role = ${role}
                    where household_id = ${householdId}
                      and user_id = ${userId}
                      and role <> 'owner'
                    returning user_id
                `,
                );
                if (updated.length === 0) {
                    throw new Error(
                        "That person is not a member you can change.",
                    );
                }
            } catch (err) {
                const message =
                    err instanceof Error ? err.message : String(err);
                if (message === "That person is not a member you can change.") {
                    throw err;
                }
                throw new Error(`Failed to change role: ${message}`);
            }
        }),
    );
}

/**
 * An owner removing a member: the member's login and their own data go (as
 * deleteAllUserData does for one's own account), the household's shared data
 * stays. Row level security keeps another user's rows out of the owner's
 * reach, so this runs as the system, in one transaction that first checks
 * the user is a member of `householdId` and not its owner.
 */
export async function removeHouseholdMemberAccount(
    householdId: string,
    userId: string,
): Promise<void> {
    await runAsSystem("an owner removing a household member", () =>
        run(async (tx) => {
            const member = await maybeOne<{ role: string }>(
                tx,
                tx`
                    select role
                    from public.household_members
                    where household_id = ${householdId}
                      and user_id = ${userId}
                    for update
                `,
                "load household member",
            );
            // oxlint-disable-next-line foodable/no-raw-role-check -- data-integrity guard under the row lock: the owner row is never deleted
            if (!member || member.role === "owner") {
                throw new Error(
                    "Only a member other than the owner can be removed.",
                );
            }
            await deleteAllUserData(userId);
        }),
    );
}
