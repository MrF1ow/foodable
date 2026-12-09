import { test, expect } from "bun:test";
import {
    checkManagedMember,
    parseMemberInput,
    type MemberDraft,
} from "./household.js";

function emailDraft(over: Partial<MemberDraft> = {}): MemberDraft {
    return {
        displayName: "Sam",
        login: { kind: "email", email: "sam@example.com" },
        password: "password1234",
        ...over,
    };
}

function usernameDraft(over: Partial<MemberDraft> = {}): MemberDraft {
    return {
        displayName: "Sam",
        login: { kind: "username", username: "sam" },
        password: "password1234",
        ...over,
    };
}
test("email login keeps the real address and rejects a username in the same call", () => {
    expect(
        parseMemberInput({
            display_name: "Sam",
            email: "Sam@Example.com",
            password: "password1234",
        }),
    ).toEqual({
        ok: true,
        value: emailDraft(),
    });
    expect(
        parseMemberInput({
            display_name: "Sam",
            email: "sam@example.com",
            username: "sam",
            password: "password1234",
        }),
    ).toEqual({
        ok: false,
        error: "Enter an email or username.",
    });
});

test("the Settings form's single login field is an email when it has an @", () => {
    expect(
        parseMemberInput({
            display_name: "Sam",
            login: "sam",
            password: "password1234",
            email: "",
            username: "",
        }),
    ).toEqual({ ok: true, value: usernameDraft() });
    expect(
        parseMemberInput({
            display_name: "Sam",
            login: " Sam@Example.com ",
            password: "password1234",
        }),
    ).toEqual({ ok: true, value: emailDraft() });
    expect(
        parseMemberInput({
            display_name: "Sam",
            login: "",
            password: "password1234",
        }),
    ).toEqual({ ok: false, error: "Enter an email or username." });
});
const OWNER = {
    householdId: "hh-1",
    userId: "owner-1",
    role: "owner" as const,
    displayName: "Alice",
};
const MEMBER = {
    householdId: "hh-1",
    userId: "member-1",
    role: "member" as const,
    displayName: "Bob",
};

test("the owner may transfer to or remove another member", () => {
    expect(checkManagedMember(OWNER, MEMBER, "transfer")).toEqual({
        ok: true,
        target: MEMBER,
    });
    expect(checkManagedMember(OWNER, MEMBER, "remove")).toEqual({
        ok: true,
        target: MEMBER,
    });
});

test("only the owner may manage members", () => {
    expect(checkManagedMember(MEMBER, OWNER, "remove")).toEqual({
        ok: false,
        error: "Only the household owner can do that.",
    });
});

test("the target must be in the owner's household", () => {
    expect(checkManagedMember(OWNER, null, "transfer").ok).toBe(false);
    expect(
        checkManagedMember(OWNER, { ...MEMBER, householdId: "hh-2" }, "remove")
            .ok,
    ).toBe(false);
});

test("the owner cannot transfer to or remove themselves", () => {
    expect(checkManagedMember(OWNER, OWNER, "transfer")).toEqual({
        ok: false,
        error: "You are already the owner.",
    });
    expect(checkManagedMember(OWNER, OWNER, "remove")).toEqual({
        ok: false,
        error: "You can't remove yourself. Make someone else the owner first.",
    });
});

test("parseMemberInput requires a 12-character password", () => {
    const base = { display_name: "Kid", login: "kid" };
    expect(parseMemberInput({ ...base, password: "x".repeat(11) })).toEqual({
        ok: false,
        error: "Password must be at least 12 characters.",
    });
    expect(parseMemberInput({ ...base, password: "x".repeat(12) }).ok).toBe(
        true,
    );
});
