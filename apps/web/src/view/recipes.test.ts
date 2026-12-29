import { expect, test } from "bun:test";
import type { ApiSchemas } from "@foodable/contract";
import {
    decodeGroceryOutcome,
    decodeGroceryPick,
    encodeGroceryOutcome,
    encodeGroceryPick,
    groceryOutcomeOf,
    type GroceryPick,
} from "./recipes.js";
import { importOf } from "./recipes.js";

function importRow(
    problems: ApiSchemas["ImportProblemRow"][],
): ApiSchemas["ImportRow"] {
    return {
        credit: null,
        dismissed_mentions: [],
        household_id: "hh-1",
        imported_at: "2026-01-01T00:00:00.000Z",
        problems,
        recipe_id: "r1",
        source_kind: "text",
        source_text: "paste",
        source_text_origin: "pasted",
        source_url: null,
        transcript: null,
        unresolved_lines: [],
    };
}

test("a stored import keeps the reason and the read of a not-found line", () => {
    const row = importRow([
        {
            code: "unresolved_lines",
            ingredient_id: null,
            line: "1 lb shrimp, peeled",
            message: '"1 lb shrimp, peeled" was not found.',
            reason: "not_found",
            name: "shrimp",
            amount: 1,
            unit: "lb",
            note: "peeled",
        },
    ]);
    expect(importOf(row).problems[0]).toEqual({
        code: "unresolved_lines",
        message: '"1 lb shrimp, peeled" was not found.',
        ingredientId: null,
        line: "1 lb shrimp, peeled",
        reason: "not_found",
        name: "shrimp",
        amount: 1,
        unit: "lb",
        note: "peeled",
    });
});

test("an old draft's problem has no reason and no read, not even empty keys", () => {
    const row = importRow([
        {
            code: "unresolved_lines",
            ingredient_id: null,
            line: "a pinch of love",
            message: "couldn't be read",
        },
        {
            code: "unresolved_lines",
            ingredient_id: null,
            line: "a splash",
            message: "couldn't be read",
            reason: null,
            name: null,
            amount: null,
            unit: null,
            note: null,
        },
    ]);
    for (const problem of importOf(row).problems) {
        expect(Object.keys(problem).sort()).toEqual([
            "code",
            "ingredientId",
            "line",
            "message",
        ]);
    }
});

const GARLIC = "7b1c9d2e-0000-4000-8000-000000000001";
const RICE = "7b1c9d2e-0000-4000-8000-000000000002";
const EGGS = "7b1c9d2e-0000-4000-8000-000000000003";
const say = (amount: number, unit: string) => `${amount} ${unit}`;

function lineOf(
    foodId: string,
    name: string,
    amount: number | null = 1,
    unit: string | null = "cup",
): ApiSchemas["PlanMissingAddedLine"] {
    return {
        line_id: `line-${name}`,
        food_id: foodId,
        display_name: name,
        amount,
        unit,
        store_id: null,
        note: null,
    };
}

function answerOf(
    over: Partial<ApiSchemas["PlanMissingAdded"]> = {},
): ApiSchemas["PlanMissingAdded"] {
    return {
        missing: 0,
        added: [],
        on_list: [],
        unknown: [],
        skipped: [],
        raised: [],
        repeated: false,
        not_added: [],
        ...over,
    };
}

const sent: GroceryPick[] = [
    { foodId: GARLIC, amount: 2, unit: "cloves", ticked: true, name: "Garlic" },
    { foodId: EGGS, amount: 4, unit: "each", ticked: false, name: "Eggs" },
];

test("a pick value round-trips, and a broken one is refused", () => {
    for (const pick of [
        ...sent,
        { foodId: RICE, amount: null, unit: null, ticked: false, name: "Salt" },
    ]) {
        expect(decodeGroceryPick(encodeGroceryPick(pick))).toEqual(pick);
    }
    const good = {
        f: GARLIC,
        a: 2,
        u: "cloves",
        t: true,
        n: "Garlic",
    };
    expect(decodeGroceryPick(JSON.stringify(good))).not.toBeNull();
    const broken: unknown[] = [
        "not json",
        "[]",
        "null",
        { ...good, f: "nope" },
        { ...good, a: 0 },
        { ...good, a: -1 },
        { ...good, a: "2" },
        { ...good, u: null },
        { ...good, a: null },
        { ...good, u: "" },
        { ...good, t: "yes" },
        { ...good, n: 4 },
        { ...good, n: "x".repeat(241) },
    ];
    for (const value of broken) {
        const text = typeof value === "string" ? value : JSON.stringify(value);
        expect(decodeGroceryPick(text), text).toBeNull();
    }
    expect(decodeGroceryPick(" ".repeat(2001))).toBeNull();
});

test("whatever row the sheet draws, its value is one the post takes: a long name is cut, the unit and the amount are the api's to judge", () => {
    const row = {
        foodId: GARLIC,
        amount: 5e9,
        unit: "x".repeat(60),
        ticked: true,
        name: "Garlic",
    };
    expect(decodeGroceryPick(encodeGroceryPick(row))).toEqual(row);
    for (const [name, kept] of [
        ["n".repeat(500), "n".repeat(120)],
        ["🧄".repeat(300), "🧄".repeat(120)],
        ['"'.repeat(300), '"'.repeat(120)],
    ] as const) {
        expect(decodeGroceryPick(encodeGroceryPick({ ...row, name }))).toEqual({
            ...row,
            name: kept,
        });
    }
});

const goneEggs = {
    food_id: EGGS,
    display_name: "",
    reason: "Unknown food.",
};
const coveredGarlic = {
    food_id: GARLIC,
    display_name: "Garlic",
    reason: "No longer missing.",
};
const listedGarlic = {
    food_id: GARLIC,
    display_name: "Garlic",
    existing_line_id: "l",
};
const ADDED = { notAdded: 0, name: "" };

test("an add reads as added, and so does the same sheet sent again", () => {
    const added = [lineOf(RICE, "Rice")];
    const raised = [lineOf(RICE, "Rice", 8, "cup")];
    for (const over of [
        { added },
        { raised },
        { added, repeated: true },
        { added, skipped: [coveredGarlic] },
        { added, on_list: [listedGarlic] },
    ]) {
        expect(groceryOutcomeOf(answerOf(over), sent)).toEqual(ADDED);
    }
});

test("one ticked food that wasn't added is named, from the sheet when the api has no name; several are counted", () => {
    const added = [lineOf(RICE, "Rice")];
    expect(
        groceryOutcomeOf(answerOf({ added, skipped: [goneEggs] }), sent),
    ).toEqual({ notAdded: 1, name: "Eggs" });
    const more = [{ food_id: GARLIC, display_name: "Garlic", unit: "cloves" }];
    expect(
        groceryOutcomeOf(
            answerOf({ added, repeated: true, not_added: more }),
            sent,
        ),
    ).toEqual({ notAdded: 1, name: "Garlic" });
    expect(
        groceryOutcomeOf(
            answerOf({ skipped: [goneEggs, coveredGarlic], not_added: more }),
            sent,
        ),
    ).toEqual({ notAdded: 2, name: "" });
    expect(groceryOutcomeOf(answerOf({ skipped: [goneEggs] }), [])).toEqual({
        notAdded: 1,
        name: "A food",
    });
});

test("an add whose foods were all covered by then says nothing of its own", () => {
    expect(
        groceryOutcomeOf(answerOf({ skipped: [coveredGarlic] }), sent),
    ).toBeNull();
    expect(
        groceryOutcomeOf(answerOf({ on_list: [listedGarlic] }), sent),
    ).toBeNull();
});

test("an answer that says nothing of what was sent counts it as not added", () => {
    expect(groceryOutcomeOf(answerOf(), sent.slice(0, 1))).toEqual({
        notAdded: 1,
        name: sent[0]!.name,
    });
});

test("the outcome's cookie comes back as it was, the name cut to what a cookie holds", () => {
    for (const outcome of [
        ADDED,
        { notAdded: 2, name: "" },
        { notAdded: 1, name: 'St. Mary\'s 7.5% "crème"; 食 🧄' },
    ]) {
        expect(decodeGroceryOutcome(encodeGroceryOutcome(outcome))).toEqual(
            outcome,
        );
    }
    const long = encodeGroceryOutcome({ notAdded: 1, name: "🧄".repeat(120) });
    expect(decodeGroceryOutcome(long)?.name).toBe("🧄".repeat(80));
    expect(encodeURIComponent(long).length).toBeLessThan(3000);
    for (const bad of [undefined, "", "1", "x.Eggs", "-1.Eggs"]) {
        expect(decodeGroceryOutcome(bad)).toBeUndefined();
    }
});
