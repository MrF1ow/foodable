import { describe, expect, test } from "bun:test";
import {
    can,
    PERMISSION_ROLES,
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
