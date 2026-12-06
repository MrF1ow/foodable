import { test, expect } from "bun:test";
import {
    canManageHousehold,
    checkManagedMember,
    requireManager,
    MEMBER_NAME_MAX_LENGTH,
    parseMemberInput,
    requireMemberOfHousehold,
    requireOwner,
    dashboardAccess,
    type HouseholdMember,
} from "./household.js";

const alice = "11111111-1111-4111-8111-111111111111";
const bob = "22222222-2222-4222-8222-222222222222";
const carol = "33333333-3333-4333-8333-333333333333";
test("a member's name may be 80 characters and no more", () => {
    const base = { login: "jo@example.com", password: "password1234" };
    expect(MEMBER_NAME_MAX_LENGTH).toBe(80);
    expect(parseMemberInput({ ...base, display_name: "a".repeat(80) }).ok).toBe(
        true,
    );
    const long = parseMemberInput({ ...base, display_name: "a".repeat(81) });
    expect(long).toEqual({
        ok: false,
        error: "Name must be at most 80 characters.",
    });
});
test("dashboardAccess treats a missing viewer as not a member", () => {
    expect(dashboardAccess(null, null)).toEqual({
        ok: false,
        error: "not_a_member",
    });
});

test("dashboardAccess with no subject is self", () => {
    const aliceMember: HouseholdMember = {
        householdId: "hh-1",
        userId: alice,
        role: "owner",
        displayName: "Alice",
    };
    expect(dashboardAccess(aliceMember, null)).toEqual({
        ok: true,
        mode: "self",
        viewer: aliceMember,
        subject: aliceMember,
    });
});

test("dashboardAccess allows a same-household peer as read-only", () => {
    const aliceMember: HouseholdMember = {
        householdId: "hh-1",
        userId: alice,
        role: "owner",
        displayName: "Alice",
    };
    const bobMember: HouseholdMember = {
        householdId: "hh-1",
        userId: bob,
        role: "member",
        displayName: "Bob",
    };
    expect(dashboardAccess(aliceMember, bobMember)).toEqual({
        ok: true,
        mode: "peer",
        viewer: aliceMember,
        subject: bobMember,
    });
});

test("dashboardAccess rejects a member of another household", () => {
    const aliceMember: HouseholdMember = {
        householdId: "hh-1",
        userId: alice,
        role: "owner",
        displayName: "Alice",
    };
    const outsider: HouseholdMember = {
        householdId: "hh-2",
        userId: carol,
        role: "member",
        displayName: "Out",
    };
    expect(dashboardAccess(aliceMember, outsider)).toEqual({
        ok: false,
        error: "not_a_peer",
    });
});
test("requireMemberOfHousehold rejects a member of a different household", () => {
    const aliceHome: HouseholdMember = {
        householdId: "hh-1",
        userId: alice,
        role: "owner",
        displayName: "Alice",
    };
    expect(requireMemberOfHousehold(aliceHome, "hh-1")).toEqual({
        ok: true,
        member: aliceHome,
    });
    expect(requireMemberOfHousehold(aliceHome, "hh-other")).toEqual({
        ok: false,
        error: "not_a_member",
    });
    expect(requireMemberOfHousehold(null, "hh-1")).toEqual({
        ok: false,
        error: "not_a_member",
    });
});

test("requireOwner accepts the owner", () => {
    const aliceHome: HouseholdMember = {
        householdId: "hh-1",
        userId: alice,
        role: "owner",
        displayName: "Alice",
    };
    expect(requireOwner(aliceHome)).toEqual({
        ok: true,
        member: aliceHome,
    });
    expect(requireOwner(aliceHome, "hh-1")).toEqual({
        ok: true,
        member: aliceHome,
    });
});

test("requireOwner refuses a member with not_owner", () => {
    const bobHome: HouseholdMember = {
        householdId: "hh-1",
        userId: bob,
        role: "member",
        displayName: "Bob",
    };
    expect(requireOwner(bobHome)).toEqual({
        ok: false,
        error: "not_owner",
    });
});

test("requireOwner refuses a stranger with not_a_member", () => {
    expect(requireOwner(null)).toEqual({
        ok: false,
        error: "not_a_member",
    });
    const aliceHome: HouseholdMember = {
        householdId: "hh-1",
        userId: alice,
        role: "owner",
        displayName: "Alice",
    };
    expect(requireOwner(aliceHome, "hh-other")).toEqual({
        ok: false,
        error: "not_a_member",
    });
});

test("an admin manages the household but is not the owner", () => {
    const owner: HouseholdMember = {
        householdId: "hh",
        userId: alice,
        role: "owner",
        displayName: "Alice",
    };
    const admin: HouseholdMember = { ...owner, userId: bob, role: "admin" };
    const member: HouseholdMember = { ...owner, userId: carol, role: "member" };

    expect(canManageHousehold(owner)).toBe(true);
    expect(canManageHousehold(admin)).toBe(true);
    expect(canManageHousehold(member)).toBe(false);
    expect(requireManager(admin).ok).toBe(true);
    expect(requireManager(member)).toEqual({
        ok: false,
        error: "not_manager",
    });
    expect(requireOwner(admin)).toEqual({ ok: false, error: "not_owner" });

    // Only the owner changes roles, and never their own.
    expect(checkManagedMember(owner, member, "role").ok).toBe(true);
    expect(checkManagedMember(admin, member, "role").ok).toBe(false);
    expect(checkManagedMember(owner, owner, "role").ok).toBe(false);
});
