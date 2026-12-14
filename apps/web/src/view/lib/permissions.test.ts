import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { meOf } from "../../test-support/fake-api.js";
import {
    can,
    PERMISSION_ROLES,
    ROLE_ACTIONS,
    type Action,
    type PermissionRole,
} from "./permissions.js";

const ME = "user-me";
const OTHER = "user-other";

function actor(role: PermissionRole) {
    return { userId: ME, role };
}

const EVERYONE: readonly PermissionRole[] = ["member", "admin", "owner"];
const MANAGERS: readonly PermissionRole[] = ["admin", "owner"];
const OWNER: readonly PermissionRole[] = ["owner"];

/** Who may take each action with no target. Every Action must be a key, so a
 * new action is a compile error here until its row is written. */
const GRANTS: Record<Action, readonly PermissionRole[]> = {
    "household.manage": MANAGERS,
    "household.owner_only": OWNER,
    "household.restock": MANAGERS,
    "household.recipe_link_readers": OWNER,
    "household.align_recipe_versions": MANAGERS,
    "household.rotate_token": OWNER,
    "stores.manage": MANAGERS,
    "member.manage": OWNER,
    "member.transfer_ownership": OWNER,
    "member.change_role": OWNER,
    "member.remove": OWNER,
    "agents.household_switch": OWNER,
    "agents.undo_any": OWNER,
    "flags.view_owner_only": OWNER,
    "flags.manage": OWNER,
    "rules.edit_person": EVERYONE,
    "notification.act": EVERYONE,
    "notification.dismiss_everyone": MANAGERS,
    "notification.snooze_everyone": MANAGERS,
    "nutrition.edit": EVERYONE,
    "fridge.edit": EVERYONE,
    "grocery.edit": EVERYONE,
    "recipe.edit": EVERYONE,
    "recipe.delete_any": OWNER,
    "recipe.edit_person": EVERYONE,
    "food.edit": EVERYONE,
};

describe("can: action x role", () => {
    const cases = (Object.keys(GRANTS) as Action[]).flatMap((action) =>
        PERMISSION_ROLES.map((role) => ({
            action,
            role,
            allowed: GRANTS[action].includes(role),
        })),
    );
    test.each(cases)("$role $action allowed=$allowed", (c) => {
        expect(can(actor(c.role), c.action).ok).toBe(c.allowed);
    });
    test("a refusal names who can do it", () => {
        expect(can(actor("member"), "household.rotate_token")).toEqual({
            ok: false,
            reason: "Only the household owner can do that.",
        });
        expect(can(actor("member"), "household.manage")).toEqual({
            ok: false,
            reason: "Only the household owner or an admin can do that.",
        });
    });
});

describe("can: target rules", () => {
    test("the owner cannot transfer, change the role of, or remove themselves", () => {
        const self = { userId: ME };
        expect(can(actor("owner"), "member.transfer_ownership", self)).toEqual({
            ok: false,
            reason: "You are already the owner.",
        });
        expect(can(actor("owner"), "member.change_role", self)).toEqual({
            ok: false,
            reason: "You are the owner. Transfer ownership to change your role.",
        });
        expect(can(actor("owner"), "member.remove", self)).toEqual({
            ok: false,
            reason: "You can't remove yourself. Make someone else the owner first.",
        });
    });

    test("the owner may aim the member actions at someone else", () => {
        for (const action of [
            "member.transfer_ownership",
            "member.change_role",
            "member.remove",
        ] as const) {
            expect(
                can(actor("owner"), action, { userId: OTHER, role: "member" })
                    .ok,
            ).toBe(true);
            expect(
                can(actor("owner"), action, { userId: OTHER, role: "admin" })
                    .ok,
            ).toBe(true);
        }
    });

    test("an admin cannot remove, re-role or hand over to anyone, owner included", () => {
        for (const action of [
            "member.transfer_ownership",
            "member.change_role",
            "member.remove",
        ] as const) {
            for (const role of ["owner", "admin", "member"] as const) {
                expect(
                    can(actor("admin"), action, { userId: OTHER, role }).ok,
                ).toBe(false);
            }
        }
    });

    test("anyone edits their own rules; someone else's needs a manager", () => {
        for (const role of PERMISSION_ROLES) {
            expect(
                can(actor(role), "rules.edit_person", { userId: ME }).ok,
            ).toBe(true);
            expect(can(actor(role), "rules.edit_person").ok).toBe(true);
        }
        const elsewhere = { userId: OTHER };
        expect(can(actor("member"), "rules.edit_person", elsewhere)).toEqual({
            ok: false,
            reason: "You can only edit your own rules.",
        });
        expect(can(actor("admin"), "rules.edit_person", elsewhere).ok).toBe(
            true,
        );
        expect(can(actor("owner"), "rules.edit_person", elsewhere).ok).toBe(
            true,
        );
    });

    test("anyone edits their own recipe version and portions; someone else's needs the owner", () => {
        for (const role of PERMISSION_ROLES) {
            expect(
                can(actor(role), "recipe.edit_person", { userId: ME }).ok,
            ).toBe(true);
            expect(can(actor(role), "recipe.edit_person").ok).toBe(true);
        }
        const elsewhere = { userId: OTHER };
        for (const role of ["member", "admin"] as const) {
            expect(can(actor(role), "recipe.edit_person", elsewhere)).toEqual({
                ok: false,
                reason: "Only the household owner can change someone else's version of a recipe or their portions.",
            });
        }
        expect(can(actor("owner"), "recipe.edit_person", elsewhere).ok).toBe(
            true,
        );
    });

    test("only a notification's own person acts on it, whatever their role", () => {
        for (const role of PERMISSION_ROLES) {
            expect(
                can(actor(role), "notification.act", { userId: ME }).ok,
            ).toBe(true);
            expect(
                can(actor(role), "notification.act", { userId: OTHER }),
            ).toEqual({
                ok: false,
                reason: "That notification belongs to someone else.",
            });
        }
    });

    test("an unknown role is refused, not thrown", () => {
        const stranger = {
            userId: ME,
            role: "guest" as unknown as PermissionRole,
        };
        expect(can(stranger, "fridge.edit").ok).toBe(false);
        for (const role of ["constructor", "toString", "__proto__"]) {
            const odd = { userId: ME, role: role as unknown as PermissionRole };
            expect(can(odd, "household.manage").ok).toBe(false);
        }
    });

    test("a target changes nothing for an action with no target rule", () => {
        for (const role of PERMISSION_ROLES) {
            expect(
                can(actor(role), "household.manage", { userId: OTHER }).ok,
            ).toBe(GRANTS["household.manage"].includes(role));
        }
    });
});

const API_PERMISSIONS = join(
    import.meta.dir,
    "../../../../../apps/api/foodable_api/core/permissions.py",
);

/** The string literals of one `NAME: tuple[str, ...] = (` block. */
function actionTuple(source: string, name: string): string[] {
    const start = source.indexOf(`${name}: tuple[str, ...] = (`);
    if (start < 0) {
        throw new Error(
            `${name} is not in core/permissions.py. The web table is copied from EVERYDAY, MANAGER_ONLY and OWNER_ONLY there.`,
        );
    }
    const block = source.slice(start, source.indexOf("\n)", start));
    return [...block.matchAll(/"([a-z0-9_.]+)"/g)].map((m) => m[1]!);
}

/** What `actions_for` grants each role, in the api's order. */
function apiRoleActions(source: string): Record<PermissionRole, string[]> {
    const everyday = actionTuple(source, "EVERYDAY");
    const manager = actionTuple(source, "MANAGER_ONLY");
    const owner = actionTuple(source, "OWNER_ONLY");
    return {
        member: everyday,
        admin: [...everyday, ...manager],
        owner: [...everyday, ...manager, ...owner],
    };
}

describe("one role table", () => {
    test("the web's ROLE_ACTIONS is the api's actions_for", () => {
        const api = apiRoleActions(readFileSync(API_PERMISSIONS, "utf8"));
        const drift = PERMISSION_ROLES.flatMap((role) => {
            const web: readonly string[] = ROLE_ACTIONS[role];
            const want = api[role];
            if (web.join("\n") === want.join("\n")) return [];
            const missing = want.filter((action) => !web.includes(action));
            const extra = web.filter((action) => !want.includes(action));
            return [
                `${role}: missing ${missing.join(", ") || "none"}; extra ${extra.join(", ") || "none"}`,
            ];
        });
        expect(
            drift,
            "Add the missing action to EVERYDAY, MANAGER_ONLY or OWNER_ONLY in src/view/lib/permissions.ts, in the api's order. Do not special-case it in src/test-support/fake-api.ts.",
        ).toEqual([]);
    });

    test("apiRoleActions reads the api tuples in order, owner last", () => {
        const source = `
EVERYDAY: tuple[str, ...] = (
    "fridge.edit",
)
MANAGER_ONLY: tuple[str, ...] = (
    "stores.manage",
)
OWNER_ONLY: tuple[str, ...] = (
    "flags.manage",
)
`;
        expect(apiRoleActions(source).owner).toEqual([
            "fridge.edit",
            "stores.manage",
            "flags.manage",
        ]);
    });

    test("the test fake grants a role exactly the table, with no extra patch", () => {
        for (const role of PERMISSION_ROLES) {
            const me = meOf("user-1", {
                household: { id: "household-1" },
                role,
            });
            expect(
                me.allowed_actions,
                `${role}: spread ROLE_ACTIONS[role] and nothing else. A new action goes in permissions.ts.`,
            ).toEqual([...ROLE_ACTIONS[role]]);
        }
    });
});
