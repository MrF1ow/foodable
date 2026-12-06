import { expect, test } from "bun:test";
import { hashToken, mintShareToken, type ShareLink } from "./sharing.js";

const HH = "hh-1";
const OTHER_HH = "hh-2";
const ME = "user-1";
const NOW = new Date("2026-11-12T12:00:00.000Z");

// Recipe "r1" belongs to HH and to no one else.
const TARGETS = {
    async getRecipe(householdId: string, id: string) {
        return householdId === HH && id === "r1" ? { id } : null;
    },
};

function link(over: Partial<ShareLink> = {}): ShareLink {
    return {
        id: "l1",
        householdId: HH,
        kind: "recipe",
        targetId: "r1",
        createdBy: ME,
        createdAt: "2026-11-12T10:00:00.000Z",
        expiresAt: null,
        revokedAt: null,
        ...over,
    };
}

test("a minted token is 43 base64url characters and never repeats", () => {
    const seen = new Set<string>();
    for (let i = 0; i < 2000; i++) {
        const token = mintShareToken();
        expect(token).toMatch(/^[A-Za-z0-9_-]{43}$/);
        seen.add(token);
    }
    expect(seen.size).toBe(2000);
});

test("a hash is stable, 64 hex characters, and not the token", () => {
    const token = mintShareToken();
    const hash = hashToken(token);
    expect(hash).toMatch(/^[0-9a-f]{64}$/);
    expect(hashToken(token)).toBe(hash);
    expect(hash).not.toContain(token);
    expect(hashToken(mintShareToken())).not.toBe(hash);
    // a known SHA-256, from an independent source
    expect(hashToken("abc")).toBe(
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    );
});
// A recipe as the app holds it: ids, the household, the creator and
// per-person amounts that a share must not carry.
const RECIPE = {
    id: "recipe-secret-id",
    householdId: "household-secret-id",
    creatorId: "creator-secret-id",
    name: "Lentil soup",
    yieldPortions: 4,
    instructions: "Simmer everything for 30 minutes.",
    sourceUrl: "https://example.invalid/soup",
    tags: ["dinner", "vegan"],
    notes: "Grandma Marta's secret",
    prepMinutes: 10,
    cookMinutes: 30,
    verification: { status: "verified" },
    updatedAt: "2026-11-01T00:00:00.000Z",
    portionCount: 2,
    ingredients: [
        {
            id: "ing-2",
            householdId: "household-secret-id",
            recipeId: "recipe-secret-id",
            kind: "food" as const,
            displayName: "Salt",
            quantity: null,
            foodId: "food-secret-2",
            sortOrder: 1,
            note: "to taste",
            perPortionAmount: null,
            personAmount: 3,
        },
        {
            id: "ing-1",
            householdId: "household-secret-id",
            recipeId: "recipe-secret-id",
            kind: "food" as const,
            displayName: "Red lentils",
            quantity: { amount: 300, unit: "g" },
            foodId: "food-secret-1",
            sortOrder: 0,
            note: null,
            perPortionAmount: 75,
            personAmount: 150,
        },
    ],
};
const GROCERY = {
    stores: [
        {
            id: "s2",
            householdId: "household-secret-id",
            name: "Bakery",
            sortOrder: 1,
        },
        {
            id: "s1",
            householdId: "household-secret-id",
            name: "Market",
            sortOrder: 0,
        },
        {
            id: "s3",
            householdId: "household-secret-id",
            name: "Empty",
            sortOrder: 2,
        },
    ],
    lines: [
        {
            id: "line-secret-1",
            householdId: "household-secret-id",
            storeId: "s2",
            sectionId: "sec-1",
            kind: "food" as const,
            displayName: "Rye bread",
            quantity: { amount: 1, unit: "each" },
            foodId: "food-secret-3",
            checked: true,
            source: "manual" as const,
            sourceFridgeItemId: "fridge-secret",
            note: "ask for sliced, for Ana",
        },
        {
            id: "line-secret-2",
            householdId: "household-secret-id",
            storeId: "s1",
            sectionId: "sec-2",
            kind: "food" as const,
            displayName: "Apples",
            quantity: { amount: 6, unit: "each" },
            foodId: null,
            checked: false,
            source: "recipe" as const,
            sourceFridgeItemId: null,
            note: null,
        },
        {
            id: "line-secret-3",
            householdId: "household-secret-id",
            storeId: "s1",
            sectionId: "sec-2",
            kind: "supply" as const,
            displayName: "Soap",
            quantity: { amount: 2, unit: "each" },
            foodId: null,
            checked: false,
            source: "manual" as const,
            sourceFridgeItemId: null,
            note: null,
        },
    ],
};
